"""Tests covering the ingestion rules that are easy to regress silently."""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from .models import Device, DeviceAggregate, DeviceReading, Manufacturer
from .services import (
    build_reading_defaults,
    build_reading_instance,
    extract_device_id,
    normalize_reading,
    parse_device_timestamp,
    validate_message,
)

User = get_user_model()


class TimestampParsingTests(TestCase):
    def test_parses_device_local_time(self):
        parsed = parse_device_timestamp("2026-01-15 10:30:00")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.hour, 10)
        self.assertIsNotNone(parsed.tzinfo)

    def test_unsynced_clock_returns_none(self):
        # None is the signal to store under arrival time and flag the row —
        # never to drop the reading.
        self.assertIsNone(parse_device_timestamp("not synced"))
        self.assertIsNone(parse_device_timestamp(""))
        self.assertIsNone(parse_device_timestamp(None))
        self.assertIsNone(parse_device_timestamp("garbage"))


class DeviceIdExtractionTests(TestCase):
    def test_from_topic(self):
        self.assertEqual(extract_device_id("device/KB-001/data", {}), "KB-001")

    def test_falls_back_to_payload(self):
        self.assertEqual(extract_device_id("some/other/topic", {"device_id": "KB-002"}), "KB-002")

    def test_returns_none_when_unknown(self):
        self.assertIsNone(extract_device_id("some/other/topic", {}))


class NormalizationTests(TestCase):
    def test_reported_power_wins_over_derived(self):
        normalized = normalize_reading("KB-001", validate_message({"VG": 230, "IG": 5, "power": 900}))
        self.assertEqual(normalized.power, Decimal("900.00"))

    def test_power_derived_when_not_reported(self):
        normalized = normalize_reading("KB-001", validate_message({"VG": 230, "IG": 5}))
        self.assertEqual(normalized.power, Decimal("1150.00"))

    def test_explicit_grid_flag_beats_voltage_heuristic(self):
        # Voltage is above the 200V heuristic, but the device says otherwise.
        normalized = normalize_reading(
            "KB-001", validate_message({"VG": 230, "IG": 5, "grid_connected": 0})
        )
        self.assertFalse(normalized.grid_connected)

    def test_unknown_keys_are_kept_in_metrics(self):
        normalized = normalize_reading("KB-001", validate_message({"VG": 230, "rssi": -60}))
        self.assertEqual(normalized.metrics.get("rssi"), -60)

    def test_bad_numeric_does_not_lose_the_reading(self):
        # The bad field becomes None, NOT 0.00 — schema v2 Rule 1, an
        # unparseable value is a failed read, not a real zero reading. The
        # point of the test is that the rest of the reading survives, which
        # is what the IG assertion below checks.
        normalized = normalize_reading("KB-001", validate_message({"VG": "abc", "IG": 5}))
        self.assertIsNone(normalized.voltage)
        self.assertEqual(normalized.current, Decimal("5.00"))

    def test_backlog_detected_by_key_presence(self):
        normalized = normalize_reading(
            "KB-001", validate_message({"VG": 230, "queued_offline": 0})
        )
        self.assertTrue(normalized.queued_offline)


class ReadingInstanceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="owner@example.com", password="pw-test-12345")
        self.device = Device.objects.create(
            user=self.user, serial_number="KB-001", name="Test Device"
        )

    def test_unsynced_clock_stores_under_arrival_time_and_flags_it(self):
        normalized = normalize_reading("KB-001", validate_message({"VG": 230, "IG": 5}))
        obj, is_estimated = build_reading_instance(self.device, normalized)
        self.assertTrue(is_estimated)
        self.assertTrue(obj.timestamp_is_estimated)
        self.assertIsNotNone(obj.timestamp)

    def test_synced_clock_keeps_device_time(self):
        payload = {"VG": 230, "IG": 5, "timestamp": "2026-01-15 10:30:00"}
        normalized = normalize_reading("KB-001", validate_message(payload))
        obj, is_estimated = build_reading_instance(self.device, normalized)
        self.assertFalse(is_estimated)
        self.assertFalse(obj.timestamp_is_estimated)


class AggregateTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="owner2@example.com", password="pw-test-12345")
        self.device = Device.objects.create(
            user=self.user, serial_number="KB-002", name="Aggregating Device"
        )

    def test_reading_creates_hourly_aggregate(self):
        hour = timezone.now().replace(minute=0, second=0, microsecond=0)
        DeviceReading.objects.create(
            device=self.device,
            timestamp=hour + timedelta(minutes=5),
            voltage=Decimal("230.00"),
            current=Decimal("5.00"),
            power=Decimal("1000.00"),
        )
        aggregate = DeviceAggregate.objects.get(device=self.device, measurement_time=hour)
        # 1000 W averaged over the hour is 1 kWh.
        self.assertEqual(aggregate.energy_generated, Decimal("1.000"))
        self.assertEqual(aggregate.data_points_count, 1)

    def test_second_reading_recomputes_rather_than_accumulates(self):
        hour = timezone.now().replace(minute=0, second=0, microsecond=0)
        for minute, power in ((5, "1000.00"), (20, "2000.00")):
            DeviceReading.objects.create(
                device=self.device,
                timestamp=hour + timedelta(minutes=minute),
                voltage=Decimal("230.00"),
                current=Decimal("5.00"),
                power=Decimal(power),
            )
        aggregate = DeviceAggregate.objects.get(device=self.device, measurement_time=hour)
        self.assertEqual(aggregate.data_points_count, 2)
        # Average of 1000 and 2000 is 1500 W, i.e. 1.5 kWh — not 3.0.
        self.assertEqual(aggregate.energy_generated, Decimal("1.500"))


class LiveStatusTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="owner3@example.com", password="pw-test-12345")
        self.manufacturer = Manufacturer.objects.create(company_name="Test Co")
        self.device = Device.objects.create(
            user=self.user,
            manufacturer=self.manufacturer,
            serial_number="KB-003",
            name="Status Device",
        )

    def _reading(self, **kwargs):
        defaults = {
            "device": self.device,
            "timestamp": timezone.now(),
            "voltage": Decimal("230.00"),
            "current": Decimal("5.00"),
            "power": Decimal("1000.00"),
        }
        defaults.update(kwargs)
        return DeviceReading.objects.create(**defaults)

    def test_no_data_is_offline(self):
        self.assertEqual(self.device.live_status, "offline")
        self.assertFalse(self.device.is_online)

    def test_recent_ingest_is_live(self):
        self._reading()
        self.device.last_ingest_at = timezone.now()
        self.assertEqual(self.device.live_status, "live")

    def test_stale_ingest_is_offline(self):
        self._reading()
        self.device.last_ingest_at = timezone.now() - timedelta(hours=2)
        self.assertEqual(self.device.live_status, "offline")

    def test_backlog_replay_reads_as_recovering(self):
        self._reading(queued_offline=True)
        self.device.last_ingest_at = timezone.now()
        self.device.last_ingest_was_backlog = True
        self.assertEqual(self.device.live_status, "recovering")

    def test_unsynced_clock_reads_as_unsynced(self):
        self._reading(timestamp_is_estimated=True)
        self.device.last_ingest_at = timezone.now()
        self.device.last_ingest_was_quarantined = True
        self.assertEqual(self.device.live_status, "unsynced")

    def test_backlog_does_not_count_as_seen_live(self):
        self._reading(queued_offline=True)
        self.assertIsNone(self.device.last_seen_at)
        self.assertFalse(self.device.is_online)


