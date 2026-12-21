"""Firmware OTA over MQTT — server side.

Implements the device team's "ESP32 MQTT OTA Firmware Update Architecture"
(stop-and-wait first release). The wire contract is written up for the
firmware side in OTA_PROTOCOL.md; keep the two in step.

Topics, per logger (<root> = settings.OTA_TOPIC_ROOT, default "devices"):

  <root>/<serial>/ota/command   server -> logger  JSON  START_UPDATE / PAUSE / RESUME / CANCEL
  <root>/<serial>/ota/metadata  server -> logger  JSON  release + session description
  <root>/<serial>/ota/data      server -> logger  BIN   16-byte header + chunk bytes
  <root>/<serial>/ota/ack       logger -> server  JSON  {"session_id", "chunk"}
  <root>/<serial>/ota/request   logger -> server  JSON  {"session_id", "chunk", "reason"}
  <root>/<serial>/ota/status    logger -> server  JSON  {"session_id", "state", ...}

All QoS 1, never retained.

Chunk header (network byte order, 4 x uint32):
  session_id | chunk_index | payload_length | crc32(payload)

The engine is transport-agnostic: it is handed a ``publish(topic, payload)``
callable and fed incoming messages through ``on_message``. ``run_ota`` wires it
to a paho client; the tests wire it to devices/ota_sim.SimulatedLogger.

Threading: everything here runs on ONE thread (the worker's main loop). The
paho network thread only enqueues messages, so no DB work or flash-sized loop
ever happens inside an MQTT callback.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import struct
import time
import zlib
from dataclasses import dataclass
from datetime import timedelta
from typing import Callable, Dict, Optional, Union

from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone

from .models import Device, FirmwareRelease, OtaCampaign, OtaEvent, OtaJob

logger = logging.getLogger("devices.ota")

HEADER = struct.Struct(">IIII")
HEADER_SIZE = HEADER.size  # 16

Payload = Union[bytes, str]
Publish = Callable[[str, Payload], None]

# Device-reported states (status topic) -> job state.
DEVICE_STATE_MAP = {
    "READY": OtaJob.DOWNLOADING,
    "READY_TO_RECEIVE": OtaJob.DOWNLOADING,
    "DOWNLOADING": OtaJob.DOWNLOADING,
    "VERIFYING": OtaJob.VERIFYING,
    "INSTALLING": OtaJob.INSTALLING,
    "REBOOTING": OtaJob.REBOOTING,
    "BOOT_VALIDATION": OtaJob.REBOOTING,
    "SUCCESS": OtaJob.SUCCESS,
    "ROLLBACK": OtaJob.ROLLBACK,
    "FAILED": OtaJob.FAILED,
    "REJECTED": OtaJob.FAILED,
    "CANCELLED": OtaJob.CANCELLED,
}


# ---------------------------------------------------------------------------
# Wire helpers
# ---------------------------------------------------------------------------

def topic_root() -> str:
    return settings.OTA_TOPIC_ROOT.strip("/")


def ota_topic(serial: str, leaf: str) -> str:
    return f"{topic_root()}/{serial}/ota/{leaf}"


def inbound_subscriptions():
    root = topic_root()
    return [f"{root}/+/ota/ack", f"{root}/+/ota/request", f"{root}/+/ota/status"]


def parse_inbound_topic(topic: str):
    """'devices/KB-1/ota/ack' -> ('KB-1', 'ack'); None for anything else."""
    m = re.match(rf"^{re.escape(topic_root())}/([^/]+)/ota/(ack|request|status)$", topic)
    return (m.group(1), m.group(2)) if m else None


def pack_chunk(session_id: int, index: int, data: bytes) -> bytes:
    return HEADER.pack(session_id, index, len(data), zlib.crc32(data) & 0xFFFFFFFF) + data


def unpack_chunk(payload: bytes):
    """-> (session_id, index, data, crc_ok). Raises ValueError on a bad frame."""
    if len(payload) < HEADER_SIZE:
        raise ValueError("frame shorter than header")
    session_id, index, length, crc = HEADER.unpack_from(payload)
    data = payload[HEADER_SIZE:]
    if length != len(data):
        raise ValueError(f"length field {length} != payload {len(data)}")
    return session_id, index, data, (zlib.crc32(data) & 0xFFFFFFFF) == crc


def total_chunks(size: int, chunk_size: int) -> int:
    return (size + chunk_size - 1) // chunk_size


def normalise_version(v: str) -> str:
    return (v or "").strip().lower().lstrip("v")


# ---------------------------------------------------------------------------
# Release intake
# ---------------------------------------------------------------------------

ESP_IMAGE_MAGIC = 0xE9
ESP_APP_DESC_MAGIC = 0xABCD5432
ESP_APP_DESC_OFFSET = 0x20  # 24-byte image header + 8-byte first segment header
ESP_CHIP_ID_OFFSET = 12     # esp_image_header_t.chip_id (uint16 LE)
ESP_CHIPS = {0: "esp32", 2: "esp32s2", 5: "esp32c3", 9: "esp32s3", 12: "esp32c2",
             13: "esp32c6", 16: "esp32h2", 18: "esp32p4", 20: "esp32c61", 23: "esp32c5"}
PARTITION_TABLE_MAGIC = b"\xAA\x50"
MAX_BUNDLE_FILES = 40


class InvalidFirmware(ValueError):
    pass


def esp_chip(data: bytes) -> str:
    if len(data) < 16 or data[0] != ESP_IMAGE_MAGIC:
        return ""
    (cid,) = struct.unpack_from("<H", data, ESP_CHIP_ID_OFFSET)
    return ESP_CHIPS.get(cid, f"chip-{cid}")


def inspect_esp32_image(data: bytes) -> Dict[str, str]:
    """Sanity-check an ESP-IDF application image and read its app descriptor.

    Raises InvalidFirmware for something that is plainly not an app image
    (wrong magic) so a .hex, .elf or a zip never becomes a release.
    """
    if len(data) < 0x100:
        raise InvalidFirmware("file is too small to be an ESP32 application image")
    if data[0] != ESP_IMAGE_MAGIC:
        raise InvalidFirmware(
            f"not an ESP32 application image (first byte 0x{data[0]:02X}, expected 0xE9). "
            "Upload the app .bin, not the .elf, merged flash image or bootloader."
        )
    info = {"version": "", "project": "", "chip": esp_chip(data), "has_app_desc": False}
    (magic,) = struct.unpack_from("<I", data, ESP_APP_DESC_OFFSET)
    if magic == ESP_APP_DESC_MAGIC:
        base = ESP_APP_DESC_OFFSET + 16  # magic, secure_version, reserv1[2]
        info["has_app_desc"] = True
        info["version"] = data[base:base + 32].split(b"\0", 1)[0].decode("ascii", "replace")
        info["project"] = data[base + 32:base + 64].split(b"\0", 1)[0].decode("ascii", "replace")
    return info


def classify_file(name: str, data: bytes) -> str:
    """Which build output is this? Content first, file name as a tie-breaker."""
    base = name.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if base.endswith((".sig", ".signature")):
        return "signature"
    if base.endswith(".json"):
        return "build_info"
    if data[:2] == PARTITION_TABLE_MAGIC:
        return "partition_table"
    if "ota_data" in base or (data and len(data) <= 0x4000 and set(data) == {0xFF}):
        return "ota_data"
    if data[:1] == bytes([ESP_IMAGE_MAGIC]):
        if "merged" in base or "flash_image" in base or "factory" in base:
            return "merged_image"
        if len(data) > ESP_APP_DESC_OFFSET + 4 and struct.unpack_from(
                "<I", data, ESP_APP_DESC_OFFSET)[0] == ESP_APP_DESC_MAGIC:
            return "app"
        return "bootloader"
    return "other"


# Files worth keeping out of an ESP-IDF build folder / zip; everything else
# (object files, .elf, .map, CMake state) is ignored.
_KEEP_SUFFIX = (".bin", ".sig", ".signature")
_KEEP_JSON = ("project_description.json", "flasher_args.json")


def expand_upload(files):
    """[(name, bytes)] -> [(name, bytes)], unpacking any .zip and dropping
    files that are not firmware build outputs."""
    import io
    import zipfile

    out = []
    for name, data in files:
        if name.lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as zf:
                    for info in zf.infolist():
                        if info.is_dir() or info.file_size > settings.OTA_MAX_FIRMWARE_BYTES:
                            continue
                        n = info.filename
                        low = n.lower().rsplit("/", 1)[-1]
                        if low.endswith(_KEEP_SUFFIX) or low in _KEEP_JSON:
                            out.append((n, zf.read(info)))
            except zipfile.BadZipFile:
                raise InvalidFirmware(f"{name} is not a valid zip file")
        else:
            low = name.lower().rsplit("/", 1)[-1]
            if low.endswith(_KEEP_SUFFIX) or low in _KEEP_JSON:
                out.append((name, data))
    if len(out) > MAX_BUNDLE_FILES:
        raise InvalidFirmware(f"{len(out)} firmware files found; upload one build at a time")
    return out


def _build_info(files):
    info = {}
    for name, data in files:
        if name.lower().endswith("project_description.json"):
            try:
                doc = json.loads(data.decode("utf-8"))
                info.update({k: doc.get(k) for k in ("target", "app_bin", "project_version",
                                                       "project_name", "idf_ver") if doc.get(k)})
            except (ValueError, UnicodeDecodeError):
                pass
    return info


def create_release_from_files(*, files, user, version: str = "", product: str = "",
                              hardware_revision: str = "", signature: str = "",
                              notes: str = "", chip: str = "") -> FirmwareRelease:
    """A whole build upload: pick the one OTA app image, keep the rest as assets."""
    from .models import FirmwareAsset

    files = expand_upload(files)
    if not files:
        raise InvalidFirmware("no firmware files found (expected the app .bin, or a build "
                              "folder / zip containing it)")
    kinds = [(n, d, classify_file(n, d)) for n, d in files]
    build = _build_info(files)
    apps = [(n, d) for n, d, k in kinds if k == "app"]
    if len(apps) > 1 and build.get("app_bin"):
        named = [a for a in apps if a[0].replace("\\", "/").rsplit("/", 1)[-1] == build["app_bin"]]
        apps = named or apps
    if not apps:
        raise InvalidFirmware("none of the files is an ESP32 application image. The OTA image "
                              "is the app .bin (e.g. build/<project>.bin), not the bootloader, "
                              "partition table or merged flash image.")
    if len(apps) > 1:
        raise InvalidFirmware("more than one application image: "
                              + ", ".join(n for n, _ in apps) + ". Upload one build at a time.")
    app_name, app_data = apps[0]
    if not signature:
        for n, d, k in kinds:
            if k == "signature":
                try:
                    signature = d.decode("ascii").strip()
                except UnicodeDecodeError:
                    import base64
                    signature = base64.b64encode(d).decode()
                break
    release = create_release(
        data=app_data, file_name=app_name.replace("\\", "/").rsplit("/", 1)[-1],
        user=user, version=version or build.get("project_version", ""),
        product=product, hardware_revision=hardware_revision, signature=signature,
        notes=notes, chip=chip or build.get("target", ""),
    )
    for n, d, k in kinds:
        if d is app_data:
            continue
        FirmwareAsset.objects.create(
            release=release, kind=k, file_name=n[-255:], file_size=len(d),
            sha256=hashlib.sha256(d).hexdigest(), data=d)
    return release


def create_release(*, data: bytes, version: str, user, product: str = "SOLAR_DATALOGGER",
                   hardware_revision: str = "V1", signature: str = "", notes: str = "",
                   file_name: str = "", chip: str = "") -> FirmwareRelease:
    if not data:
        raise InvalidFirmware("empty file")
    if len(data) > settings.OTA_MAX_FIRMWARE_BYTES:
        raise InvalidFirmware(
            f"file is {len(data)} bytes; the limit is {settings.OTA_MAX_FIRMWARE_BYTES}"
        )
    version = (version or "").strip()
    info = inspect_esp32_image(data)
    if not info["has_app_desc"]:
        raise InvalidFirmware(
            "this is an ESP32 image but not an application (no app descriptor) — probably the "
            "bootloader or a merged flash image. Upload the app .bin."
        )
    expected = (chip or settings.OTA_EXPECTED_CHIP).strip().lower()
    if expected and info["chip"] != expected:
        raise InvalidFirmware(
            f"this image is built for {info['chip'] or 'an unknown chip'}, the loggers are "
            f"{expected}. Rebuild with `idf.py set-target {expected}`."
        )
    if not version:
        version = info["version"]
    if not version:
        raise InvalidFirmware("version is required (none found inside the BIN)")
    product = (product or "SOLAR_DATALOGGER").strip()
    hardware_revision = (hardware_revision or "V1").strip()
    return FirmwareRelease.objects.create(
        product=product,
        hardware_revision=hardware_revision,
        version=version,
        firmware_id=f"{product}_{hardware_revision}_{version}",
        file_name=file_name[:255],
        file_size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        signature=(signature or "").strip(),
        embedded_version=info["version"][:32],
        embedded_project=info["project"][:32],
        chip=info["chip"],
        notes=notes or "",
        data=data,
        uploaded_by=user,
    )


def release_metadata(release: FirmwareRelease, job: OtaJob, chunk_size: int) -> Dict:
    return {
        "session_id": job.session_id,
        "firmware_id": release.firmware_id,
        "product": release.product,
        "hardware_revision": release.hardware_revision,
        "version": release.version,
        "file_size": release.file_size,
        "chunk_size": chunk_size,
        "total_chunks": job.total_chunks,
        "sha256": release.sha256,
        "signature": release.signature,
    }


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

@dataclass
class _Inflight:
    """What the worker last sent a job and when — memory only. Lost on restart,
    which is safe: a job with no entry is (re)sent on the next tick."""
    kind: str          # "start" | "chunk"
    chunk: int
    sent_at: float
    tries: int


class OtaEngine:
    def __init__(self, publish: Publish, clock: Callable[[], float] = time.monotonic):
        self.publish = publish
        self.clock = clock
        self.inflight: Dict[int, _Inflight] = {}
        self._release_bytes: Dict[int, bytes] = {}
        # Last status seen per campaign, to turn API-side pause/resume into
        # PAUSE/RESUME commands (the API process never publishes itself).
        self._seen_status: Dict[int, str] = {}

    # -- helpers ---------------------------------------------------------

    def _bytes(self, release: FirmwareRelease) -> bytes:
        data = self._release_bytes.get(release.pk)
        if data is None:
            data = bytes(FirmwareRelease.objects.values_list("data", flat=True).get(pk=release.pk))
            self._release_bytes[release.pk] = data
        return data

    @staticmethod
    def _event(job: OtaJob, kind: str, message: str = "", detail=None):
        OtaEvent.objects.create(job=job, kind=kind, message=message[:2000], detail=detail)

    def _set_state(self, job: OtaJob, state: str, message: str = "", *, error: str = "",
                   extra_fields=()):
        now = timezone.now()
        prev = job.state
        job.state = state
        job.last_activity_at = now
        fields = ["state", "last_activity_at", *extra_fields]
        if error:
            job.error = error[:2000]
            fields.append("error")
        if state in OtaJob.FINAL_STATES and not job.finished_at:
            job.finished_at = now
            fields.append("finished_at")
        job.save(update_fields=list(dict.fromkeys(fields)))
        if state in OtaJob.FINAL_STATES or state not in OtaJob.TRANSFER_STATES:
            self.inflight.pop(job.pk, None)
        self._event(job, "state", message or f"{prev} -> {state}",
                    {"from": prev, "to": state, **({"error": error} if error else {})})
        logger.info("OTA %s job=%s %s -> %s %s", job.device.serial_number, job.pk, prev, state,
                    error or message)

    @staticmethod
    def _hhmm(dt) -> str:
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo(settings.DEVICE_TIMEZONE)).strftime("%H:%M:%S")

    def _why_silent(self, job: OtaJob, what: str) -> str:
        """Turn 'the logger said nothing' into the actual reason, using the
        gateway link state (status topic + MQTT Last Will) we already track."""
        d = Device.objects.filter(pk=job.device_id).values(
            "link_state", "link_state_since", "link_reported_at").first() or {}
        state, since = d.get("link_state"), d.get("link_state_since")
        started = job.started_at
        topic = ota_topic(job.device.serial_number, "command")
        if state == "offline" and since and started and since >= started:
            secs = int((since - started).total_seconds())
            return (f"{what}: the logger DROPPED OFF MQTT {secs}s after the update started "
                    f"(broker published its Last Will at {self._hhmm(since)}) and has not "
                    "reconnected. Most likely the firmware crashed or rebooted while handling "
                    "the OTA message — check the logger's serial log at that time.")
        if state == "offline":
            when = f" since {self._hhmm(since)}" if since else ""
            return f"{what}: the logger was already offline{when} — power it up and retry."
        seen = d.get("link_reported_at")
        seen_txt = f" (last status {self._hhmm(seen)})" if seen else ""
        return (f"{what}: the logger is online{seen_txt} but never replied on "
                f"{ota_topic(job.device.serial_number, 'status')}. Its firmware is not "
                f"subscribed to {topic} (topic mismatch) or has no OTA support.")

    def _note_link_drop(self, job: OtaJob):
        """Log once in the job's event trail when its logger drops mid-update."""
        d = Device.objects.filter(pk=job.device_id).values("link_state", "link_state_since").first() or {}
        since = d.get("link_state_since")
        if (d.get("link_state") == "offline" and since and job.started_at and since >= job.started_at
                and not job.events.filter(kind="link", at__gte=since).exists()):
            self._event(job, "link", f"logger went OFFLINE at {self._hhmm(since)} (MQTT Last Will)")

    def _send_command(self, job: OtaJob, cmd: str, **extra):
        body = {"cmd": cmd, "session_id": job.session_id, **extra}
        self.publish(ota_topic(job.device.serial_number, "command"), json.dumps(body))

    def _send_start(self, job: OtaJob, tries: int):
        campaign = job.campaign
        release = campaign.release
        meta = release_metadata(release, job, campaign.chunk_size)
        serial = job.device.serial_number
        # Metadata first so it is already there when the logger acts on START.
        self.publish(ota_topic(serial, "metadata"), json.dumps(meta))
        self._send_command(job, "START_UPDATE", firmware_id=release.firmware_id,
                           version=release.version)
        self.inflight[job.pk] = _Inflight("start", -1, self.clock(), tries)

    def _send_chunk(self, job: OtaJob, index: int, tries: int):
        cs = job.campaign.chunk_size
        data = self._bytes(job.campaign.release)[index * cs:(index + 1) * cs]
        self.publish(ota_topic(job.device.serial_number, "data"),
                     pack_chunk(job.session_id, index, data))
        self.inflight[job.pk] = _Inflight("chunk", index, self.clock(), tries)

    # -- campaign driving (tick) -------------------------------------------

    def tick(self):
        """Start queued jobs, retry timed-out sends, settle finished campaigns."""
        for campaign in OtaCampaign.objects.filter(
            status__in=[OtaCampaign.RUNNING, OtaCampaign.PAUSED, OtaCampaign.CANCELLED],
            finished_at__isnull=True,
        ).select_related("release"):
            before = self._seen_status.get(campaign.pk)
            self._seen_status[campaign.pk] = campaign.status
            if before == OtaCampaign.RUNNING and campaign.status == OtaCampaign.PAUSED:
                self.pause(campaign)
            elif before == OtaCampaign.PAUSED and campaign.status == OtaCampaign.RUNNING:
                self.resume(campaign)
            if campaign.status == OtaCampaign.CANCELLED:
                self._cancel_campaign(campaign)
            elif campaign.status == OtaCampaign.RUNNING:
                self._drive_campaign(campaign)
            else:
                self._check_post_transfer(campaign)

    def _jobs(self, campaign, states):
        return list(
            campaign.jobs.filter(state__in=states).select_related("device", "campaign__release")
        )

    def _drive_campaign(self, campaign: OtaCampaign):
        now = self.clock()
        # 1. timeouts / (re)sends for jobs mid-transfer
        for job in self._jobs(campaign, OtaJob.TRANSFER_STATES):
            fl = self.inflight.get(job.pk)
            self._note_link_drop(job)
            if job.state == OtaJob.REQUESTED:
                if fl is None:
                    self._send_start(job, 1)
                elif now - fl.sent_at >= settings.OTA_READY_TIMEOUT_S:
                    if fl.tries >= settings.OTA_START_TRIES:
                        self._set_state(job, OtaJob.FAILED, error=self._why_silent(
                            job, f"no answer to START_UPDATE after {fl.tries} tries"))
                    else:
                        self._event(job, "resend", f"START_UPDATE try {fl.tries + 1}")
                        self._send_start(job, fl.tries + 1)
            else:  # DOWNLOADING
                if job.next_chunk >= job.total_chunks:
                    continue
                if fl is None or fl.kind != "chunk" or fl.chunk != job.next_chunk:
                    self._send_chunk(job, job.next_chunk, 1)
                elif now - fl.sent_at >= settings.OTA_ACK_TIMEOUT_S:
                    if fl.tries >= settings.OTA_CHUNK_TRIES:
                        self._set_state(job, OtaJob.FAILED, error=self._why_silent(
                            job, f"chunk {job.next_chunk} not acknowledged after {fl.tries} tries"))
                    else:
                        job.resends += 1
                        job.save(update_fields=["resends"])
                        self._event(job, "resend", f"chunk {job.next_chunk} ack timeout",
                                    {"chunk": job.next_chunk, "try": fl.tries + 1})
                        self._send_chunk(job, job.next_chunk, fl.tries + 1)

        # 2. post-transfer waits
        self._check_post_transfer(campaign)

        # 3. start queued jobs up to max_parallel
        active = campaign.jobs.filter(state__in=OtaJob.TRANSFER_STATES).count()
        free = campaign.max_parallel - active
        if free > 0:
            release = campaign.release
            for job in campaign.jobs.filter(state=OtaJob.QUEUED).select_related(
                "device", "campaign__release"
            )[:free]:
                self._start_job(job, release)

        # 4. done?
        if not campaign.jobs.exclude(state__in=OtaJob.FINAL_STATES).exists():
            campaign.status = OtaCampaign.COMPLETED
            campaign.finished_at = timezone.now()
            campaign.save(update_fields=["status", "finished_at"])
            logger.info("OTA campaign %s completed", campaign.pk)

    def _start_job(self, job: OtaJob, release: FirmwareRelease):
        device = job.device
        current = device.firmware_reported or device.firmware_version or ""
        if job.campaign.skip_if_current and current and (
            normalise_version(current) == normalise_version(release.version)
        ):
            job.from_version = current
            job.save(update_fields=["from_version"])
            self._set_state(job, OtaJob.SKIPPED, f"already on {current}")
            return
        job.session_id = secrets.randbelow(0xFFFFFFFE) + 1
        job.total_chunks = total_chunks(release.file_size, job.campaign.chunk_size)
        job.next_chunk = 0
        job.attempt += 1
        job.from_version = current
        job.error = ""
        job.started_at = timezone.now()
        job.finished_at = None
        job.save(update_fields=["session_id", "total_chunks", "next_chunk", "attempt",
                                "from_version", "error", "started_at", "finished_at"])
        self._set_state(job, OtaJob.REQUESTED,
                        f"START_UPDATE session {job.session_id} ({job.total_chunks} chunks) "
                        f"on {ota_topic(device.serial_number, 'command')}")
        if device.link_state == "offline":
            self._event(job, "link", "logger is OFFLINE right now — it will only get the "
                                     "update if it reconnects within the retry window")
        self._send_start(job, 1)

    def _check_post_transfer(self, campaign: OtaCampaign):
        cutoff = timezone.now() - timedelta(seconds=settings.OTA_FINAL_TIMEOUT_S)
        for job in self._jobs(campaign, OtaJob.POST_TRANSFER_STATES):
            # Fallback proof: the logger's normal status topic already reports
            # fw_ver. Once it shows the new version after the transfer, it
            # booted the new image even if the final OTA status got lost.
            dev = Device.objects.filter(pk=job.device_id).values(
                "firmware_reported", "link_reported_at").first() or {}
            fw = dev.get("firmware_reported") or ""
            seen = dev.get("link_reported_at")
            if (fw and normalise_version(fw) == normalise_version(campaign.release.version)
                    and seen and job.last_activity_at and seen > job.last_activity_at):
                job.reported_version = fw
                self._set_state(job, OtaJob.SUCCESS,
                                f"gateway status reports fw_ver {fw}",
                                extra_fields=["reported_version"])
            elif job.last_activity_at and job.last_activity_at < cutoff:
                self._set_state(job, OtaJob.FAILED, error=(
                    f"no final result within {int(settings.OTA_FINAL_TIMEOUT_S)}s of "
                    f"'{job.state}' — check the logger's firmware version"))

    def _cancel_campaign(self, campaign: OtaCampaign):
        for job in self._jobs(campaign, (OtaJob.QUEUED,) + OtaJob.TRANSFER_STATES):
            if job.state != OtaJob.QUEUED:
                self._send_command(job, "CANCEL")
            self._set_state(job, OtaJob.CANCELLED, "campaign cancelled")
        # Jobs past the transfer cannot be stopped; wait for their result.
        self._check_post_transfer(campaign)
        if not campaign.jobs.exclude(state__in=OtaJob.FINAL_STATES).exists():
            campaign.finished_at = timezone.now()
            campaign.save(update_fields=["finished_at"])

    def pause(self, campaign: OtaCampaign):
        for job in self._jobs(campaign, OtaJob.TRANSFER_STATES):
            self._send_command(job, "PAUSE")
            self.inflight.pop(job.pk, None)

    def resume(self, campaign: OtaCampaign):
        for job in self._jobs(campaign, OtaJob.TRANSFER_STATES):
            self._send_command(job, "RESUME")
            self.inflight.pop(job.pk, None)  # next tick resends the current step

    # -- inbound -------------------------------------------------------------

    def on_message(self, topic: str, payload: bytes):
        parsed = parse_inbound_topic(topic)
        if not parsed:
            return
        serial, leaf = parsed
        try:
            doc = json.loads(payload.decode("utf-8") if isinstance(payload, bytes) else payload)
            if not isinstance(doc, dict):
                raise ValueError("not an object")
        except (ValueError, UnicodeDecodeError):
            logger.warning("OTA %s/%s: unparseable payload %r", serial, leaf, payload[:120])
            return
        job = self._find_job(serial, doc.get("session_id"), leaf)
        if job is None:
            logger.info("OTA %s/%s for no active job: %s", serial, leaf, doc)
            return
        with transaction.atomic():
            if leaf == "ack":
                self._on_ack(job, doc)
            elif leaf == "request":
                self._on_request(job, doc)
            else:
                self._on_status(job, doc)

    def _find_job(self, serial: str, session_id, leaf: str) -> Optional[OtaJob]:
        qs = OtaJob.objects.select_related("device", "campaign__release").filter(
            device__serial_number=serial, state__in=OtaJob.ACTIVE_STATES)
        try:
            sid = int(session_id) if session_id is not None else None
        except (TypeError, ValueError):
            sid = None
        if sid is not None:
            job = qs.filter(session_id=sid).first()
            if job:
                return job
        # After its reboot a logger may not remember the session; accept its
        # final status for the one job of its that is past the transfer.
        if leaf == "status":
            return qs.filter(state__in=OtaJob.POST_TRANSFER_STATES).order_by("-started_at").first()
        return None

    @staticmethod
    def _chunk_of(doc) -> Optional[int]:
        try:
            return int(doc.get("chunk", doc.get("chunk_index")))
        except (TypeError, ValueError):
            return None

    def _on_ack(self, job: OtaJob, doc):
        idx = self._chunk_of(doc)
        if idx is None:
            return
        if job.state == OtaJob.REQUESTED:
            # An ACK proves the logger is receiving even if READY got lost.
            self._set_state(job, OtaJob.DOWNLOADING, "first ACK (READY not seen)")
        if job.state != OtaJob.DOWNLOADING or idx != job.next_chunk:
            # Duplicate ACK for an older chunk, or out of order: nothing to do.
            # The logger re-ACKs duplicates by design; the timeout covers loss.
            return
        job.next_chunk = idx + 1
        job.last_activity_at = timezone.now()
        job.save(update_fields=["next_chunk", "last_activity_at"])
        if job.next_chunk >= job.total_chunks:
            self._set_state(job, OtaJob.VERIFYING, f"all {job.total_chunks} chunks acknowledged")
        elif job.campaign.status == OtaCampaign.RUNNING:
            self._send_chunk(job, job.next_chunk, 1)
        else:
            self.inflight.pop(job.pk, None)

    def _on_request(self, job: OtaJob, doc):
        idx = self._chunk_of(doc)
        if idx is None or job.state != OtaJob.DOWNLOADING:
            return
        if idx > job.next_chunk or idx >= job.total_chunks:
            self._event(job, "request", f"ignored request for chunk {idx}", doc)
            return
        # The logger is the authority on what it has written.
        job.next_chunk = idx
        job.resends += 1
        job.last_activity_at = timezone.now()
        job.save(update_fields=["next_chunk", "resends", "last_activity_at"])
        self._event(job, "request", f"logger asked for chunk {idx}: {doc.get('reason', '')}", doc)
        if job.campaign.status == OtaCampaign.RUNNING:
            fl = self.inflight.get(job.pk)
            tries = fl.tries + 1 if fl and fl.kind == "chunk" and fl.chunk == idx else 1
            self._send_chunk(job, idx, tries)

    def _on_status(self, job: OtaJob, doc):
        raw = str(doc.get("state") or doc.get("status") or "").upper()
        version = str(doc.get("version") or doc.get("installed_version") or "")[:32]
        if version:
            job.reported_version = version
            job.save(update_fields=["reported_version"])
        target = DEVICE_STATE_MAP.get(raw)
        if target is None:
            self._event(job, "status", f"logger: {raw or '?'}", doc)
            return
        error = str(doc.get("error") or doc.get("reason") or "")
        if raw == "REJECTED" and not error:
            error = "logger rejected the update"
        if target == job.state:
            self._event(job, "status", f"logger: {raw}", doc)
            return
        if target == OtaJob.DOWNLOADING and job.state != OtaJob.REQUESTED:
            self._event(job, "status", f"logger: {raw}", doc)
            return
        if target == OtaJob.SUCCESS and version and normalise_version(version) != normalise_version(
                job.campaign.release.version):
            self._set_state(job, OtaJob.FAILED, f"logger: {raw}", error=(
                f"logger reports SUCCESS but runs {version}, expected {job.campaign.release.version}"))
            return
        self._set_state(job, target, f"logger: {raw}", error=error)
        if target == OtaJob.DOWNLOADING and job.campaign.status == OtaCampaign.RUNNING:
            self._send_chunk(job, job.next_chunk, 1)


def loop_once(engine: OtaEngine, inbox, wait: float = 0.5, tick_every: float = 1.0,
              _state={"last": 0.0}):
    """One main-loop iteration for run_ota: drain messages, then tick."""
    import queue as _q

    close_old_connections()  # a long-lived worker must survive a DB restart
    try:
        topic, payload = inbox.get(timeout=wait)
        engine.on_message(topic, payload)
        while True:
            topic, payload = inbox.get_nowait()
            engine.on_message(topic, payload)
    except _q.Empty:
        pass
    now = engine.clock()
    if now - _state["last"] >= tick_every:
        _state["last"] = now
        engine.tick()
