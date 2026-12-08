"""?interval=15 thins 1-minute history for charts without touching the rows."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from devices.models import Device, DeviceReading, MeterReading

IST = ZoneInfo("Asia/Kolkata")


@override_settings(ALLOWED_HOSTS=["testserver"])
class IntervalThinningTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(email="int@example.com", password="x" * 12)
        self.device = Device.objects.create(user=user, serial_number="GW-INT")
        self.client = APIClient()
        self.client.force_authenticate(user=user)
        # Today 10:00-10:44 IST every minute (old cadence), then 11:01 and 11:16 (new).
        today = datetime.now(IST).date()
        base = datetime(today.year, today.month, today.day, 10, 0, tzinfo=IST)
        self.old = [base + timedelta(minutes=m) for m in range(45)]
        self.new = [base + timedelta(minutes=61), base + timedelta(minutes=76)]
        for unit in (1, 2):
            for ts in self.old + self.new:
                DeviceReading.objects.create(
                    device=self.device, inverter_id=unit, timestamp=ts,
                    power=ts.minute * 100, queued_offline=False,
                )

    def _readings(self, **extra):
        params = {"device": self.device.id, "date": self.old[0].date().isoformat(),
                  "page_size": 5000, "inverter_id": 1, **extra}
        return self.client.get("/api/devices/readings/", params).json()["results"]

    def test_without_interval_every_row_is_returned(self):
        self.assertEqual(47, len(self._readings()))

    def test_interval_keeps_first_reading_of_each_slot(self):
        times = sorted(
            datetime.fromisoformat(r["timestamp"]).astimezone(IST).strftime("%H:%M")
            for r in self._readings(interval=15)
        )
        # 10:00, 10:15, 10:30 from the 1-minute stretch; 15-minute rows untouched.
        self.assertEqual(["10:00", "10:15", "10:30", "11:01", "11:16"], times)

    def test_nothing_is_deleted(self):
        self._readings(interval=15)
        self.assertEqual(94, DeviceReading.objects.count())

    def test_each_inverter_is_thinned_separately(self):
        body = self.client.get("/api/devices/devices/generation/", {
            "range": "1d", "device": self.device.id, "interval": 15,
        }).json()
        self.assertEqual(5, len(body["points"]))
        self.assertTrue(all(p["units"] == 2 for p in body["points"]))

    def test_meter_series_is_thinned_per_meter(self):
        for ts in self.old:
            MeterReading.objects.create(device=self.device, meter_id=1, timestamp=ts,
                                        queued_offline=False)
        url = f"/api/devices/devices/{self.device.id}/meter/"
        params = {"date": self.old[0].date().isoformat()}
        self.assertEqual(45, self.client.get(url, params).json()["count"])
        self.assertEqual(3, self.client.get(url, {**params, "interval": 15}).json()["count"])

    def test_invalid_interval_is_ignored(self):
        self.assertEqual(47, len(self._readings(interval="abc")))
