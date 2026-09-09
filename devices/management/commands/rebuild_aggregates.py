"""Recompute hourly aggregates from raw readings.

Aggregates are maintained on ingest, so this exists for the cases where that
did not happen: readings loaded by a bulk import, a worker that died mid-batch,
or a change to the aggregation formula.
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db.models import Max, Min
from django.utils import timezone

from devices.models import Device
from devices.signals import recompute_aggregate


class Command(BaseCommand):
    help = "Rebuild DeviceAggregate rows from DeviceReading history."

    def add_arguments(self, parser):
        parser.add_argument("--serial", action="append", help="Limit to these serials. Repeatable.")
        parser.add_argument(
            "--days",
            type=int,
            default=7,
            help="How far back to rebuild. 0 rebuilds a device's entire history.",
        )

    def handle(self, *args, **options):
        devices = Device.objects.all()
        if options["serial"]:
            devices = devices.filter(serial_number__in=options["serial"])

        if not devices.exists():
            self.stderr.write(self.style.ERROR("No matching devices."))
            return

        total_hours = 0
        for device in devices:
            bounds = device.readings.aggregate(first=Min("timestamp"), last=Max("timestamp"))
            if not bounds["first"]:
                continue

            end = bounds["last"]
            if options["days"] > 0:
                start = max(bounds["first"], timezone.now() - timedelta(days=options["days"]))
            else:
                start = bounds["first"]

            hour = start.replace(minute=0, second=0, microsecond=0)
            device_hours = 0
            while hour <= end:
                recompute_aggregate(device, hour)
                hour += timedelta(hours=1)
                device_hours += 1

            total_hours += device_hours
            self.stdout.write(f"{device.serial_number}: rebuilt {device_hours} hour(s)")

        self.stdout.write(self.style.SUCCESS(f"Rebuilt {total_hours} hourly aggregate(s)."))
