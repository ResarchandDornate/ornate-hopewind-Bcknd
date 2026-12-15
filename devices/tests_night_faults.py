"""Night-time zero-generation faults are hidden from every fault surface."""
from datetime import datetime, timezone as dt_tz

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from devices.models import Device, DeviceReading
from devices.solar import is_night_fault, sun_elevation_deg

# Okhla, Delhi. 14 Dec 2026: sunset ~17:28 IST.
DUSK = datetime(2026, 12, 14, 12, 29, tzinfo=dt_tz.utc)      # 17:59 IST, sun -7.5
MORNING = datetime(2026, 12, 12, 2, 34, tzinfo=dt_tz.utc)    # 08:04 IST, sun +10.7
NOON = datetime(2026, 12, 14, 6, 30, tzinfo=dt_tz.utc)       # 12:00 IST


class SunTests(TestCase):
    def test_elevation_matches_known_points(self):
        self.assertLess(sun_elevation_deg(DUSK, 28.53, 77.27), -5)
        self.assertGreater(sun_elevation_deg(MORNING, 28.53, 77.27), 8)
        self.assertGreater(sun_elevation_deg(NOON, 28.53, 77.27), 35)


@override_settings(ALLOWED_HOSTS=["testserver"])
class NightFaultTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(email="night@example.com", password="x" * 12)
        self.device = Device.objects.create(user=user, serial_number="GW-NIGHT")
        self.client = APIClient()
        self.client.force_authenticate(user=user)

    def reading(self, ts, power, unit=1):
        return DeviceReading.objects.create(
            device=self.device, inverter_id=unit, timestamp=ts, power=power,
            hw_fault=True, fault_bitmask="0x00000010", active_faults=["FT5=1"],
            queued_offline=False,
        )

    def test_rule(self):
        self.assertTrue(is_night_fault(self.reading(DUSK, 0)))
        # Sun up at 0 W is a real daytime fault: shown.
        self.assertFalse(is_night_fault(self.reading(MORNING, 0, unit=2)))
        # Generating: never hidden.
        self.assertFalse(is_night_fault(self.reading(NOON, 5000, unit=3)))

    @override_settings(HIDE_NIGHT_FAULTS=False)
    def test_switch_off(self):
        self.assertFalse(is_night_fault(self.reading(DUSK, 0)))

    def test_faults_endpoint_hides_night_only(self):
        self.reading(DUSK, 0)
        self.reading(MORNING, 0, unit=2)
        body = self.client.get("/api/devices/devices/faults/").json()
        times = [row["timestamp"] for row in body["history"]]
        self.assertEqual(len(times), 1)
        self.assertTrue(times[0].startswith("2026-12-12"))

    def test_latest_views_strip_night_fault(self):
        self.reading(DUSK, 0)
        units = self.client.get(f"/api/devices/devices/{self.device.id}/units/").json()["units"]
        self.assertEqual(units[0]["latest"]["active_faults"], [])
        self.assertFalse(units[0]["latest"]["hw_fault"])
        latest = self.client.get("/api/devices/devices/latest_telemetry/").json()[str(self.device.id)]
        self.assertFalse(latest["hw_fault"])
        self.assertEqual(latest["active_faults"], [])
        self.assertTrue(latest["night_faults_hidden"])
        self.assertEqual(self.client.get("/api/devices/devices/overview/").json()["active_faults"], 0)
        fleet = self.client.get("/api/devices/devices/fleet-summary/").json()[str(self.device.id)]
        self.assertEqual(fleet["units_faulted"], 0)
        site = self.client.get(f"/api/devices/devices/{self.device.id}/site-summary/").json()
        self.assertEqual(site["active_faults"], [])
        # Stored data untouched.
        r = DeviceReading.objects.get(device=self.device)
        self.assertTrue(r.hw_fault)
        self.assertEqual(r.active_faults, ["FT5=1"])
