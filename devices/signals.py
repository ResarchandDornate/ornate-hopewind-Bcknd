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
from decimal import Decimal

from django.db.models import Avg, Count
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

from .models import DeviceAggregate, DeviceReading

logger = logging.getLogger(__name__)


def recompute_aggregate(device, hour_start):
    """Rebuild one device's hourly aggregate from its readings."""
    hour_readings = DeviceReading.objects.filter(
        device=device,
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
        measurement_time=hour_start,
        defaults={
            "energy_generated": energy_kwh,
            "avg_power": Decimal(str(avg_power)),
            "data_points_count": data_count,
        },
    )

    logger.info(
        "%s aggregate | device=%s hour=%s energy=%s kWh points=%s avg_power=%.2fW",
        "Created" if created else "Updated",
        device.serial_number,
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
        hour_start = instance.timestamp.replace(minute=0, second=0, microsecond=0)
        recompute_aggregate(instance.device, hour_start)
    except Exception:
        # An aggregate failure must never roll back the reading itself — the raw
        # data is the source of truth and the hour can always be recomputed.
        logger.exception(
            "Failed to update aggregate | device_id=%s timestamp=%s",
            instance.device_id,
            instance.timestamp,
        )