class ApiEndpointTests(TestCase):
    """The endpoints the dashboard depends on, exercised through the API."""

    def setUp(self):
        from rest_framework.test import APIClient

        self.user = User.objects.create_user(
            email="api@example.com", password="pw-test-12345", is_verified=True
        )
        self.other = User.objects.create_user(
            email="other@example.com", password="pw-test-12345", is_verified=True
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

        self.device = Device.objects.create(
            user=self.user, serial_number="KB-API-1", name="Api Device", capacity=5000
        )
        self.hidden = Device.objects.create(
            user=self.user, serial_number="KB-API-2", name="Hidden Device", is_hidden=True
        )
        self.foreign = Device.objects.create(
            user=self.other, serial_number="KB-API-3", name="Someone Else's"
        )

    def _reading(self, device, minutes_ago=0, power="1000.00", **kwargs):
        defaults = {
            "device": device,
            "timestamp": timezone.now() - timedelta(minutes=minutes_ago),
            "voltage": Decimal("230.00"),
            "current": Decimal("5.00"),
            "power": Decimal(power),
            "temperature": 30.0,
        }
        defaults.update(kwargs)
        return DeviceReading.objects.create(**defaults)

    def test_overview_counts_only_own_visible_devices(self):
        self._reading(self.device)
        self._reading(self.foreign)
        self.device.last_ingest_at = timezone.now()
        self.device.save()

        response = self.client.get("/api/devices/devices/overview/")
        self.assertEqual(response.status_code, 200)
        # The hidden and the other user's device are both excluded.
        self.assertEqual(response.data["devices_total"], 1)
        self.assertEqual(response.data["devices_online"], 1)
        self.assertEqual(response.data["live_power_w"], 1000.0)
        self.assertEqual(response.data["total_capacity_w"], 5000.0)

    def test_overview_excludes_stale_devices_from_live_power(self):
        self._reading(self.device, minutes_ago=180)
        self.device.last_ingest_at = timezone.now() - timedelta(hours=3)
        self.device.save()

        response = self.client.get("/api/devices/devices/overview/")
        self.assertEqual(response.data["devices_online"], 0)
        # A device that stopped reporting must not keep contributing its last
        # known power to the fleet total.
        self.assertEqual(response.data["live_power_w"], 0)
        self.assertIsNone(response.data["avg_temperature_c"])

    def test_latest_telemetry_returns_newest_live_reading_per_device(self):
        self._reading(self.device, minutes_ago=30, power="500.00")
        newest = self._reading(self.device, minutes_ago=1, power="1500.00")
        # Backlog rows must never win, even when newer.
        self._reading(self.device, minutes_ago=0, power="9999.00", queued_offline=True)

        response = self.client.get("/api/devices/devices/latest_telemetry/")
        self.assertEqual(response.status_code, 200)
        row = response.data[str(self.device.id)]
        self.assertEqual(row["id"], newest.id)
        self.assertEqual(float(row["power"]), 1500.0)

    def test_latest_telemetry_excludes_other_users(self):
        self._reading(self.foreign)
        response = self.client.get("/api/devices/devices/latest_telemetry/")
        self.assertNotIn(str(self.foreign.id), response.data)

    def test_generation_buckets_readings_for_short_ranges(self):
        self._reading(self.device, minutes_ago=10)
        self._reading(self.device, minutes_ago=20)

        response = self.client.get("/api/devices/devices/generation/?range=1h")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["bucket"], "minute")
        self.assertEqual(len(response.data["points"]), 2)

    def test_generation_uses_daily_buckets_for_long_ranges(self):
        self._reading(self.device, minutes_ago=60)
        response = self.client.get("/api/devices/devices/generation/?range=30d")
        self.assertEqual(response.data["bucket"], "day")

    def test_generation_rejects_a_malformed_range(self):
        response = self.client.get("/api/devices/devices/generation/?range=forever")
        self.assertEqual(response.status_code, 400)

    def test_endpoints_require_authentication(self):
        from rest_framework.test import APIClient

        anon = APIClient()
        for path in (
            "/api/devices/devices/overview/",
            "/api/devices/devices/latest_telemetry/",
            "/api/devices/devices/generation/",
        ):
            self.assertEqual(anon.get(path).status_code, 401, path)


