# Firmware OTA over MQTT — wire contract

Server side of *ESP32 MQTT OTA Firmware Update Architecture* (device team).
Server code: `devices/ota.py` (engine), `run_ota` (worker), `devices/ota_sim.py`
(a simulated logger that follows every rule below — use it as the reference).

Broker: HiveMQ Cloud, TLS 8883, the same broker and credentials the loggers
already use. All messages **QoS 1, retain = false**.

`<serial>` is the logger's serial exactly as it publishes telemetry
(e.g. `KB-FRON-OR-2026-12`). Topic root `devices` is configurable
(`OTA_TOPIC_ROOT`) if the firmware needs a different prefix.

## Topics

| Topic | Dir | Format |
|---|---|---|
| `devices/<serial>/ota/metadata` | server → logger | JSON |
| `devices/<serial>/ota/command`  | server → logger | JSON |
| `devices/<serial>/ota/data`     | server → logger | binary |
| `devices/<serial>/ota/ack`      | logger → server | JSON |
| `devices/<serial>/ota/request`  | logger → server | JSON |
| `devices/<serial>/ota/status`   | logger → server | JSON |

The logger subscribes to `devices/<serial>/ota/+` (or the three server→logger
topics). Its MQTT receive buffer must hold **chunk_size + 16** bytes
(4112 for the default 4096 chunk). If the GSM path cannot, tell us the limit:
chunk size is set per campaign (256–65536).

## 1. Start

Server publishes **metadata first, then command**, with the same `session_id`:

```json
// devices/<serial>/ota/metadata
{"session_id": 3141592653, "firmware_id": "SOLAR_DATALOGGER_V1_1.2.0",
 "product": "SOLAR_DATALOGGER", "hardware_revision": "V1", "version": "1.2.0",
 "file_size": 1048576, "chunk_size": 4096, "total_chunks": 256,
 "sha256": "<64 hex>", "signature": "<as supplied at upload, may be empty>"}

// devices/<serial>/ota/command
{"cmd": "START_UPDATE", "session_id": 3141592653,
 "firmware_id": "SOLAR_DATALOGGER_V1_1.2.0", "version": "1.2.0"}
```

`session_id` is a uint32, 1 … 4294967295, new for every attempt.

Logger checks product, hardware revision, size vs. partition, power/operating
state, then `esp_ota_begin()` and answers on `status`:

```json
{"session_id": 3141592653, "state": "READY"}
{"session_id": 3141592653, "state": "REJECTED", "error": "wrong hardware revision"}
```

No answer within 60 s → server resends metadata + START (3 tries in all), then
marks the logger FAILED. A START for the session already in progress must be
answered READY again, not restart the slot.

## 2. Chunks (stop-and-wait)

`data` payload = 16-byte header + raw bytes. Header is **big-endian**:

| Offset | Field | Type |
|---|---|---|
| 0 | session_id | uint32 |
| 4 | chunk_index (from 0) | uint32 |
| 8 | payload_length | uint32 |
| 12 | CRC-32 of payload (IEEE, same as zlib/`esp_crc32_le(0, …)`) | uint32 |
| 16 | payload | bytes |

Every chunk is `chunk_size` bytes except possibly the last.

Logger, for each frame:

- wrong `session_id` → ignore.
- `chunk_index < expected` (duplicate) → do **not** write; send the ACK again.
- `chunk_index > expected`, or bad CRC, or length mismatch → do not write; send
  `request` for `expected`.
- otherwise `esp_ota_write()`, then ACK. **ACK only after the write succeeded.**

```json
// devices/<serial>/ota/ack
{"session_id": 3141592653, "chunk": 17}
// devices/<serial>/ota/request
{"session_id": 3141592653, "chunk": 17, "reason": "crc"}
```

Server sends chunk N+1 only after the ACK for N. No ACK within 20 s → resend
the same chunk (6 tries in all), then FAILED. Duplicate ACKs are ignored.

## 3. Finish

After the last chunk is ACKed the server waits (up to 15 min) for status:

```json
{"session_id": 3141592653, "state": "VERIFYING"}
{"session_id": 3141592653, "state": "FAILED", "error": "sha256 mismatch"}
{"session_id": 3141592653, "state": "INSTALLING"}
{"session_id": 3141592653, "state": "REBOOTING"}
// after reboot + health check + esp_ota_mark_app_valid_cancel_rollback():
{"session_id": 3141592653, "state": "SUCCESS", "version": "1.2.0"}
// or, if the bootloader rolled back:
{"session_id": 3141592653, "state": "ROLLBACK", "version": "1.1.0", "error": "health check failed"}
```

- Keep `session_id` in NVS across the reboot so the final status carries it
  (if it is missing, the server still matches the logger's one pending job).
- `version` in SUCCESS must equal the release version, or the server records
  FAILED ("runs X, expected Y").
- Fallback: if the final status is lost, the server also accepts the logger's
  normal gateway status reporting `fw_ver` = the new version.

Optional progress: `{"session_id":…, "state":"DOWNLOADING", "progress": 42}` is
logged but not required.

## 4. Other commands (server → logger)

```json
{"cmd": "PAUSE",  "session_id": …}   // stop expecting chunks; keep slot + position
{"cmd": "RESUME", "session_id": …}   // server resends the next chunk it needs
{"cmd": "CANCEL", "session_id": …}   // esp_ota_abort(); reply state CANCELLED
```

CANCEL is only sent before the transfer completes; an install in progress is
never interrupted.

## 5. Server behaviour summary

- One campaign = one release → all loggers or a selected set; `max_parallel`
  loggers download at once, each stop-and-wait.
- Loggers already reporting the target `fw_ver` are skipped.
- A logger can be in only one running campaign.
- Worker restart mid-transfer: it resends the next un-ACKed chunk; the logger
  re-ACKs duplicates, so the transfer continues.
- Everything (releases, campaigns, per-logger jobs, every state change and
  resend) is kept permanently.

## 6. Upload rules

Upload the **application .bin** (first byte `0xE9`), not the merged flash image,
`.elf` or bootloader. The server reads the version and project name from the
ESP-IDF app descriptor and computes size and SHA-256 itself. A signature, if
used, is produced offline and pasted at upload; the server passes it through.

## Testing without hardware

```
docker exec -it hopewind-ota python manage.py simulate_ota_device <serial> \
    [--version 1.0.0] [--drop 4] [--corrupt 7] [--reject] [--fail-health]
```

The simulator only uses `devices/<serial>/ota/*` (never `ornate/#`), so it
cannot touch telemetry. Run a campaign against a device row with that serial.
