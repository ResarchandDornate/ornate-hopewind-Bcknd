"""Today's yield from the lifetime counter when the logger sends TKWH null."""

from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from devices.models import Device, DeviceReading
from devices.yields import fill_today_energy

IST = ZoneInfo("Asia/Kolkata")


class TodayYieldTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(email="y@example.com", password="x" * 12)
        self.device = Device.objects.create(user=user, serial_number="GW-Y")
        self.day = datetime(2026, 12, 8, tzinfo=IST)

    def _row(self, hour, total, today=None, save=True):
        r = DeviceReading(device=self.device, inverter_id=1, queued_offline=False,
                          timestamp=self.day.replace(hour=hour), total_energy_kwh=total,
                          today_energy_kwh=today, metrics={})
        if save:
            r.save()
        return r

    def test_yield_is_counter_minus_last_value_before_midnight(self):
        DeviceReading.objects.create(  # yesterday 18:00, the day's last value
            device=self.device, inverter_id=1, queued_offline=False, metrics={},
            timestamp=self.day - timedelta(hours=6), total_energy_kwh=Decimal("100.000"),
        )
        r = self._row(14, Decimal("164.900"), save=False)
        fill_today_energy([r])
        self.assertEqual(Decimal("64.900"), r.today_energy_kwh)
        self.assertEqual("LKWH delta", r.metrics["today_energy_source"])

    def test_first_day_uses_the_days_first_counter(self):
        self._row(7, Decimal("50.000"))
        r = self._row(12, Decimal("58.500"), save=False)
        fill_today_energy([r])
        self.assertEqual(Decimal("8.500"), r.today_energy_kwh)

    def test_device_reported_value_is_never_overridden(self):
        r = self._row(12, Decimal("58.500"), today=Decimal("7.000"), save=False)
        self.assertEqual(0, fill_today_energy([r]))
        self.assertEqual(Decimal("7.000"), r.today_energy_kwh)

    def test_counter_reset_leaves_it_empty(self):
        self._row(7, Decimal("500.000"))
        r = self._row(12, Decimal("3.000"), save=False)
        fill_today_energy([r])
        self.assertIsNone(r.today_energy_kwh)

    def test_backfill_dry_run_writes_nothing_and_apply_writes(self):
        self._row(7, Decimal("50.000"))
        self._row(12, Decimal("58.500"))
        call_command("backfill_today_yield")
        self.assertEqual(0, DeviceReading.objects.filter(today_energy_kwh__isnull=False).count())
        call_command("backfill_today_yield", "--apply")
        self.assertEqual(
            [Decimal("0.000"), Decimal("8.500")],
            list(DeviceReading.objects.order_by("timestamp").values_list("today_energy_kwh", flat=True)),
        )
        self.assertEqual(2, DeviceReading.objects.count())