class ExtendedParameterTests(TestCase):
    """Three-phase AC, MPPT strings and the device's own counters."""

    def test_three_phase_values_are_parsed(self):
        payload = {
            "Ua": 231.4, "Ub": 229.8, "Uc": 233.1,
            "Ia": 4.8, "Ib": 4.7, "Ic": 4.9,
            "F": 50.02, "Q": 180.5, "S": 1130.2, "power": 1110.7,
        }
        n = normalize_reading("KB-1", validate_message(payload))
        self.assertEqual(n.voltage_a, Decimal("231.40"))
        self.assertEqual(n.voltage_c, Decimal("233.10"))
        self.assertEqual(n.current_b, Decimal("4.70"))
        self.assertEqual(n.grid_frequency, Decimal("50.02"))
        self.assertEqual(n.reactive_power, Decimal("180.50"))
        self.assertEqual(n.apparent_power, Decimal("1130.20"))

    def test_single_phase_device_leaves_other_phases_null(self):
        # Absent phases must stay None, not be invented as 0 — a missing reading
        # and a genuine zero volts mean very different things.
        n = normalize_reading("KB-1", validate_message({"Ua": 231.0, "power": 900}))
        self.assertEqual(n.voltage_a, Decimal("231.00"))
        self.assertIsNone(n.voltage_b)
        self.assertIsNone(n.voltage_c)

    def test_strings_parsed_from_a_list(self):
        payload = {"strings": [{"voltage": 620.0, "current": 3.0}, {"voltage": 610.0, "current": 2.8}]}
        n = normalize_reading("KB-1", validate_message(payload))
        self.assertEqual(len(n.pv_strings), 2)
        # Power is derived when the device reports only V and I.
        self.assertEqual(n.pv_strings[0]["power"], 1860.0)
        self.assertEqual(n.pv_strings[1]["index"], 2)

    def test_strings_parsed_from_flat_keys(self):
        payload = {"PV1_V": 620.0, "PV1_I": 3.0, "PV2_V": 615.0, "PV2_I": 2.9, "PV2_P": 1800.0}
        n = normalize_reading("KB-1", validate_message(payload))
        self.assertEqual([s["index"] for s in n.pv_strings], [1, 2])
        self.assertEqual(n.pv_strings[0]["power"], 1860.0)
        # A reported power is kept as-is rather than recomputed.
        self.assertEqual(n.pv_strings[1]["power"], 1800.0)

    def test_dc_total_derived_from_strings_when_absent(self):
        payload = {"strings": [{"voltage": 600.0, "current": 2.0}, {"voltage": 600.0, "current": 1.0}]}
        n = normalize_reading("KB-1", validate_message(payload))
        self.assertEqual(n.total_dc_power, Decimal("1800.00"))

    def test_efficiency_derived_from_dc_and_ac(self):
        payload = {"power": 900.0, "Pdc": 1000.0}
        n = normalize_reading("KB-1", validate_message(payload))
        self.assertEqual(n.efficiency, Decimal("90.00"))

    def test_efficiency_not_invented_without_dc_input(self):
        # At night there is no DC input; reporting 0% efficiency would be a
        # fabricated reading rather than an absent one.
        n = normalize_reading("KB-1", validate_message({"power": 0.0}))
        self.assertIsNone(n.efficiency)

    def test_device_counters_and_health_are_parsed(self):
        payload = {
            "E_today": 18.42, "E_total": 14337.5,
            "h_today": 9.5, "h_total": 9813.0,
            "T_inv": 41.2, "T_heatsink": 55.8,
            "Riso": 4200.0, "I_leak": 12.345, "status": "Grid Connected",
        }
        n = normalize_reading("KB-1", validate_message(payload))
        self.assertEqual(n.today_energy_kwh, Decimal("18.420"))
        self.assertEqual(n.total_energy_kwh, Decimal("14337.500"))
        self.assertEqual(n.today_runtime_hours, Decimal("9.50"))
        self.assertEqual(n.internal_temperature, 41.2)
        self.assertEqual(n.heatsink_temperature, 55.8)
        self.assertEqual(n.insulation_resistance, Decimal("4200.00"))
        self.assertEqual(n.leakage_current, Decimal("12.345"))
        self.assertEqual(n.device_status, "Grid Connected")

    def test_new_parameter_keys_do_not_leak_into_metrics(self):
        # metrics is for genuinely unmodelled keys; a parameter with a column
        # appearing there too would be stored twice and drift.
        n = normalize_reading("KB-1", validate_message({"Ua": 231.0, "Riso": 4200.0, "rssi": -60}))
        self.assertEqual(n.metrics, {"rssi": -60})

    def test_extended_fields_persist_through_the_model(self):
        user = User.objects.create_user(email="ext@example.com", password="pw-test-12345")
        device = Device.objects.create(user=user, serial_number="KB-EXT", name="Ext")
        payload = {"Ua": 231.4, "Ib": 4.7, "F": 50.01, "strings": [{"voltage": 600.0, "current": 2.0}]}
        n = normalize_reading("KB-EXT", validate_message(payload))
        obj, _ = build_reading_instance(device, n)
        obj.save()

        stored = DeviceReading.objects.get(pk=obj.pk)
        self.assertEqual(stored.voltage_a, Decimal("231.40"))
        self.assertEqual(stored.current_b, Decimal("4.70"))
        self.assertEqual(stored.grid_frequency, Decimal("50.01"))
        self.assertEqual(len(stored.pv_strings), 1)
        self.assertEqual(stored.total_dc_power, Decimal("1200.00"))


