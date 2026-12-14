"""Batch worker — the other half of the queue-based ingestion pipeline.

The MQTT worker only enqueues; this command does everything else: validate,
handle unsynced clocks, and issue ONE bulk upsert per pulled batch instead of a
DB round-trip per reading.

Run it as its own process (see docker-compose.yml `queue-worker`), separate
from both the MQTT worker and the API server. This is the piece to scale out if
ingestion throughput ever needs it — the MQTT worker rarely does, since its only
job is the cheap enqueue.
"""

import json
import logging
import os
import socket
import time

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from devices.commands import CMD_RESPONSE_TOPIC, CMD_TOPIC, apply_command_response
from devices.models import Device, DeviceReading, MeterReading
from devices.queue_client import ack, ensure_consumer_group, read_batch
from devices.services import (
    V2_GW_STATUS_TOPIC,
    V2_INV_STATUS_TOPIC,
    apply_gw_status,
    apply_inv_status,
    build_reading_instance,
    extract_device_id,
    get_or_create_device,
    is_mnre_payload,
    is_v2_payload,
    mark_gateway_offline,
    mnre_meter_points,
    mnre_to_internal,
    normalize_reading,
    UnitSlotAmbiguous,
    parse_gw_status,
    resolve_unit_id,
    should_save_message,
    unit_spm,
    v2_to_internal,
    validate_message,
)
from devices.signals import hour_bucket, recompute_aggregate
from devices.yields import fill_today_energy

logger = logging.getLogger(__name__)


def _slot_spm(device, slot):
    """spm of the inverter currently on this logger slot (None if unknown)."""
    try:
        return unit_spm(device, resolve_unit_id(device, int(slot)))
    except (TypeError, ValueError, UnitSlotAmbiguous):
        return None

# Every column build_reading_defaults() sets — the upsert's update_fields.
# Keep in sync with devices.services.build_reading_defaults().
UPSERT_FIELDS = [
    "voltage", "current", "power", "dc_voltage", "dc_current", "temperature",
    "humidity", "grid_connected", "power_factor", "fault_bitmask", "hw_fault",
    "voltage_a", "voltage_b", "voltage_c",
    "current_a", "current_b", "current_c",
    "voltage_ab", "voltage_bc", "voltage_ca",
    "grid_frequency", "reactive_power", "apparent_power",
    "mppt_inputs", "active_faults", "active_alarms", "fault_words",
    "total_dc_power", "pv_strings",
    "today_energy_kwh", "total_energy_kwh",
    "today_runtime_hours", "total_runtime_hours",
    "internal_temperature", "heatsink_temperature",
    "insulation_resistance", "leakage_current", "efficiency", "device_status",
    "inverter_id",
    "metrics", "queued_offline", "timestamp_is_estimated",
]

# Every MeterReading column except the (device, meter_id, timestamp) key.
METER_UPSERT_FIELDS = [
    f.name for f in MeterReading._meta.concrete_fields
    if f.name not in ("id", "device", "meter_id", "timestamp", "created_at")
]

BATCH_COUNT = 100
BLOCK_MS = 2000


