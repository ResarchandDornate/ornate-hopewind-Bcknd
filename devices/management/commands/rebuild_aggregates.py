"""Recompute hourly aggregates from raw readings.

Aggregates are maintained on ingest, so this exists for the cases where that
did not happen: readings loaded by a bulk import, a worker that died mid-batch,
or a change to the aggregation formula.

Rebuilds exactly the (inverter, UTC hour) pairs that have readings. It used to
walk every hour for inverter 0 only, which on a gateway wrote empty rows for a
unit that does not exist and never touched the real units 1..n. Nothing is
deleted: each pair is recomputed in place from DeviceReading.
"""

from datetime import timedelta
from datetime import timezone as dt_timezone

from django.core.management.base import BaseCommand
from django.db.models.functions import TruncHour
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
            readings = device.readings.all()
            if options["days"] > 0:
                readings = readings.filter(
                    timestamp__gte=timezone.now() - timedelta(days=options["days"])
                )
            pairs = (
                readings.annotate(hour=TruncHour("timestamp", tzinfo=dt_timezone.utc))
                .values_list("inverter_id", "hour")
                .distinct()
                .order_by("hour", "inverter_id")
            )
            device_hours = 0
            for inverter_id, hour in pairs:
                recompute_aggregate(device, hour, inverter_id)
                device_hours += 1
            total_hours += device_hours
            if device_hours:
                self.stdout.write(f"{device.serial_number}: rebuilt {device_hours} hour(s)")

        self.stdout.write(self.style.SUCCESS(f"Rebuilt {total_hours} hourly aggregate(s)."))