class ChartEndpointTests(TestCase):
    """The aggregate endpoints behind the dashboard charts."""

    def setUp(self):
        from rest_framework.test import APIClient

        self.user = User.objects.create_user(
            email="charts@example.com", password="pw-test-12345", is_verified=True
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.device = Device.objects.create(
            user=self.user, serial_number="KB-CHART", name="Chart Device", capacity=5000
        )
        hour = timezone.now().replace(minute=0, second=0, microsecond=0)
        for offset in range(4):
            DeviceReading.objects.create(
                device=self.device,
                timestamp=hour - timedelta(hours=offset),
                voltage=Decimal("230.00"),
                current=Decimal("5.00"),
                power=Decimal("1000.00"),
            )

    def test_energy_summary_buckets_by_day(self):
        response = self.client.get("/api/devices/devices/energy_summary/?period=day")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["period"], "day")
        self.assertGreater(len(response.data["points"]), 0)
        self.assertGreater(response.data["total_energy_kwh"], 0)

    def test_energy_summary_rejects_bad_period(self):
        response = self.client.get("/api/devices/devices/energy_summary/?period=fortnight")
        self.assertEqual(response.status_code, 400)

    def test_comparison_aligns_series_on_shared_buckets(self):
        response = self.client.get("/api/devices/devices/comparison/?range=7d")
        self.assertEqual(response.status_code, 200)
        buckets = response.data["buckets"]
        self.assertGreater(len(buckets), 0)
        for entry in response.data["series"]:
            # Every series must span the same bucket list, or the client would
            # have to guess how to align them.
            self.assertEqual(len(entry["values"]), len(buckets))

    def test_overview_reports_status_breakdown_and_environmental(self):
        self.device.last_ingest_at = timezone.now()
        self.device.save()
        response = self.client.get("/api/devices/devices/overview/")
        self.assertEqual(response.data["status_breakdown"]["live"], 1)
        self.assertEqual(response.data["status_breakdown"]["offline"], 0)
        self.assertGreater(response.data["co2_avoided_kg"], 0)
        self.assertGreater(response.data["trees_equivalent"], 0)

    def test_chart_endpoints_require_authentication(self):
        from rest_framework.test import APIClient

        anon = APIClient()
        for path in (
            "/api/devices/devices/energy_summary/",
            "/api/devices/devices/comparison/",
        ):
            self.assertEqual(anon.get(path).status_code, 401, path)


