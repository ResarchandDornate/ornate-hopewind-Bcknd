"""MNRE draft annexure-2 payloads (OSL-DL-* SunSpec dataloggers)."""

import json
from datetime import datetime
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from devices.management.commands.consume_device_queue import Command
from devices.models import Device, DeviceReading
from devices.services import (
    extract_device_id,
    is_mnre_payload,
    mnre_to_internal,
    normalize_reading,
    validate_message,
)

TOPIC = "ornate/default/OSL-DL-A4C1387F/mnre/data"

# Verbatim from the hardware team's MNRE_SERVER_TEST_SAMPLE.json.
SAMPLE = {
    "schema": "mnre-draft-annexure-2", "uplink": "WiFi", "source": "SUNSPEC",
    "backlog": False, "gateway_serial": "OSL-DL-A4C1387F", "IMEI": "123456789012345",
    "VD": 5, "TIMESTAMP": "2026-12-01 10:30:00", "DATE": 261201, "MAXINDEX": 288,
    "INDEX": 127, "LOAD": 0, "STINTERVAL": 5, "MSGID": 0, "POTP": 0, "COTP": 0,
    "IG-1-0---ASN_32": "FRONIUS123", "IG-1-0---IST": 1,
    "IG-1-0---DCV1": 400.0, "IG-1-0---DCI1": 8.0, "IG-1-0---DCKW1": 3.2,
    "IG-1-0---DCV2": 410.0, "IG-1-0---DCI2": 8.1, "IG-1-0---DCKW2": 3.3,
    "IG-1-0---RPHV": 230.0, "IG-1-0---RPHI": 10.0, "IG-1-0---POWR": 2.295,
    "IG-1-0---YPHV": 231.0, "IG-1-0---YPHI": 11.0, "IG-1-0---POWY": 2.536,
    "IG-1-0---BPHV": 229.0, "IG-1-0---BPHI": 12.0, "IG-1-0---POWB": 2.743,
    "IG-1-0---POW": 6.5, "IG-1-0---TKWH": None, "IG-1-0---TON": None,
    "IG-1-0---LKWH": 12345.6, "IG-1-0---LON": None, "IG-1-0---TEMP": 45.0,
    "IG-1-0---FREQ": 50.0, "IG-1-0---PF": 0.998, "IG-1-0---APOW": 6.512,
    "IG-1-0---RPOW": 0.4,
    "IG-1-0---FT1": 0, "IG-1-0---FT2": 0, "IG-1-0---FT3": 0, "IG-1-0---FT4": 0,
    "IG-1-0---FT5": 0,
    "FAULT_MAPPING": "generic_only", "PHASE_POWER_METHOD": "V*I*PF_estimate",
}


def _normalized(point):
    return normalize_reading("OSL-DL-A4C1387F", validate_message(point))


