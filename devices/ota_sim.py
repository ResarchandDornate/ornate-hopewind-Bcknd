"""A simulated ESP32 logger for OTA — the firmware side of OTA_PROTOCOL.md.

Used by the tests (in-memory, deterministic) and by
``manage.py simulate_ota_device`` against a real broker. It is also a
reference for the firmware team: every rule the real logger must follow is
here in ~150 lines.

Faults can be injected to exercise the server's recovery paths:
  drop_chunks      chunk indexes to silently lose once (server must resend)
  corrupt_chunks   chunk indexes whose first copy arrives with a bad CRC
                   (logger must REQUEST it again, never write it)
  duplicate_acks   re-ACK each chunk twice (server must not skip ahead)
  reject           answer START_UPDATE with REJECTED
  fail_health      new image boots but fails health check -> ROLLBACK
  silent           never answer anything (offline / no OTA firmware)
"""

from __future__ import annotations

import hashlib
import json
from typing import Callable, Optional, Set

from .ota import ota_topic, unpack_chunk


class SimulatedLogger:
    def __init__(self, serial: str, publish: Callable[[str, bytes], None], *,
                 version: str = "1.0.0", product: str = "SOLAR_DATALOGGER",
                 hardware_revision: str = "V1", drop_chunks: Optional[Set[int]] = None,
                 corrupt_chunks: Optional[Set[int]] = None, duplicate_acks: bool = False,
                 reject: bool = False, fail_health: bool = False, silent: bool = False):
        self.serial = serial
        self.publish = publish
        self.running_version = version
        self.product = product
        self.hardware_revision = hardware_revision
        self.drop_chunks = set(drop_chunks or ())
        self.corrupt_chunks = set(corrupt_chunks or ())
        self.duplicate_acks = duplicate_acks
        self.reject = reject
        self.fail_health = fail_health
        self.silent = silent
        self.meta: Optional[dict] = None
        self.session: Optional[int] = None
        self.expected = 0
        self.slot = bytearray()           # the inactive OTA partition
        self.paused = False
        self.log = []

    # -- outbound ---------------------------------------------------------

    def _send(self, leaf: str, body: dict):
        if not self.silent:
            self.publish(ota_topic(self.serial, leaf), json.dumps(body).encode())

    def _status(self, state: str, **extra):
        self.log.append(state)
        self._send("status", {"session_id": self.session, "state": state, **extra})

    # -- inbound ----------------------------------------------------------

    def handle(self, topic: str, payload: bytes):
        leaf = topic.rsplit("/", 1)[-1]
        if leaf == "metadata":
            self.meta = json.loads(payload)
        elif leaf == "command":
            self._command(json.loads(payload))
        elif leaf == "data":
            self._data(payload)

    def _command(self, cmd: dict):
        name = cmd.get("cmd")
        if name == "START_UPDATE":
            meta = self.meta or {}
            if meta.get("session_id") != cmd.get("session_id"):
                return  # metadata for this session not here yet; server retries
            if cmd["session_id"] == self.session and not self.reject:
                return self._status("READY")   # repeat START: keep slot + position
            self.session = cmd["session_id"]
            if self.reject:
                return self._status("REJECTED", error="simulated rejection")
            if meta.get("product") != self.product or meta.get(
                    "hardware_revision") != self.hardware_revision:
                return self._status("REJECTED", error="wrong product / hardware revision")
            # esp_ota_get_next_update_partition + esp_ota_begin
            self.slot = bytearray()
            self.expected = 0
            self.paused = False
            self._status("READY")
        elif name == "PAUSE":
            self.paused = True
        elif name == "RESUME":
            self.paused = False
        elif name == "CANCEL" and cmd.get("session_id") == self.session:
            self.slot = bytearray()     # esp_ota_abort
            self._status("CANCELLED")
            self.session = None

    def _data(self, payload: bytes):
        try:
            session, index, data, crc_ok = unpack_chunk(payload)
        except ValueError:
            return
        if session != self.session or self.meta is None:
            return
        if index in self.drop_chunks:
            self.drop_chunks.discard(index)
            return
        if index in self.corrupt_chunks:
            self.corrupt_chunks.discard(index)
            crc_ok = False
        if index < self.expected:
            # Duplicate of something already written: never write twice, re-ACK.
            return self._send("ack", {"session_id": session, "chunk": index})
        if index > self.expected or not crc_ok:
            return self._send("request", {
                "session_id": session, "chunk": self.expected,
                "reason": "crc" if not crc_ok else f"gap (got {index})",
            })
        self.slot += data                 # esp_ota_write
        self.expected += 1
        self._send("ack", {"session_id": session, "chunk": index})
        if self.duplicate_acks:
            self._send("ack", {"session_id": session, "chunk": index})
        if self.expected == self.meta["total_chunks"]:
            self._finish()

    def _finish(self):
        self._status("VERIFYING")
        if (len(self.slot) != self.meta["file_size"]
                or hashlib.sha256(self.slot).hexdigest() != self.meta["sha256"]):
            self.slot = bytearray()
            return self._status("FAILED", error="sha256 mismatch")
        self._status("INSTALLING")       # esp_ota_set_boot_partition
        self._status("REBOOTING")        # esp_restart
        if self.fail_health:             # bootloader rolls back
            return self._status("ROLLBACK", version=self.running_version,
                                error="health check failed")
        self.running_version = self.meta["version"]
        # esp_ota_mark_app_valid_cancel_rollback, then report
        self._status("SUCCESS", version=self.running_version)
