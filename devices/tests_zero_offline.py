"""An inverter producing nothing for 20 minutes reads as offline."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from devices.models import Device, DeviceReading


@override_settings(ALLOWED_HOSTS=["testserver"])
class ZeroPowerOfflineTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(email="zero@example.com", password="x" * 12)
        self.device = Device.objects.create(user=user, serial_number="GW-ZERO")
        self.client = APIClient()
        self.client.force_authenticate(user=user)
        self.now = timezone.now()

    def add(self, unit, minutes_ago, power):
        DeviceReading.objects.create(device=self.device, inverter_id=unit, power=power,
                                     timestamp=self.now - timedelta(minutes=minutes_ago),
                                     queued_offline=False)

    def online(self):
        units = self.client.get(f"/api/devices/devices/{self.device.id}/units/").json()
        return {u["unit_id"]: u["is_online"] for u in units["units"]}, units["units_online"]

    def test_night_both_offline(self):
        # Fronius stopped sending 40 min ago; SolarEdge still sends empty power.
        self.add(1, 40, 0)
        for m in (35, 20, 5):
            self.add(2, m, None)
        self.add(2, 50, 0)
        by_unit, count = self.online()
        self.assertEqual(by_unit, {1: False, 2: False})
        self.assertEqual(count, 0)
        fleet = self.client.get("/api/devices/devices/fleet-summary/").json()[str(self.device.id)]
        self.assertEqual(fleet["units_online"], 0)
        site = self.client.get(f"/api/devices/devices/{self.device.id}/site-summary/").json()
        self.assertEqual(site["units_online"], 0)

    def test_zero_streak_under_20_min_stays_online(self):
        self.add(1, 18, 1500)
        self.add(1, 3, 0)
        self.assertEqual(self.online()[0], {1: True})

    def test_generating_unit_online_other_zero_offline(self):
        self.add(1, 2, 12000)
        self.add(2, 25, 0)
        self.add(2, 2, 0)
        self.assertEqual(self.online()[0], {1: True, 2: False})
