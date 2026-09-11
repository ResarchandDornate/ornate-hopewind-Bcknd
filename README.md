# Krishna Box — IoT Device Monitoring Backend

Django backend for monitoring IoT devices. It ingests telemetry from an MQTT
broker, buffers it through Redis Streams, bulk-writes it to PostgreSQL, and
serves it over REST and WebSockets.

Same architecture as the inverter monitoring portal it was modelled on,
generalised from inverters to arbitrary devices.

## Architecture

```mermaid
flowchart LR
  device[Devices] -->|MQTT| broker[Mosquitto]
  broker --> worker[MQTT worker<br/>receive + enqueue only]
  worker --> redis[(Redis Stream)]
  redis --> batch[Queue worker<br/>validate + bulk upsert]
  batch --> db[(PostgreSQL)]
  batch -->|group_send| ws[WebSocket consumer]
  api[REST API] --> db
  ws --> client[Dashboard]
  api --> client
```

Three processes share one image, selected by the `ROLE` environment variable:

| ROLE    | Command                              | Job |
|---------|--------------------------------------|-----|
| `web`   | `daphne krishna_box_backend.asgi`    | REST API + WebSockets |
| `mqtt`  | `manage.py start_mqtt`               | Subscribe to the broker, enqueue to Redis |
| `queue` | `manage.py consume_device_queue`     | Drain the queue, bulk-write, recompute aggregates |

### Why the queue sits in the middle

The MQTT callback does one thing: a JSON syntax check, then enqueue. No
validation, no database access. Everything else happens in the queue worker.
That way a slow or backed-up database can never stall message receipt — one
device flooding the broker cannot cost every other device its data.

The queue worker pulls up to 100 messages at a time and issues **one** bulk
upsert per batch rather than a round-trip per reading. Messages are acked only
after a successful write, so a worker that dies mid-batch leaves them claimable
rather than losing them.

Scale out `queue-worker` if ingestion throughput needs it. The MQTT worker
rarely needs more than one process — enqueueing is cheap.

### Timestamps, backlog and clock skew

Readings are keyed on `(device, timestamp)` where `timestamp` is the **device's
own reading time**, not arrival time. That makes replays idempotent: a device
reconnecting and flushing its offline buffer upserts existing rows instead of
duplicating them, and so does an MQTT QoS-1 redelivery.

Two flags carry the awkward cases:

- `queued_offline` — the point came from the device's offline backlog. Old
  reading time, fresh arrival. These do not count as "seen live", so a device
  replaying its buffer reports `recovering`, not `live`.
- `timestamp_is_estimated` — the device clock was unsynced, so the row is stored
  under arrival time. The reading is kept (never dropped), but its time is not
  trusted, and the device reports `unsynced`.

`Device.live_status` is therefore driven by what was last *received*, not by
per-row timestamps: `live` | `recovering` | `unsynced` | `offline`.

### Hourly aggregates

`DeviceAggregate` holds one row per device per hour, recomputed from raw
readings — never incremented. Incrementing would double-count a backlog replay
that re-lands an old hour. Single-row writes trigger it via `post_save`; batch
writes call it once per affected hour (`bulk_create` does not fire signals).

`manage.py rebuild_aggregates` recomputes history after a bulk import or a
change to the formula.

## Tech stack

- Django 4.2, Django REST Framework, Django Channels (Daphne)
- PostgreSQL (the deployment target; the ORM queries stay portable enough to
  run the test suite on SQLite)
- Redis Streams for the ingestion buffer
- Mosquitto / paho-mqtt 2.x
- JWT auth (djangorestframework-simplejwt)

## Local setup

```bash
python -m venv .venv
.venv/Scripts/activate          # Windows;  source .venv/bin/activate on Linux/macOS
pip install -r requirements.txt

cp .env.example .env            # then fill in SECRET_KEY and the DB settings

python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Run the ingestion side in two more terminals (both need Redis, the MQTT worker
also needs a broker):

```bash
python manage.py start_mqtt
python manage.py consume_device_queue
```

### With Docker

```bash
cp .env.example .env
# point the app at the compose services:
#   DB_HOST=db  KRISHNA_REDIS_HOST=redis  MQTT_BROKER_HOST=mosquitto
docker compose up --build
```

That brings up the API, both workers, PostgreSQL, Redis and Mosquitto.

### Generating test data

No hardware needed:

```bash
# write a day of readings straight to the database
python manage.py simulate_readings --count 96

