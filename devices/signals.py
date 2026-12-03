"""Hourly aggregate maintenance.

`recompute_aggregate` is shared by two callers: the post_save receiver below
(one reading at a time — API writes, the shell, tests) and the batch queue
worker (once per affected hour, after the whole batch is written). A single
save and a 100-row batch therefore land on identical aggregate logic.

Recomputing the hour from scratch rather than incrementing is deliberate: a
device replaying its offline backlog re-lands old hours, and an incremental
counter would double-count them.
"""

import logging
from datetime import timezone as dt_timezone
from decimal import Decimal

from django.db.models import Avg, Count
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

from .models import DeviceAggregate, DeviceReading

logger = logging.getLogger(__name__)


def hour_bucket(ts):
    """The UTC hour a reading belongs to.

    Timestamps reach the worker in two zones: MNRE/v1 strings are parsed as
    IST (+05:30) and v2 epochs as UTC. `.replace(minute=0)` on an IST datetime
    gives an hour starting at :30 UTC, so the same reading used to land in a
    :00 row via one path and a :30 row via the other, and daily totals counted
    it twice. Converting to UTC first gives every reading exactly one hour.
    """
    if timezone.is_naive(ts):
        # Naive = Django's TIME_ZONE (IST), never the host clock's zone.
        ts = timezone.make_aware(ts)
    return ts.astimezone(dt_timezone.utc).replace(minute=0, second=0, microsecond=0)


def recompute_aggregate(device, hour_start, inverter_id=0):
    """Rebuild one hourly aggregate from its readings.

    Scoped to a single inverter. A gateway carries many slaves on one Device row,
    and averaging them together would report the mean of 32 unrelated machines as
    if it were one — so each slave gets its own hourly row. `inverter_id=0` is the
    device that publishes directly, with no Modbus bus behind it.
    """
    # Normalise whatever the caller passed, so no code path can create a
    # misaligned (:30) hour row again.
    hour_start = hour_bucket(hour_start)
    hour_readings = DeviceReading.objects.filter(
        device=device,
        inverter_id=inverter_id,
        timestamp__gte=hour_start,
        timestamp__lt=hour_start + timezone.timedelta(hours=1),
    )

    aggregated = hour_readings.aggregate(avg_power=Avg("power"), count=Count("id"))
    avg_power = aggregated["avg_power"] or 0
    data_count = aggregated["count"] or 0

    # Energy (kWh) = average power (W) x 1 hour / 1000.
    energy_kwh = Decimal(str(avg_power)) / Decimal("1000.0")

    aggregate, created = DeviceAggregate.objects.update_or_create(
        device=device,
        inverter_id=inverter_id,
        measurement_time=hour_start,
        defaults={
            "energy_generated": energy_kwh,
            "avg_power": Decimal(str(avg_power)),
            "data_points_count": data_count,
        },
    )

    logger.info(
        "%s aggregate | device=%s inverter=%s hour=%s energy=%s kWh points=%s avg_power=%.2fW",
        "Created" if created else "Updated",
        device.serial_number,
        inverter_id or "-",
        hour_start.strftime("%Y-%m-%d %H:%M"),
        energy_kwh,
        data_count,
        float(avg_power),
    )
    return aggregate


@receiver(post_save, sender=DeviceReading)
def update_device_aggregate(sender, instance, created, **kwargs):
    """Keep the hourly rollup in step with single-row writes.

    Batch ingestion deliberately does NOT rely on this — bulk_create does not
    fire post_save — and calls recompute_aggregate once per affected hour
    instead, which is the whole point of batching.
    """
    if not created:
        return

    try:
        hour_start = hour_bucket(instance.timestamp)
        recompute_aggregate(instance.device, hour_start, instance.inverter_id)
    except Exception:
        # An aggregate failure must never roll back the reading itself — the raw
        # data is the source of truth and the hour can always be recomputed.
        logger.exception(
            "Failed to update aggregate | device_id=%s timestamp=%s",
            instance.device_id,
            instance.timestamp,
        )
