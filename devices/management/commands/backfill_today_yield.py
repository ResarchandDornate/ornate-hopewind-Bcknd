"""Fill today's yield on stored readings whose logger sent TKWH as null.

Only writes rows where today_energy_kwh is empty and LKWH is present; never
deletes and never overwrites a device-reported value. Every filled row is
marked metrics["today_energy_source"] = "LKWH delta", so it can be reverted:

    UPDATE devices_devicereading SET today_energy_kwh = NULL,
           metrics = metrics - 'today_energy_source'
     WHERE metrics->>'today_energy_source' = 'LKWH delta';

Dry run by default; pass --apply to write.
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from devices.models import DeviceReading
from devices.yields import fill_today_energy


class Command(BaseCommand):
    help = "Derive missing today's yield from the lifetime counter (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--device", type=int, help="Only this device id.")
        parser.add_argument("--apply", action="store_true", help="Write the values.")

    def handle(self, *args, **options):
        qs = DeviceReading.objects.filter(
            today_energy_kwh__isnull=True, total_energy_kwh__isnull=False
        )
        if options["device"]:
            qs = qs.filter(device_id=options["device"])
        readings = list(qs.order_by("timestamp"))
        filled = fill_today_energy(readings)
        changed = [r for r in readings if r.today_energy_kwh is not None]
        self.stdout.write(f"{len(readings)} readings without today's yield; {filled} derivable.")
        for r in changed[-5:]:
            self.stdout.write(f"  {r.device_id}/{r.inverter_id} {r.timestamp:%Y-%m-%d %H:%M} -> {r.today_energy_kwh} kWh")
        if not options["apply"]:
            self.stdout.write("Dry run - nothing written. Re-run with --apply.")
            return
        with transaction.atomic():
            DeviceReading.objects.bulk_update(changed, ["today_energy_kwh", "metrics"], batch_size=500)
        self.stdout.write(self.style.SUCCESS(f"Wrote today's yield on {len(changed)} readings."))