class MnreParsingTests(TestCase):
    def test_routing_and_identity(self):
        self.assertTrue(is_mnre_payload(TOPIC, SAMPLE))
        self.assertTrue(is_mnre_payload("ornate/x/y/inv/1/data", SAMPLE))  # by schema
        self.assertFalse(is_mnre_payload("ornate/x/y/inv/1/data", {"v": 2}))
        self.assertEqual(extract_device_id(TOPIC, {}), "OSL-DL-A4C1387F")
        self.assertEqual(extract_device_id("other/topic", SAMPLE), "OSL-DL-A4C1387F")

    def test_sample_maps_to_columns_with_si_units(self):
        points = mnre_to_internal(SAMPLE)
        self.assertEqual(len(points), 1)
        n = _normalized(points[0])
        self.assertEqual(n.inverter_id, 1)
        self.assertEqual(n.power, Decimal("6500.00"))           # kW -> W
        self.assertEqual(n.apparent_power, Decimal("6512.00"))
        self.assertEqual(n.reactive_power, Decimal("400.00"))
        self.assertEqual((n.voltage_a, n.voltage_b, n.voltage_c),
                         (Decimal("230.00"), Decimal("231.00"), Decimal("229.00")))
        self.assertEqual(n.current, Decimal("11.00"))           # mean of 10/11/12
        self.assertEqual(n.grid_frequency, Decimal("50.00"))
        self.assertEqual(n.power_factor, Decimal("0.9980"))
        self.assertEqual(n.internal_temperature, 45.0)
        self.assertEqual(n.total_energy_kwh, Decimal("12345.600"))
        self.assertIsNone(n.today_energy_kwh)                   # null stays null
        self.assertEqual(n.total_dc_power, Decimal("6500.00"))
        self.assertEqual([s["power"] for s in n.pv_strings], [3200.0, 3300.0])
        self.assertEqual(n.pv_strings[0]["voltage"], 400.0)
        self.assertFalse(n.hw_fault)
        self.assertEqual(n.active_faults, [])
        self.assertFalse(n.queued_offline)
        self.assertEqual(n.timestamp, datetime(2026, 12, 1, 5, 0, tzinfo=ZoneInfo("UTC")))
        self.assertEqual(n.metrics["mnre_asn_32"], "FRONIUS123")
        self.assertEqual(n.metrics["IMEI"], "123456789012345")

    def test_multiple_inverters_faults_and_backlog(self):
        doc = dict(SAMPLE, backlog=True)
        doc.update({"IG-2-0---POW": 1.0, "IG-2-0---FT3": 17})
        points = mnre_to_internal(doc)
        self.assertEqual([p["inverter_id"] for p in points], [1, 2])
        second = _normalized(points[1])
        self.assertTrue(second.hw_fault)
        self.assertEqual(second.active_faults, ["FT3=17"])
        self.assertTrue(second.queued_offline)
        self.assertEqual(second.power, Decimal("1000.00"))


@override_settings(CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}})
class MnreQueueIngestTests(TestCase):
    def test_batch_writes_reading_for_gateway(self):
        get_user_model().objects.create_superuser(email="admin@example.com", password="x")
        cmd = Command()
        cmd.channel_layer = None
        with mock.patch("devices.management.commands.consume_device_queue.ack") as ack:
            cmd._process_batch([("1-0", {"topic": TOPIC, "payload": json.dumps(SAMPLE)})])
        ack.assert_called_once()
        device = Device.objects.get(serial_number="OSL-DL-A4C1387F")
        reading = DeviceReading.objects.get(device=device)
        self.assertEqual(reading.inverter_id, 1)
        self.assertEqual(reading.power, Decimal("6500.00"))


class MnreVariantTests(TestCase):
    def test_single_phase_is_keys_and_unsynced_clock(self):
        doc = {"schema": "mnre-draft-annexure-2", "TIMESTAMP": None, "DATE": None,
               "IS-3-0---POW": 2.0, "IS-3-0---LKWH": 10.5, "IS-3-0---FT5": 1,
               "IS-3-0---FT1": None}
        (point,) = mnre_to_internal(doc)
        n = _normalized(point)
        self.assertEqual(n.inverter_id, 3)
        self.assertEqual(n.power, Decimal("2000.00"))
        self.assertIsNone(n.timestamp)          # stored under arrival time, flagged
        self.assertTrue(n.hw_fault)
        self.assertEqual(n.active_faults, ["FT5=1"])


