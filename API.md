# API Reference

Base URL: `http://<host>/`

All endpoints except the ones marked **public** require
`Authorization: Bearer <access token>`.

Auth responses use an envelope (`success`, `status`, and `data` or `message`);
the device endpoints are plain DRF resources.

---

## Authentication — `/api/auth/`

| Method | Path | Auth | Purpose |
|--------|------|------|---------|
| POST | `signin/` | public | Exchange credentials for JWTs |
| POST | `signup/` | public | Self-register (Viewer role only), sends an OTP |
| POST | `verify-otp/` | public | Verify the OTP, marks the user verified, returns JWTs |
| POST | `send-otp/` | public | Re-send an OTP |
| POST | `reset-password/` | public | Email a password-reset link |
| POST | `confirm-reset-password/` | public | Set a new password from a reset link |
| POST | `change-password/` | yes | Change the password with the current one |
| GET | `me/` | yes | Current user |
| GET | `fetch-user/?role=` | yes | List users, optionally filtered by role |

Token lifecycle: `POST /api/token/refresh/` and `POST /api/token/verify/`.

### POST `/api/auth/signup/`

```json
{
  "email": "user@ornatesolar.com",
  "first_name": "Asha",
  "last_name": "Rao",
  "password": "a-strong-passphrase",
  "department": "Operations",
  "contact_number": "9876543210"
}
```

Only domains in `ALLOWED_EMAIL_DOMAINS` are accepted, and only the `Viewer`
role can be self-registered — a request naming any other role is rejected with
403. Privileged accounts are created by an admin.

### POST `/api/auth/signin/`

```json
{ "email": "user@ornatesolar.com", "password": "a-strong-passphrase" }
```

```json
{
  "success": true,
  "status": 200,
  "data": {
    "user": { "id": 1, "email": "...", "name": "Asha Rao", "role": "Viewer" },
    "tokens": { "access": "...", "refresh": "..." },
    "user_role": "Viewer",
    "is_verified": true
  }
}
```

An unknown email and a wrong password return the identical 401 — the endpoint
deliberately does not confirm whether an account exists. An unverified account
gets 403 with `is_verified: false`.

---

## Manufacturers — `/api/devices/manufacturers/`

Standard CRUD. Filter on `country`, `company_name`; search
`company_name`, `company_alias`, `gst_number`.

---

## Devices — `/api/devices/devices/`

Standard CRUD, scoped to the authenticated owner. Filter on `city`, `state`,
`country`, `manufacturer`, `device_type`; search `name`, `serial_number`,
`city`; order by `name`, `installation_date`, `created_at`.

Hidden devices (`is_hidden=true`) drop out of the list only — a direct detail
lookup still works.

Each device carries a computed `status` (`live` | `recovering` | `unsynced` |
`offline`), `is_online`, and `last_seen`.

### Extra endpoints

| Method | Path | Purpose |
|--------|------|---------|
| GET | `devices/overview/` | Every dashboard KPI in one request |
| GET | `devices/generation/?range=24h` | Time-bucketed generation series |
| GET | `devices/<id>/status/` | Live status for one device |
| GET | `devices/latest_telemetry/` | Newest live reading for every owned device, keyed by device id |
| GET | `devices/faults/?limit=300` | Current faults plus fault history |
| GET | `devices/<id>/hourly_energy/?measurement_time=` | Energy for one hour |
| GET | `devices/<id>/weekly_energy/?start_date=` | Energy for a 7-day window |
| GET | `devices/<id>/monthly_energy/?year=&month=` | Energy for a calendar month |
| GET | `devices/<id>/yearly_energy/?year=` | Energy for a year |
| GET | `devices/<id>/all_weekly_totals/` | Every week, grouped |
| GET | `devices/<id>/all_yearly_totals/` | Every year, grouped |

`latest_telemetry` replaces one-request-per-device polling: it returns
`{"7": {...}, "12": {...}}` in a single query. A device with no live reading is
simply absent.

`faults` returns `{"live": [...], "history": [...], "history_truncated": bool}`.
A reading counts as faulted when `hw_fault` is set or its `fault_bitmask` is
non-zero.

### GET `devices/overview/`

The dashboard KPI row. Without it the client fans out to four endpoints on every
poll and reduces them itself, computing the same totals differently in each
place that needs them.

