"""Today's yield derived from the inverter's own lifetime counter.

The KB-FRON logger sends TKWH (today's energy) as null but LKWH (lifetime
energy) reliably. Today's yield is then

    LKWH now  -  last LKWH before local midnight

which is the inverter's own metering, not the portal's estimate from power
samples - so it stays right across message gaps (6 Dec: counter 33.4 kWh,
power-based estimate 40.8 kWh because of a 4-hour gap).

Only fills a reading whose today_energy_kwh is empty; a device that reports
TKWH itself is never overridden. Derived values are marked in
metrics["today_energy_source"] so they can be told apart (or reverted).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

from django.utils import timezone

SOURCE_KEY = "today_energy_source"
SOURCE_VALUE = "LKWH delta"


def _midnight(day):
    return timezone.make_aware(datetime.combine(day, datetime.min.time()))


def day_baseline(device_id, inverter_id, day, before=None):
    """Lifetime counter at the start of `day` for one inverter.

    The last LKWH before local midnight; for a unit's very first day, the
    earliest LKWH that day (before `before`). None when nothing is stored yet.
    """
    from devices.models import DeviceReading

    rows = DeviceReading.objects.filter(
        device_id=device_id, inverter_id=inverter_id, total_energy_kwh__isnull=False
    )
    start = _midnight(day)
    prev = rows.filter(timestamp__lt=start).order_by("-timestamp").values_list(
        "total_energy_kwh", flat=True
    ).first()
    if prev is not None:
        return Decimal(prev)
    same_day = rows.filter(timestamp__gte=start, timestamp__lt=start + timedelta(days=1))
    if before is not None:
        same_day = same_day.filter(timestamp__lt=before)
    first = same_day.order_by("timestamp").values_list("total_energy_kwh", flat=True).first()
    return Decimal(first) if first is not None else None


def fill_today_energy(readings):
    """Set today_energy_kwh from LKWH on readings that lack it. In place.

    Returns how many readings were filled.
    """
    cache = {}
    filled = 0
    for reading in sorted(readings, key=lambda r: r.timestamp):
        if reading.today_energy_kwh is not None or reading.total_energy_kwh is None:
            continue
        total = Decimal(str(reading.total_energy_kwh))
        day = timezone.localtime(reading.timestamp).date()
        key = (reading.device_id, reading.inverter_id, day)
        if key not in cache:
            base = day_baseline(reading.device_id, reading.inverter_id, day, before=reading.timestamp)
            # Nothing earlier anywhere: this reading opens the unit's history.
            cache[key] = base if base is not None else total
        delta = total - cache[key]
        if delta < 0:
            # Counter went backwards (inverter replaced or reset): no honest value.
            continue
        reading.today_energy_kwh = delta.quantize(Decimal("0.001"))
        reading.metrics = {**(reading.metrics or {}), SOURCE_KEY: SOURCE_VALUE}
        filled += 1
    return filled
