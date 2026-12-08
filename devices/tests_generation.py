"""Generation series: resolution and cross-unit aggregation.

The bug these guard against was silent — a site producing 1893 kW charted at
236 kW, which is exactly one inverter's worth and entirely plausible on its own.
"""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from devices.models import Device, DeviceReading


@override_settings(ALLOWED_HOSTS=["testserver"])
class GenerationSeriesTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            email="gen@example.com", password="x" * 12
        )
        self.device = Device.objects.create(user=self.user, serial_number="GW-GEN")
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _reading(self, inverter_id, minutes_ago, power):
        return DeviceReading.objects.create(
            device=self.device,
            inverter_id=inverter_id,
            timestamp=timezone.now() - timedelta(minutes=minutes_ago),
            power=power,
            queued_offline=False,
        )

    def _series(self, **params):
        params.setdefault("range", "24h")
        params.setdefault("device", self.device.id)
        return self.client.get("/api/devices/devices/generation/", params).json()

    def test_units_are_summed_not_averaged(self):
        # Eight inverters at 300 kW is a 2400 kW site, not a 300 kW one.
        for unit in range(1, 9):
            self._reading(unit, 5, 300_000)

        body = self._series()
        point = body["points"][-1]

        self.assertEqual(2_400_000, point["power_w"])
        self.assertEqual(8, point["units"])

    def test_samples_of_one_unit_are_averaged_within_the_bucket(self):
        # Two 30s readings inside one minute describe the SAME machine, so they
        # average. Summing them would double that inverter's contribution.
        self._reading(1, 5, 100_000)
        self._reading(1, 5, 200_000)

        point = self._series()["points"][-1]
        self.assertEqual(150_000, point["power_w"])
        self.assertEqual(1, point["units"])

    def test_day_window_keeps_minute_resolution(self):
        # A 24h window on hourly rollups draws a straight line between two dots
        # and hides everything that happened inside the hour.
        self._reading(1, 5, 100_000)
        self._reading(1, 65, 120_000)

        body = self._series(range="24h")
        self.assertEqual("minute", body["bucket"])
        self.assertEqual(2, len(body["points"]))

    def test_inverter_filter_isolates_one_unit(self):
        self._reading(1, 5, 100_000)
        self._reading(2, 5, 900_000)

        point = self._series(inverter_id=1)["points"][-1]
        self.assertEqual(100_000, point["power_w"])
        self.assertEqual(1, point["units"])

    def test_other_users_devices_are_not_summed_in(self):
        other = get_user_model().objects.create_user(
            email="other@example.com", password="x" * 12
        )
        theirs = Device.objects.create(user=other, serial_number="GW-THEIRS")
        DeviceReading.objects.create(
            device=theirs, inverter_id=1, timestamp=timezone.now(), power=500_000,
            queued_offline=False,
        )
        self._reading(1, 5, 100_000)

        # Fleet-wide request: no ?device=, so scoping is the only thing keeping
        # someone else's site out of this total.
        body = self.client.get(
            "/api/devices/devices/generation/", {"range": "24h"}
        ).json()
        self.assertEqual(100_000, sum(p["power_w"] for p in body["points"]))


@override_settings(ALLOWED_HOSTS=["testserver"])
class GenerationWholeDaysTests(TestCase):
    """Day ranges start at local midnight, so the oldest day is never cut."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            email="days@example.com", password="x" * 12
        )
        self.device = Device.objects.create(user=self.user, serial_number="GW-DAYS")
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _at(self, day_offset, hour, minute=0):
        local = timezone.localtime().replace(hour=hour, minute=minute, second=0, microsecond=0)
        return local - timedelta(days=day_offset)

    def test_three_days_include_the_whole_first_morning(self):
        early = self._at(2, 0, 30)     # just after midnight, two days ago
        too_old = self._at(3, 23, 30)  # the evening before the window
        for ts, power in ((early, 1000), (too_old, 2000)):
            DeviceReading.objects.create(
                device=self.device, inverter_id=1, timestamp=ts, power=power,
                queued_offline=False,
            )

        body = self.client.get(
            "/api/devices/devices/generation/",
            {"range": "3d", "device": self.device.id},
        ).json()

        powers = [p["power_w"] for p in body["points"]]
        self.assertIn(1000, powers)
        self.assertNotIn(2000, powers)