```json
{
  "devices_total": 3,
  "devices_online": 3,
  "devices_offline": 0,
  "active_faults": 0,
  "live_power_w": 7291.92,
  "avg_temperature_c": 35.22,
  "today_energy_kwh": 32.125,
  "lifetime_energy_kwh": 62.62,
  "total_capacity_w": 15500.0,
  "generated_at": "2026-09-08T06:43:17Z"
}
```

Hidden devices and other users' devices are excluded. `live_power_w` and
`avg_temperature_c` count only devices currently reporting — a device that went
offline must not keep contributing its last-known power to the fleet total.
`today_energy_kwh` is measured from local midnight in the project timezone, not
UTC.

### GET `devices/generation/?range=24h&device=<id>`

Time-bucketed series for the generation chart. Bucket size follows the range, so
the chart gets a readable number of points instead of every raw reading:

| Range | Source | Bucket | Fields |
|---|---|---|---|
| ≤ 6h | raw readings | `minute` | `power_w`, `samples` |
| > 6h to 2d | hourly aggregates | `hour` | `energy_kwh`, `power_w` |
| > 2d | hourly aggregates | `day` | `energy_kwh`, `power_w` |

```json
{
  "range": "24h",
  "bucket": "hour",
  "points": [{ "time": "2026-09-07T12:00:00+05:30", "energy_kwh": 6.938, "power_w": 2312.48 }]
}
```

Omit `device` for the fleet total. A malformed `range` returns 400.

---

## Readings — `/api/devices/readings/`

Raw telemetry. Filter on:

- `device`
- `grid_connected`, `hw_fault`, `queued_offline`
- `timestamp__gte`, `timestamp__lte`

Order by `timestamp`, `id` or `created_at` (default `-timestamp`).

`?ordering=-id` returns the most recently **received** readings regardless of
reading time — that is how freshly replayed backlog surfaces, which a timestamp
window would hide.

`?page_size=` is client-tunable up to 5000.

### Time-window shortcuts

Shared across readings and aggregates:

- `?range=24h` — rolling window; units `h`, `d`, `w`, `m`, `y`
- `?date=2026-01-15` — one calendar day
- `?start=<iso>&end=<iso>` — explicit bounds

`range` wins if several are sent together.

### Response fields

Alongside the stored columns, each reading includes derived `dc_power`
(`dc_voltage × dc_current`) and `delta` (`power − dc_power`), plus `metrics`,
which holds any payload keys the schema does not model.

---

## Aggregates — `/api/devices/aggregates/`

Read-only hourly rollups. Filter on `device`, order by `measurement_time`
(default chronological), and the same time-window shortcuts apply.

| Method | Path | Purpose |
|--------|------|---------|
| GET | `aggregates/analytics/?hours=24&aggregation=hourly` | Series + summary; `aggregation` is `raw`, `hourly` or `daily`, optional `serial_number=` |
| GET | `aggregates/user-total/` | Grand total across every owned device |
| GET | `aggregates/user-summary/` | Per-device totals with live status |

---

## Activations — `/api/devices/activations/`

CRUD over the audit trail of who activated which device. Scoped to the
authenticated user; filter on `device`.

---

## Operational — `/api/devices/`

| Method | Path | Purpose |
|--------|------|---------|
| POST | `mqtt/publish/` | Publish a message (`topic`, `message`) |
| GET | `mqtt/health/` | Broker connection, last message time, queue depth |
| GET | `health/db/` | Database connectivity |
| GET | `/` | **public** — service liveness probe |

`mqtt/publish/` returns 503 when the API process holds no broker connection.
Note that in the split deployment the broker connection lives in the `mqtt`
worker, so this endpoint is useful mainly in a single-process setup.

---

## WebSocket — `ws://<host>/ws/devices/data/?token=<access token>`

Authenticated connections only; an anonymous socket is closed with code 4401.

The JWT goes in the query string because browsers cannot set headers on a
WebSocket handshake. The handshake also passes through
`AllowedHostsOriginValidator`, so the page's origin must be in the backend's
`ALLOWED_HOSTS` — a mismatch is refused with a 403 during the handshake, which
looks like an auth failure but is not one.

Send:

```json
{"type": "get_latest_data"}
{"type": "get_historical_data", "hours": 24}
{"type": "ping"}
```

Receive `latest_data`, `historical_data`, `real_time_update`, `pong`, `error`.
`real_time_update` is pushed after each ingestion batch, carrying that socket's
own devices.