# or exercise the full pipeline through the broker
python manage.py simulate_readings --publish --live --delay 5
```

With `--publish`, an unknown serial is auto-provisioned on ingest (owned by
`SYSTEM_USER_EMAIL`), so you can point real firmware at the broker before
registering anything in the portal.

## Connecting a real broker (HiveMQ Cloud)

The portal does not ship with broker credentials — you create them in your own
HiveMQ account, then put them in `.env`.

1. Sign up at <https://console.hivemq.cloud> and create a cluster (the free tier
   allows 100 devices, which is plenty to start).
2. On the cluster's **Overview** page, copy the **Cluster URL** — it looks like
   `abc123def456.s1.eu.hivemq.cloud`. The TLS port is **8883**.
3. Go to **Access Management -> Credentials -> Add**, create a username and
   password, and give it *Publish and Subscribe* permission.
4. Put them in `.env`:

```bash
MQTT_BROKER_HOST=abc123def456.s1.eu.hivemq.cloud
MQTT_BROKER_PORT=8883
MQTT_USERNAME=your-credential-username
MQTT_PASSWORD=your-credential-password
```

TLS switches on automatically for port 8883, verified against the platform
trust store — no certificate file to manage.

5. Verify before touching any hardware:

```bash
python manage.py test_mqtt --publish
```

It prints the resolved configuration (never the password), then reports exactly
which stage failed — a wrong password returns a distinct error from a firewall
block or a permissions problem, which the ingestion worker's logs alone do not
distinguish.

Once it passes, start the ingestion pair:

```bash
python manage.py start_mqtt
python manage.py consume_device_queue
```

### Device / firmware side

Each device connects with the **same cluster URL and port**, its own client id,
and a credential (either the same one or a per-device credential), then
publishes to:

```
device/<SERIAL_NUMBER>/data
```

The serial in the topic becomes the device's identity in the portal. A serial
that has never been seen is auto-registered on first message — owned by
`SYSTEM_USER_EMAIL` until you reassign it in the admin — so hardware can be
commissioned before anyone touches the portal. See the payload format above.

For an ESP32 using PubSubClient, the TLS equivalent is `WiFiClientSecure` with
`setInsecure()` replaced by the HiveMQ root CA in production, port 8883, and
`client.setServer(CLUSTER_URL, 8883)`.

## Running tests

```bash
python manage.py test
```

The suite covers timestamp parsing, payload normalisation, aggregate
recomputation, live-status transitions and the auth flows.

## MQTT payload format

Publish to `device/<serial_number>/data`:

```json
{
  "VG": 231.4,
  "IG": 4.8,
  "VPV": 370.2,
  "IPV": 3.1,
  "power": 1110.7,
  "temp": 34.2,
  "hum": 48.0,
  "PF": 0.98,
  "grid_connected": 1,
  "fault_bitmask": "0x00000000",
  "hw_fault": 0,
  "inverter_id": 3,
  "timestamp": "2026-01-15 10:30:00"
}
```

- `timestamp` is device-local time in `DEVICE_TIMEZONE` (default Asia/Kolkata).
  Send the literal string `"not synced"` when the clock has not synced — the
  reading is still stored, flagged.
- Add a `queued_offline` key (any value) on points replayed from the device's
  offline buffer.
- `inverter_id` is the Modbus slave address (1-247) of the unit that produced
  the reading, for devices polled over a shared RS485 bus. `manage.py
  poll_modbus` stamps it automatically; direct MQTT publishers leave it out and
  it stores as NULL. Aliases: `unit`, `unit_id`, `slave_id`. An address outside
  1-247 is dropped rather than stored, and never costs the reading. Filter with
  `?inverter_id=3` on the readings endpoint.
- Power is taken from the payload when present, otherwise derived as V × I.
- Any key the schema does not model is preserved in `DeviceReading.metrics`, so
  a firmware revision does not need a migration to stop losing data.
- A list of objects in one message is accepted, for devices that batch readings.

## WebSocket

Connect to `ws://<host>/ws/devices/data/` (authenticated sessions only).

Client messages: `{"type": "get_latest_data"}`,
`{"type": "get_historical_data", "hours": 24}`, `{"type": "ping"}`.

Server pushes `latest_data`, `historical_data`, `real_time_update` and `pong`.
Each socket is served its own owner's devices — the broadcast after a batch is
only a nudge to re-read.

## Deployment notes

- Set `DEBUG=False`, a real `SECRET_KEY`, and a concrete `ALLOWED_HOSTS`.
- Set `CORS_ALLOW_ALL_ORIGINS=False` and list the frontend origin in
  `CORS_ALLOWED_ORIGINS`.
- Terminate TLS at a load balancer or Nginx, then set `SECURE_SSL_REDIRECT=True`.
- `CHANNEL_LAYERS` is in-memory, which is correct for a single web process. For
  more than one, install `channels-redis` and point the layer at Redis —
  otherwise a broadcast reaches only the process that made it.
- Lock down Mosquitto before exposing it: `allow_anonymous false` plus a
  password file (see `mosquitto/mosquitto.conf`).

## Frontend

The Next.js dashboard lives in its own repository, **krishna-box-frontend**,
and talks to this API.

```bash
git clone <your-org>/krishna-box-frontend
cd krishna-box-frontend
npm install
cp .env.example .env.local     # defaults to http://localhost:8000/api/
npm run dev
```

Two things this backend must provide for it:

- The frontend's origin has to be in `ALLOWED_HOSTS`, because
  `AllowedHostsOriginValidator` checks the WebSocket handshake's `Origin`
  against it. A mismatch is rejected with a 403 that looks like an auth failure.
- `CORS_ALLOW_ALL_ORIGINS=False` plus `CORS_ALLOWED_ORIGINS` in production.

### WebSocket authentication

The SPA holds a bearer token and never establishes a Django session, so
Channels' stock session-based `AuthMiddlewareStack` would leave every socket
anonymous. `krishna_box_backend/ws_auth.py` adds a JWT layer that reads the
token from the query string:

```
ws://host/ws/devices/data/?token=<access token>
```

The query string is the only option — browsers cannot set headers on a
WebSocket handshake. It does mean the token can reach server access logs, which
is why access tokens should stay short-lived.

See [API.md](API.md) for the endpoint reference.