class InverterCommandTests(TestCase):
    PUB = "devices.commands._publish"

    def setUp(self):
        from rest_framework.test import APIClient

        User = get_user_model()
        self.staff = User.objects.create_user(email="ops@example.com", password="x", is_staff=True)
        self.plain = User.objects.create_user(email="user@example.com", password="x")
        self.device = Device.objects.create(user=self.staff, serial_number="OSL-DL-A4C1387F", name="GW")
        DeviceReading.objects.create(device=self.device, inverter_id=1,
                                     timestamp=datetime(2026, 12, 1, 5, 0, tzinfo=ZoneInfo("UTC")))
        self.client = APIClient()
        self.client.force_authenticate(self.staff)
        self.url = f"/api/devices/devices/{self.device.pk}/units/1/command/"

    def _settings(self):
        return override_settings(CMD_MQTT_HOST="broker.test")

    def test_staff_command_publishes_non_retained_with_fresh_msgid(self):
        with self._settings(), mock.patch(self.PUB) as pub:
            r1 = self.client.post(self.url, {"cmd": "start", "confirm": True}, format="json")
            r2 = self.client.post(self.url, {"cmd": "start", "confirm": True}, format="json")
        self.assertEqual(r1.status_code, 202, r1.content)
        self.assertEqual(r1.data["status"], "sent")
        topic, body = pub.call_args_list[0].args
        self.assertEqual(topic, "ornate/default/OSL-DL-A4C1387F/inv/1/cmd")
        self.assertEqual(body["cmd"], "start")
        self.assertEqual(body["unit"], 1)
        self.assertNotEqual(r1.data["msgid"], r2.data["msgid"])

    def test_guards(self):
        with self._settings(), mock.patch(self.PUB) as pub:
            self.assertEqual(self.client.post(self.url, {"cmd": "start"}, format="json").status_code, 400)
            self.assertEqual(self.client.post(self.url, {"cmd": "boom", "confirm": True}, format="json").status_code, 400)
            bad_unit = self.url.replace("/units/1/", "/units/9/")
            self.assertEqual(self.client.post(bad_unit, {"cmd": "start", "confirm": True}, format="json").status_code, 404)
            self.client.force_authenticate(self.plain)
            self.assertEqual(self.client.post(self.url, {"cmd": "start", "confirm": True}, format="json").status_code, 403)
        pub.assert_not_called()
        self.client.force_authenticate(self.staff)
        # Force "not configured" explicitly and keep the publisher mocked: on a
        # server whose env carries the real CMD_MQTT_* settings, the unpatched
        # call used to publish a real command to HiveMQ.
        with override_settings(CMD_MQTT_HOST=""), mock.patch(self.PUB) as pub:
            r = self.client.post(self.url, {"cmd": "start", "confirm": True}, format="json")
        self.assertEqual(r.status_code, 503)              # not configured
        pub.assert_not_called()

    def test_publish_failure_is_logged_and_502(self):
        with self._settings(), mock.patch(self.PUB, side_effect=TimeoutError("no puback")):
            r = self.client.post(self.url, {"cmd": "shutdown", "confirm": True}, format="json")
        self.assertEqual(r.status_code, 502)
        self.assertEqual(r.data["status"], "publish_failed")
        self.assertIn("no puback", r.data["publish_error"])

    def test_response_and_echo_via_queue(self):
        with self._settings(), mock.patch(self.PUB):
            msgid = self.client.post(self.url, {"cmd": "start", "confirm": True}, format="json").data["msgid"]
        base = "ornate/default/OSL-DL-A4C1387F/inv/1/cmd"
        reply = {"v": 2, "msgid": msgid, "unit": 1, "cmd": "start", "status": "success",
                 "success": True, "modbus_ack": True, "ts": 1796100000}
        cmd = Command()
        cmd.channel_layer = None
        with mock.patch("devices.management.commands.consume_device_queue.ack"):
            cmd._process_batch([
                ("1-0", {"topic": base, "payload": json.dumps({"cmd": "start", "unit": 1, "msgid": msgid})}),
                ("1-1", {"topic": base + "/response", "payload": json.dumps(reply)}),
            ])
        self.assertEqual(DeviceReading.objects.filter(device=self.device).count(), 1)  # echo not stored
        history = self.client.get(f"/api/devices/devices/{self.device.pk}/commands/").data["results"]
        self.assertEqual(history[0]["status"], "success")
        self.assertEqual(history[0]["response"]["modbus_ack"], True)


