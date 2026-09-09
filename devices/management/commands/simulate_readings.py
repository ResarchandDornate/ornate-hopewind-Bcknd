"""Generate plausible telemetry without any hardware.

Two modes:
  --publish   publish to the MQTT broker, exercising the whole pipeline
              (broker -> MQTT worker -> Redis -> queue worker -> DB)
  default     write straight to the database, for when no broker is running

Useful for developing the dashboard and for smoke-testing a fresh deployment.
"""

import json
import math
import random
import time
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from devices.models import Device, DeviceReading
from devices.services import device_timezone


class Command(BaseCommand):
    help = "Generate mock device readings (DB-direct, or published over MQTT)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--serial",
            action="append",
            help="Device serial to simulate. Repeatable. Defaults to every device in the DB.",
        )
        parser.add_argument("--count", type=int, default=24, help="Readings per device.")
        parser.add_argument(
            "--interval-minutes",
            type=int,
            default=15,
            help="Spacing between generated readings.",
        )
        parser.add_argument(
            "--publish",
            action="store_true",
            help="Publish over MQTT instead of writing to the database.",
        )
        parser.add_argument(
            "--live",
            action="store_true",
            help="With --publish, keep publishing one reading per device every --delay seconds.",
        )
        parser.add_argument("--delay", type=float, default=5.0, help="Seconds between live sends.")

    def handle(self, *args, **options):
        serials = options["serial"] or list(
            Device.objects.values_list("serial_number", flat=True)
        )
        if not serials:
            self.stderr.write(
                self.style.ERROR(
                    "No devices found. Create one in the admin, or pass --serial SN123 "
                    "(with --publish, an unknown serial is auto-provisioned on ingest)."
                )
            )
            return

        if options["publish"]:
            self._publish(serials, options)
        else:
            self._write_direct(serials, options)

    # ---------------- payload ----------------
    def _payload(self, when, index):
        """A daylight-shaped power curve, so charts look like real days."""
        local = when.astimezone(device_timezone())
        hour = local.hour + local.minute / 60.0
        # Zero before 06:00 and after 18:00; a sine hump in between.
        daylight = max(0.0, math.sin((hour - 6) / 12 * math.pi)) if 6 <= hour <= 18 else 0.0

        # Three-phase AC, each phase jittered independently so the UI shows a
        # realistic small imbalance rather than three identical numbers.
        ua = round(random.uniform(228, 242), 2)
        ub = round(ua + random.uniform(-3.5, 3.5), 2)
        uc = round(ua + random.uniform(-3.5, 3.5), 2)

        active_power = round(2500 * daylight * random.uniform(0.9, 1.05), 2)
        pf = round(random.uniform(0.94, 0.99), 4)
        apparent = round(active_power / pf, 2) if pf and active_power else 0.0
        # Q = sqrt(S^2 - P^2), the reactive leg of the power triangle.
        reactive = round(math.sqrt(max(apparent**2 - active_power**2, 0.0)), 2)

        ia = round(active_power / 3 / ua, 2) if ua and active_power else 0.0
        ib = round(active_power / 3 / ub, 2) if ub and active_power else 0.0
        ic = round(active_power / 3 / uc, 2) if uc and active_power else 0.0

        # Two MPPT strings; the second deliberately runs a little weaker, which
        # is what string-level monitoring exists to reveal.
        #
        # DC is derived from AC via the conversion efficiency, not the reverse:
        # an inverter always loses energy, so DC input must exceed AC output.
        # Deriving AC from DC the other way round produced efficiency > 100%.
        conversion_efficiency = random.uniform(0.965, 0.985)
        dc_total = active_power / conversion_efficiency if active_power else 0.0

        strings = []
        weights = (1.0, 0.93)
        weight_sum = sum(weights)
        for string_index, weight in enumerate(weights, start=1):
            v = round(620 * (0.75 + 0.25 * daylight) * random.uniform(0.98, 1.02), 2)
            p = round(dc_total * weight / weight_sum, 2) if dc_total else 0.0
            i = round(p / v, 2) if v else 0.0
            strings.append({"index": string_index, "voltage": v, "current": i, "power": p})
        # Sum the rounded parts so the reported total matches the strings exactly.
        dc_total = round(sum(s["power"] for s in strings), 2)

        ambient = round(24 + 12 * daylight + random.uniform(-1.5, 1.5), 2)

        return {
            # AC summary (kept for the aggregate/dashboard path)
            "VG": ua,
            "IG": round(ia + ib + ic, 2),
            "power": active_power,
            "PF": pf,
            # AC per phase
            "Ua": ua, "Ub": ub, "Uc": uc,
            "Ia": ia, "Ib": ib, "Ic": ic,
            "F": round(random.uniform(49.92, 50.08), 2),
            "Q": reactive,
            "S": apparent,
            # DC / strings
            "strings": strings,
            "Pdc": round(dc_total, 2),
            # Counters. Today's figure tracks the daylight curve; the lifetime
            # counter is seeded per device so it does not read identically
            # across the fleet.
            "E_today": round(18 * daylight * random.uniform(0.9, 1.1), 3),
            "E_total": round(14200 + index * 137 + daylight * 5, 3),
            "h_today": round(12 * daylight, 2),
            "h_total": round(9800 + index * 13, 2),
            # Health
            "temp": ambient,
            "hum": round(random.uniform(35, 65), 2),
            "T_inv": round(ambient + 8 * daylight, 2),
            "T_heatsink": round(ambient + 18 * daylight, 2),
            "Riso": round(random.uniform(1800, 9000), 2),
            "I_leak": round(random.uniform(1.0, 22.0), 3),
            "eff": round(active_power / dc_total * 100, 2) if dc_total else None,
            "status": "Grid Connected" if daylight > 0 else "Standby",
            "grid_connected": 1 if daylight > 0 else 0,
            "fault_bitmask": "0x00000000",
            "hw_fault": 0,
            "timestamp": local.strftime("%Y-%m-%d %H:%M:%S"),
            "rssi": random.randint(-85, -45),  # lands in DeviceReading.metrics
        }

    # ---------------- MQTT mode ----------------
    def _publish(self, serials, options):
        from django.conf import settings

        from devices.mqtt_client import new_client

        client = new_client(f"{settings.MQTT_CLIENT_ID}_simulator")
        if settings.MQTT_USERNAME:
            client.username_pw_set(settings.MQTT_USERNAME, settings.MQTT_PASSWORD)
        client.connect(settings.MQTT_BROKER_HOST, int(settings.MQTT_BROKER_PORT), keepalive=60)
        client.loop_start()

        try:
            if options["live"]:
                self.stdout.write(
                    self.style.SUCCESS("Publishing live readings — Ctrl+C to stop...")
                )
                index = 0
                while True:
                    for serial in serials:
                        payload = self._payload(timezone.now(), index)
                        client.publish(f"device/{serial}/data", json.dumps(payload), qos=1)
                    self.stdout.write(f"published tick {index} for {len(serials)} device(s)")
                    index += 1
                    time.sleep(options["delay"])
            else:
                now = timezone.now()
                sent = 0
                for serial in serials:
                    for i in range(options["count"]):
                        when = now - timedelta(minutes=options["interval_minutes"] * i)
                        payload = self._payload(when, i)
                        client.publish(f"device/{serial}/data", json.dumps(payload), qos=1)
                        sent += 1
                self.stdout.write(self.style.SUCCESS(f"Published {sent} reading(s)."))
        except KeyboardInterrupt:
            self.stdout.write(self.style.WARNING("Stopped."))
        finally:
            client.loop_stop()
            client.disconnect()

    # ---------------- DB-direct mode ----------------
    def _write_direct(self, serials, options):
        from devices.services import (
            build_reading_defaults,
            normalize_reading,
            validate_message,
        )

        now = timezone.now()
        written = 0

        for serial in serials:
            try:
                device = Device.objects.get(serial_number=serial)
            except Device.DoesNotExist:
                self.stderr.write(self.style.WARNING(f"Unknown serial {serial} — skipped."))
                continue

            for i in range(options["count"]):
                when = now - timedelta(minutes=options["interval_minutes"] * i)
                normalized = normalize_reading(serial, validate_message(self._payload(when, i)))
                # Saved one at a time on purpose: post_save keeps the hourly
                # aggregates current, which is what the dashboard reads.
                DeviceReading.objects.update_or_create(
                    device=device,
                    timestamp=when.replace(second=0, microsecond=0),
                    # Reuse the same field mapping the queue worker writes, so
                    # this path can never drift from real ingestion.
                    defaults=build_reading_defaults(normalized),
                )
                written += 1

            device.last_ingest_at = timezone.now()
            device.last_ingest_was_backlog = False
            device.last_ingest_was_quarantined = False
            device.save(
                update_fields=[
                    "last_ingest_at",
                    "last_ingest_was_backlog",
                    "last_ingest_was_quarantined",
                    "updated_at",
                ]
            )

        self.stdout.write(self.style.SUCCESS(f"Wrote {written} reading(s) to the database."))