class InverterIdTests(TestCase):
    """The Modbus slave address carried alongside telemetry.

    One RS485 bus holds several inverters behind a single gateway, so a reading
    that does not say which unit answered cannot be traced back to hardware.
    """

    def test_parsed_from_payload(self):
        n = normalize_reading("KB-1", validate_message({"VG": 231.0, "inverter_id": 3}))
        self.assertEqual(n.inverter_id, 3)

    def test_accepts_gateway_aliases(self):
        for key in ("inverter_id", "unit", "unit_id", "slave_id"):
            n = normalize_reading("KB-1", validate_message({"VG": 231.0, key: 7}))
            self.assertEqual(n.inverter_id, 7, key)

    def test_string_form_is_coerced(self):
        # Firmware JSON often quotes numbers.
        n = normalize_reading("KB-1", validate_message({"VG": 231.0, "inverter_id": "12"}))
        self.assertEqual(n.inverter_id, 12)

    def test_absent_is_zero_for_direct_mqtt_devices(self):
        # 0 rather than None: inverter_id is part of the reading's unique key
        # (device, inverter_id, timestamp), and a nullable column there would
        # stop Postgres deduplicating these devices at all.
        n = normalize_reading("KB-1", validate_message({"VG": 231.0}))
        self.assertEqual(n.inverter_id, 0)

    def test_out_of_range_address_is_dropped_not_stored(self):
        # Modbus addresses are 1-247, so a bad one collapses to the 0 sentinel.
        # 0 can never match a real unit on the bus, which is the property this
        # test has always been protecting.
        for bad in (0, 248, 999, -1, "abc", None, True):
            n = normalize_reading("KB-1", validate_message({"VG": 231.0, "inverter_id": bad}))
            self.assertEqual(n.inverter_id, 0, bad)

    def test_bad_address_does_not_lose_the_reading(self):
        n = normalize_reading("KB-1", validate_message({"VG": 231.0, "IG": 4.0, "inverter_id": 0}))
        self.assertEqual(n.inverter_id, 0)
        self.assertEqual(n.voltage, Decimal("231.00"))

    def test_not_duplicated_into_metrics(self):
        # It has a column now, so it must not also land in the catch-all blob.
        n = normalize_reading("KB-1", validate_message({"VG": 231.0, "inverter_id": 3}))
        self.assertNotIn("inverter_id", n.metrics)

    def test_persisted_on_the_reading_row(self):
        user = User.objects.create_user(email="unit@test.com", password="x")
        device = Device.objects.create(user=user, name="Inv", serial_number="HW-UNIT-3")
        n = normalize_reading("HW-UNIT-3", validate_message({
            "VG": 231.0, "IG": 4.0, "inverter_id": 3,
            "timestamp": "2026-01-15 10:30:00",
        }))
        instance, _ = build_reading_instance(device, n)
        instance.save()
        self.assertEqual(DeviceReading.objects.get(pk=instance.pk).inverter_id, 3)


class HopewindPayloadInverterIdTests(TestCase):
    """The gateway stamps the address it polled, so the two ends agree."""

    def test_gateway_includes_the_polled_unit(self):
        from .protocols import hopewind as hw

        payload = hw.to_portal_payload({"power_w": 1000.0}, "HW-123", inverter_id=5)
        self.assertEqual(payload["inverter_id"], 5)
        # And it survives the round trip back through ingestion.
        self.assertEqual(normalize_reading("HW-123", validate_message(payload)).inverter_id, 5)

    def test_omitted_when_no_bus_context(self):
        from .protocols import hopewind as hw

        self.assertNotIn("inverter_id", hw.to_portal_payload({"power_w": 1000.0}, "HW-123"))


class UpsertFieldSyncTests(TestCase):
    """The batch upsert must write every column build_reading_defaults() sets.

    A field missing from UPSERT_FIELDS is silently NOT updated on conflict, so
    a redelivery or backlog replay leaves a stale value behind — which looks
    like corrupt data rather than a missing config line.
    """

    def test_upsert_fields_cover_every_default(self):
        from .management.commands.consume_device_queue import UPSERT_FIELDS

        n = normalize_reading("KB-1", validate_message({"VG": 231.0}))
        expected = set(build_reading_defaults(n)) | {"timestamp_is_estimated"}
        self.assertEqual(
            expected - set(UPSERT_FIELDS),
            set(),
            "columns written by build_reading_defaults() but absent from UPSERT_FIELDS",
        )