# The device team's EM6400 sample, with real-looking numbers in place of zeros.
METER_SAMPLE = {
    "VD": 5, "TIMESTAMP": "2026-12-03 11:00:00", "MAXINDEX": 96, "INDEX": 1, "LOAD": 0,
    "STINTERVAL": 15, "MSGID": "", "DATE": 261203, "IMEI": "865785080242167",
    "ASN_22": "EM6400-0001", "MTDET": "registered", "POTP": None, "COTP": None,
    "MS-1-0---DATE": 261203, "MS-1-0---TIME": 110000,
    "MS-1-0---IR": 10.0, "MS-1-0---IY": 11.0, "MS-1-0---IB": 12.0,
    "MS-1-0---VRN": 230.0, "MS-1-0---VYN": 231.0, "MS-1-0---VBN": 229.0,
    "MS-1-0---VRY": 398.0, "MS-1-0---VYB": 399.0, "MS-1-0---VBR": 397.0,
    "MS-1-0---PFR": 0.99, "MS-1-0---PFY": 0.98, "MS-1-0---PFB": 0.97, "MS-1-0---PF": 0.98,
    "MS-1-0---FRQ": 50.01,
    "MS-1-0---POWR": 2.2, "MS-1-0---POWY": 2.4, "MS-1-0---POWB": 2.6, "MS-1-0---POW": 7.2,
    "MS-1-0---RPOWR": 0.1, "MS-1-0---RPOWY": 0.1, "MS-1-0---RPOWB": 0.1, "MS-1-0---RPOW": 0.3,
    "MS-1-0---APOWR": 2.3, "MS-1-0---APOWY": 2.5, "MS-1-0---APOWB": 2.7, "MS-1-0---APOW": 7.5,
    "MS-1-0---KWHIMP": 1500.5, "MS-1-0---KWHEXP": 9200.25, "MS-1-0---KWHNET": -7699.75,
    "MS-1-0---KVAHIMP": 1600.0, "MS-1-0---KVAHEXP": 9400.0, "MS-1-0---KVAHNET": None,
}


class MeterParsingTests(TestCase):
    def test_meter_sample_maps_to_columns(self):
        from devices.services import mnre_meter_points

        self.assertTrue(is_mnre_payload("ornate/s/GW/meter/data", {}))
        self.assertTrue(is_mnre_payload("anything", METER_SAMPLE))      # MS- keys alone
        self.assertEqual(mnre_to_internal(METER_SAMPLE), [])             # no inverter rows
        (m,) = mnre_meter_points(METER_SAMPLE)
        self.assertEqual(m["meter_id"], 1)
        self.assertEqual(m["meter_serial"], "EM6400-0001")
        self.assertEqual(m["voltage_a"], Decimal("230.00"))
        self.assertEqual(m["voltage_ab"], Decimal("398.00"))
        self.assertEqual(m["current_c"], Decimal("12.00"))
        self.assertEqual(m["power"], Decimal("7200.00"))                 # kW -> W
        self.assertEqual(m["power_b"], Decimal("2400.00"))
        self.assertEqual(m["reactive_power"], Decimal("300.00"))
        self.assertEqual(m["apparent_power_c"], Decimal("2700.00"))
        self.assertEqual(m["power_factor_a"], Decimal("0.9900"))
        self.assertEqual(m["grid_frequency"], Decimal("50.01"))
        self.assertEqual(m["energy_export_kwh"], Decimal("9200.250"))
        self.assertEqual(m["energy_net_kwh"], Decimal("-7699.750"))
        self.assertIsNone(m["apparent_energy_net_kvah"])                 # null stays null
        self.assertEqual(m["timestamp"], datetime(2026, 12, 3, 5, 30, tzinfo=ZoneInfo("UTC")))
        self.assertEqual(m["metrics"]["MTDET"], "registered")
        self.assertEqual(m["metrics"]["ms_time"], 110000)

    def test_meter_own_date_time_when_envelope_clock_missing(self):
        from devices.services import mnre_meter_points

        (m,) = mnre_meter_points(dict(METER_SAMPLE, TIMESTAMP=None))
        self.assertEqual(m["timestamp"], datetime(2026, 12, 3, 5, 30, tzinfo=ZoneInfo("UTC")))

    def test_combined_message_splits_inverter_and_meter(self):
        from devices.services import mnre_meter_points

        combined = dict(SAMPLE, **{k: v for k, v in METER_SAMPLE.items() if k.startswith("MS-")})
        combined["ASN_22"] = "EM6400-0001"
        inv = mnre_to_internal(combined)
        self.assertEqual(len(inv), 1)
        self.assertFalse(any(k.startswith("MS-") or k == "ASN_22" for k in inv[0]))
        self.assertEqual(len(mnre_meter_points(combined)), 1)