class Command(BaseCommand):
    help = "Consume the Redis-buffered MQTT queue and bulk-write readings."

    def handle(self, *args, **options):
        ensure_consumer_group()
        consumer_name = f"{socket.gethostname()}-{os.getpid()}"
        self.channel_layer = get_channel_layer()
        self.stdout.write(
            self.style.SUCCESS(f"Starting device queue consumer ({consumer_name})...")
        )

        while True:
            try:
                entries = read_batch(consumer_name, count=BATCH_COUNT, block_ms=BLOCK_MS)
                if not entries:
                    continue
                self._process_batch(entries)
            except Exception:
                logger.exception("Queue consumer loop error — retrying in 3s")
                time.sleep(3)

    def _process_batch(self, entries):
        objs = []
        meter_objs = []
        # One status update per device per batch, not per reading.
        # Last-write-wins within the batch, matching arrival order.
        device_touch = {}
        hour_touches = set()
        saw_data = False
        msg_ids = []

        for msg_id, fields in entries:
            msg_ids.append(msg_id)
            topic = fields.get("topic", "")
            payload = fields.get("payload", "")

            # The GSM Last Will is the ONE non-JSON body in schema v2: it is
            # embedded in an AT command string literal, which cannot contain a
            # double quote, so it arrives flat as
            # "v=2;state=offline;gw=<serial>". Handle it before json.loads, or
            # a dead gateway is silently discarded as "unparseable".
            if V2_GW_STATUS_TOPIC.match(topic) and not payload.lstrip().startswith("{"):
                flat = parse_gw_status(payload) or {}
                gw_serial = V2_GW_STATUS_TOPIC.match(topic).group(2)
                # An EMPTY body on a retained topic is MQTT's "forget the
                # retained value", not a death notice. Only act on a body that
                # actually declares the gateway offline — otherwise clearing a
                # retained status would mark a healthy site down.
                if flat.get("state") != "offline":
                    logger.warning(
                        "Ignoring non-will body on gateway status topic | gw=%s raw=%r",
                        gw_serial, payload[:80],
                    )
                    continue
                try:
                    mark_gateway_offline(get_or_create_device(gw_serial))
                except Exception:
                    logger.exception("Failed to mark gateway offline | topic=%s", topic)
                logger.warning(
                    "Gateway last will raw=%r (gw=%s)", payload[:80], flat.get("gw", "?")
                )
                continue

            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                logger.warning("Dropping unparseable payload from queue | topic=%s", topic)
                continue

            if not should_save_message(data):
                continue

            # ── Remote-command traffic ───────────────────────────────────
            # Our own published commands come back in through the ornate/#
            # bridge — they are not telemetry, so skip them. The logger's
            # reply is matched to its audit row by msgid.
            if CMD_TOPIC.match(topic):
                continue
            m = CMD_RESPONSE_TOPIC.match(topic)
            if m:
                try:
                    apply_command_response(
                        m.group(2), int(m.group(3)), data if isinstance(data, dict) else {}
                    )
                except Exception:
                    logger.exception("Failed to apply command response | topic=%s", topic)
                continue

            # ── Schema v2 status topics ──────────────────────────────────
            # Routed on the TOPIC, never on payload shape. These carry no
            # telemetry: the inverter one holds spm/tz_off (without which
            # string voltages cannot be resolved at all), the gateway one is
            # also the Last Will.
            m = V2_INV_STATUS_TOPIC.match(topic)
            if m:
                site_id, gw_serial, unit_id = m.group(1), m.group(2), int(m.group(3))
                try:
                    apply_inv_status(get_or_create_device(gw_serial), site_id,
                                     unit_id, data if isinstance(data, dict) else {})
                except Exception:
                    logger.exception("Failed to apply inverter status | topic=%s", topic)
                continue

            m = V2_GW_STATUS_TOPIC.match(topic)
            if m:
                site_id, gw_serial = m.group(1), m.group(2)
                doc = data if isinstance(data, dict) else {}
                state = doc.get("state")
                logger.info(
                    "Gateway status | site=%s gw=%s state=%s units=%s online=%s path=%s",
                    site_id, gw_serial, state,
                    doc.get("units"), doc.get("online"), doc.get("path"),
                )
                try:
                    device = get_or_create_device(gw_serial)
                    if state == "offline":
                        # One connection means one will — the broker cannot fan
                        # this out, so every unit behind this gateway goes stale
                        # at once.
                        mark_gateway_offline(device)
                    # Persist intv_s/units/online/path/fw_ver regardless of
                    # state: this is what makes a connected-but-quiet logger
                    # read Online instead of being judged on reading age alone.
                    apply_gw_status(device, doc)
                except Exception:
                    logger.exception("Failed to apply gateway status | topic=%s", topic)
                continue

            # A device may batch several readings into one message. An MNRE
            # annexure-2 message is the other way round: ONE object carrying
            # every inverter behind the gateway, split here into one point each.
            # It may also carry MS- energy-meter blocks (RS485), alone or next to
            # the IG- inverter blocks (Modbus TCP) — the two run in parallel and
            # are stored apart: meters in MeterReading, inverters here.
            meter_points = []
            if is_mnre_payload(topic, data) and isinstance(data, dict):
                points = mnre_to_internal(data)
                meter_points = mnre_meter_points(data)
                if not points and not meter_points:
                    logger.warning("MNRE message with no IG-/IS-/MS- blocks | topic=%s", topic)
                    continue
            else:
                points = data if isinstance(data, list) else [data]
            first_point = points[0] if points and isinstance(points[0], dict) else (
                data if isinstance(data, dict) else {}
            )
            device_id = extract_device_id(topic, first_point)
            if not device_id:
                logger.warning("Could not extract device_id | topic=%s", topic)
                continue

            try:
                device = get_or_create_device(device_id)
            except Exception:
                logger.exception("Failed to resolve device | device_id=%s", device_id)
                continue

            for mp in meter_points:
                try:
                    is_estimated = mp["timestamp"] is None
                    fields = {k: v for k, v in mp.items() if k not in ("timestamp",)}
                    meter_objs.append(MeterReading(
                        device=device,
                        timestamp=timezone.now() if is_estimated else mp["timestamp"],
                        timestamp_is_estimated=is_estimated,
                        **fields,
                    ))
                    device_touch[device.pk] = {
                        "last_ingest_at": timezone.now(),
                        "last_ingest_was_backlog": bool(mp.get("queued_offline")),
                        "last_ingest_was_quarantined": is_estimated,
                    }
                    saw_data = True
                except Exception:
                    logger.exception("Failed to process meter point | device_id=%s", device_id)

            for point in points:
                if not isinstance(point, dict):
                    logger.warning("Skipping non-object entry | device_id=%s", device_id)
                    continue
                try:
                    # Schema v2 speaks a different vocabulary (p/ti/gc/ed vs
                    # power/temp/grid_connected/E_today) and carries positional
                    # string arrays. Translate first; v1 payloads pass straight
                    # through untouched.
                    if is_v2_payload(point):
                        point = v2_to_internal(point, spm=_slot_spm(device, point.get("id")))
                    cleaned = validate_message(point)
                    normalized = normalize_reading(device_id, cleaned)
                    obj, is_estimated = build_reading_instance(device, normalized)
                    # The number in the message is the logger's scan slot; the
                    # reading is stored under the inverter (by serial) that the
                    # latest inv/<slot>/status put there.
                    slot = obj.inverter_id
                    try:
                        obj.inverter_id = resolve_unit_id(device, slot) or 0
                    except UnitSlotAmbiguous as exc:
                        logger.error("Reading NOT stored, slot unmapped | %s", exc)
                        continue
                    if obj.inverter_id != slot:
                        logger.debug("Slot %s -> inverter %s | gw=%s",
                                     slot, obj.inverter_id, device.serial_number)
                    objs.append(obj)
                    # Keyed by inverter as well as hour: one gateway's slaves
                    # each own a separate hourly row, so recomputing only
                    # (device, hour) would rebuild one slave and leave the
                    # other 31 stale.
                    hour_touches.add(
                        (
                            device.pk,
                            obj.inverter_id,
                            hour_bucket(obj.timestamp),
                        )
                    )
                    device_touch[device.pk] = {
                        "last_ingest_at": timezone.now(),
                        "last_ingest_was_backlog": bool(normalized.queued_offline),
                        "last_ingest_was_quarantined": is_estimated,
                    }
                    saw_data = True
                except Exception:
                    # One bad reading must never abort the rest of the batch.
                    logger.exception("Failed to process queued point | device_id=%s", device_id)

        if meter_objs:
            # Same in-batch de-dup + upsert rule as inverter readings, on the
            # meter's own (device, meter_id, timestamp) key.
            deduped_m = {}
            for o in meter_objs:
                deduped_m[(o.device_id, o.meter_id, o.timestamp)] = o
            meter_objs = list(deduped_m.values())
            with transaction.atomic():
                MeterReading.objects.bulk_create(
                    meter_objs,
                    update_conflicts=True,
                    unique_fields=["device", "meter_id", "timestamp"],
                    update_fields=METER_UPSERT_FIELDS,
                )
                if not objs:
                    for device_pk, touch in device_touch.items():
                        Device.objects.filter(pk=device_pk).update(**touch)
            self.stdout.write(
                f"{timezone.now().isoformat()} meter batch processed | "
                f"meter_readings={len(meter_objs)}"
            )

        if objs:
            # Collapse duplicates WITHIN the batch before upserting. Postgres
            # refuses an ON CONFLICT insert that proposes the same key twice in
            # one statement ("cannot affect row a second time"), and that kills
            # the whole batch — not just the duplicate. A QoS-1 redelivery or a
            # device resending its buffer makes this routine, so the last value
            # for each key wins, matching the update_conflicts behaviour that
            # would have applied had they arrived in separate batches.
            deduped = {}
            for o in objs:
                deduped[(o.device_id, o.inverter_id, o.timestamp)] = o
            if len(deduped) != len(objs):
                logger.info(
                    "Collapsed %s duplicate reading(s) within batch",
                    len(objs) - len(deduped),
                )
            objs = list(deduped.values())

            # Loggers that send TKWH as null get today's yield from their own
            # lifetime counter (LKWH). Never fatal: a failure leaves it empty.
            try:
                fill_today_energy(objs)
            except Exception:
                logger.exception("Could not derive today's yield for this batch")

            with transaction.atomic():
                # update_conflicts makes a backlog replay or a QoS-1 redelivery
                # overwrite the existing row rather than raising on the
                # (device, inverter_id, timestamp) unique key.
                #
                # unique_fields MUST match that constraint exactly — Postgres
                # resolves ON CONFLICT against a real unique index, so omitting
                # inverter_id here fails the whole batch with "no unique or
                # exclusion constraint matching the ON CONFLICT specification".
                DeviceReading.objects.bulk_create(
                    objs,
                    update_conflicts=True,
                    unique_fields=["device", "inverter_id", "timestamp"],
                    update_fields=UPSERT_FIELDS,
                )
                for device_pk, touch in device_touch.items():
                    Device.objects.filter(pk=device_pk).update(**touch)

            # bulk_create does not fire post_save, so aggregates are recomputed
            # here — once per affected hour instead of once per reading.
            for device_pk, inverter_id, hour_start in hour_touches:
                try:
                    recompute_aggregate(
                        Device.objects.get(pk=device_pk), hour_start, inverter_id
                    )
                except Exception:
                    logger.exception(
                        "Failed to recompute aggregate | device_pk=%s inverter=%s hour=%s",
                        device_pk,
                        inverter_id,
                        hour_start,
                    )

            self.stdout.write(
                f"{timezone.now().isoformat()} batch processed | "
                f"messages={len(entries)} readings={len(objs)} devices={len(device_touch)}"
            )

        if self.channel_layer and saw_data:
            # A nudge only — each socket re-reads its own owner's devices.
            async_to_sync(self.channel_layer.group_send)(
                "device_updates",
                {"type": "device_message", "timestamp": timezone.now().isoformat()},
            )

        # ACK only after a successful write: an unacked message is re-claimable
        # by a restarted worker instead of silently lost.
        ack(msg_ids)
