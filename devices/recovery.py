"""Startup gap report: what the server missed while it was off, and whether
the broker's replay filled it.

MQTT has no "send me everything since 10:15" request. Recovery works by
persistent sessions instead: HiveMQ holds messages for the bridge, the local
broker holds them for the ingestion worker, and both are delivered on
reconnect. This module does not fetch anything; it makes that recovery
visible in the hopewind-mqtt log:

    Startup: KB-FRON-OR-2026-12 last data 2026-12-08 16:16 IST (2h 05m ago) - waiting for replay
    Recovery: KB-FRON-OR-2026-12 received 9 readings for the gap since 16:16 IST

Runs in a background thread so it can never delay the MQTT connection.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import timedelta

from django.db import close_old_connections
from django.utils import timezone

logger = logging.getLogger(__name__)

# A logger sends every 15 min; anything shorter is not an outage.
GAP_THRESHOLD = timedelta(minutes=20)
# Long enough for HiveMQ's replay and the queue worker to write it.
RECHECK_AFTER_SECONDS = 10 * 60


def _ist(dt):
    return timezone.localtime(dt).strftime("%Y-%m-%d %H:%M %Z")


def _age(delta):
    minutes = int(delta.total_seconds() // 60)
    return f"{minutes // 60}h {minutes % 60:02d}m"


def snapshot_gaps(now=None):
    """Devices whose last received data is older than GAP_THRESHOLD."""
    from devices.models import Device

    now = now or timezone.now()
    gaps = []
    for device in Device.objects.filter(is_hidden=False, last_ingest_at__isnull=False):
        delta = now - device.last_ingest_at
        if delta > GAP_THRESHOLD:
            gaps.append((device.id, device.serial_number, device.last_ingest_at))
            logger.warning(
                "Startup: %s last data %s (%s ago) - waiting for replay",
                device.serial_number, _ist(device.last_ingest_at), _age(delta),
            )
    if not gaps:
        logger.info("Startup: no device has a data gap over %s", _age(GAP_THRESHOLD))
    return gaps


def report_recovery(gaps, started_at):
    """Count readings that arrived since startup for each gap."""
    from devices.models import DeviceReading, MeterReading

    for device_id, serial, last_ingest in gaps:
        inverter = DeviceReading.objects.filter(
            device_id=device_id, created_at__gte=started_at, timestamp__lt=started_at
        ).count()
        meter = MeterReading.objects.filter(
            device_id=device_id, created_at__gte=started_at, timestamp__lt=started_at
        ).count()
        if inverter or meter:
            logger.info(
                "Recovery: %s received %s inverter / %s meter readings for the gap since %s",
                serial, inverter, meter, _ist(last_ingest),
            )
        else:
            logger.warning(
                "Recovery: %s - nothing replayed for the gap since %s. The broker "
                "did not hold it (expired or over its queue limit) or the logger "
                "itself was off.",
                serial, _ist(last_ingest),
            )


def _run():
    try:
        started_at = timezone.now()
        close_old_connections()
        gaps = snapshot_gaps(started_at)
        if not gaps:
            return
        time.sleep(RECHECK_AFTER_SECONDS)
        close_old_connections()
        report_recovery(gaps, started_at)
    except Exception:
        logger.exception("Startup gap report failed (ingestion is unaffected)")
    finally:
        close_old_connections()


def start_gap_report():
    threading.Thread(target=_run, name="startup-gap-report", daemon=True).start()