@override_settings(CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}})
class MeterQueueIngestTests(TestCase):
    def test_parallel_streams_stored_apart_and_served(self):
        from rest_framework.test import APIClient

        from devices.models import MeterReading

        user = get_user_model().objects.create_superuser(email="admin@example.com", password="x")
        combined = dict(SAMPLE, **{k: v for k, v in METER_SAMPLE.items() if k.startswith("MS-")})
        combined["ASN_22"] = "EM6400-0001"
        cmd = Command()
        cmd.channel_layer = None
        with mock.patch("devices.management.commands.consume_device_queue.ack"):
            cmd._process_batch([
                ("1-0", {"topic": TOPIC, "payload": json.dumps(combined)}),
                # Meter alone on its own topic, one interval later.
                ("1-1", {"topic": "ornate/default/OSL-DL-A4C1387F/meter/data",
                         "payload": json.dumps(dict(METER_SAMPLE, TIMESTAMP="2026-12-03 11:15:00"))}),
            ])
        device = Device.objects.get(serial_number="OSL-DL-A4C1387F")
        self.assertEqual(DeviceReading.objects.filter(device=device).count(), 1)   # inverter only
        self.assertEqual(MeterReading.objects.filter(device=device).count(), 2)
        self.assertEqual(DeviceReading.objects.get(device=device).power, Decimal("6500.00"))

        client = APIClient()
        client.force_authenticate(user)
        body = client.get(f"/api/devices/devices/{device.pk}/meter/?start=2026-12-01T00:00:00Z").data
        self.assertEqual(body["meters"][0]["meter_serial"], "EM6400-0001")
        self.assertEqual(len(body["results"]), 2)
        self.assertEqual(str(body["meters"][0]["latest"]["timestamp"])[:16], "2026-12-03 05:45")


@override_settings(CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}})
class HourBucketTests(TestCase):
    """The same reading sent as v2 (UTC epoch) and MNRE (IST string) must land in
    ONE hourly row — it used to land in a :00 row and a :30 row and count twice."""

    def test_v2_and_mnre_same_reading_one_hour_row(self):
        from devices.models import DeviceAggregate
        from devices.signals import hour_bucket

        get_user_model().objects.create_superuser(email="admin@example.com", password="x")
        ist = datetime(2026, 12, 3, 12, 9, 15, tzinfo=ZoneInfo("Asia/Kolkata"))
        self.assertEqual(hour_bucket(ist), datetime(2026, 12, 3, 6, 0, tzinfo=ZoneInfo("UTC")))
        self.assertEqual(hour_bucket(datetime(2026, 12, 3, 12, 9)),   # naive = IST
                         datetime(2026, 12, 3, 6, 0, tzinfo=ZoneInfo("UTC")))

        v2 = {"v": 2, "p": 9000.0, "id": 1, "ts": int(ist.timestamp())}
        mnre = dict(SAMPLE, TIMESTAMP="2026-12-03 12:09:15")
        cmd = Command()
        cmd.channel_layer = None
        with mock.patch("devices.management.commands.consume_device_queue.ack"):
            cmd._process_batch([
                ("1-0", {"topic": "ornate/default/OSL-DL-A4C1387F/inv/1/data", "payload": json.dumps(v2)}),
                ("1-1", {"topic": TOPIC, "payload": json.dumps(mnre)}),
            ])
        device = Device.objects.get(serial_number="OSL-DL-A4C1387F")
        self.assertEqual(DeviceReading.objects.filter(device=device).count(), 1)
        rows = list(DeviceAggregate.objects.filter(device=device).values_list("measurement_time", flat=True))
        self.assertEqual(rows, [datetime(2026, 12, 3, 6, 0, tzinfo=ZoneInfo("UTC"))])

    def test_rebuild_covers_real_inverters(self):
        from django.core.management import call_command

        from devices.models import DeviceAggregate

        user = get_user_model().objects.create_superuser(email="admin@example.com", password="x")
        device = Device.objects.create(user=user, serial_number="GW-R", name="GW")
        for unit in (1, 2):
            DeviceReading.objects.bulk_create([DeviceReading(
                device=device, inverter_id=unit, power=Decimal("1000"),
                timestamp=datetime(2026, 12, 3, 6, m, tzinfo=ZoneInfo("UTC"))) for m in (0, 30)])
        call_command("rebuild_aggregates", "--days", "0", stdout=open("/dev/null", "w"))
        self.assertEqual(sorted(DeviceAggregate.objects.filter(device=device)
                                .values_list("inverter_id", flat=True)), [1, 2])
