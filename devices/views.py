"""REST API for manufacturers, devices, telemetry and hourly aggregates.

Every queryset is scoped to `request.user` — ownership is enforced in
get_queryset, not in the serializer, so there is no path (list, detail, filter,
action) that can reach another user's device.
"""

import re
from datetime import datetime, timedelta

from django.conf import settings
from django.db import connection
from django.db.models import Avg, Count, Max, Min, OuterRef, Q, Subquery, Sum
from django.db.models.expressions import RawSQL
from django.db.models.functions import (
    TruncDay,
    TruncHour,
    TruncMinute,
    TruncMonth,
    TruncYear,
)
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from .models import Activation, Device, DeviceAggregate, DeviceReading, Manufacturer
from .solar import is_night_fault
from .mqtt_client import get_last_message_timestamp, mqtt_client
from .queue_client import queue_depth
from .serializers import (
    ActivationSerializer,
    DeviceAggregateSerializer,
    DeviceReadingSerializer,
    DeviceSerializer,
    ManufacturerSerializer,
)

# Fault-mask values that mean "no fault". Firmware sends "0x00000000"; older
# rows may hold "0" or "0x0". Anything else is a real mask.
_ZERO_MASKS = {"", "0", "0x0", "0x00", "0x0000", "0x00000000", "0X00000000"}


def _mask_to_int(raw) -> int:
    """Parse a fault bitmask (hex string like '0x1F', or an int) to an int.
    Returns 0 for None/unparseable — treated as no fault."""
    if raw is None:
        return 0
    if isinstance(raw, int):
        return raw
    text = str(raw).strip()
    if not text:
        return 0
    try:
        return int(text, 16) if text.lower().startswith("0x") else int(text)
    except (TypeError, ValueError):
        try:
            return int(text, 16)
        except (TypeError, ValueError):
            return 0


def _is_faulted(reading) -> bool:
    """A reading is a fault event if the hardware flag is set OR its bitmask is
    non-zero - unless it is a night-time zero-generation fault, which is hidden
    everywhere faults are shown (see solar.is_night_fault)."""
    faulted = bool(getattr(reading, "hw_fault", False)) or _mask_to_int(
        getattr(reading, "fault_bitmask", None)
    ) > 0
    return faulted and not is_night_fault(reading)


def unit_offline_window():
    """Start of the window an inverter must have produced power in to count as
    online. Same 20 minutes as the portal's "no data" rule."""
    minutes = getattr(settings, "UNIT_OFFLINE_AFTER_MINUTES", 20)
    return timezone.now() - timedelta(minutes=minutes)


def generating_units(device_ids, since):
    """{(device_id, inverter_id)} of units that reported power > 0 since `since`.

    An inverter that keeps talking but produces nothing - SolarEdge sends
    empty/zero power every 15 min all night - is not "online" in any sense an
    operator cares about. Online = fresh data AND some generation in the last
    20 minutes; 20 minutes of only zeros reads as offline.
    """
    rows = (
        DeviceReading.objects.filter(
            device_id__in=list(device_ids), timestamp__gte=since,
            power__gt=0, queued_offline=False,
        )
        .order_by()
        .values_list("device_id", "inverter_id")
        .distinct()
    )
    return set(rows)


def unit_is_online(latest, generating, since) -> bool:
    return (
        latest is not None
        and not latest.queued_offline
        and latest.timestamp >= since
        and (latest.device_id, latest.inverter_id) in generating
    )


def latest_readings_for(device_ids):
    """Newest LIVE reading per device, as {device_id: DeviceReading}.

    Two queries, and portable: PostgreSQL's DISTINCT ON would do it in one, but
    tying the dashboard's two busiest endpoints to a single backend is not worth
    saving a query — this also keeps them runnable under SQLite in tests.

    Backlog rows are excluded: they carry old reading times and would present a
    replayed point as the device's current state.
    """
    if not device_ids:
        return {}

    newest = (
        DeviceReading.objects.filter(device=OuterRef("pk"), queued_offline=False)
        .order_by("-timestamp")
        .values("id")[:1]
    )
    reading_ids = [
        row["latest_reading_id"]
        for row in Device.objects.filter(id__in=device_ids)
        .annotate(latest_reading_id=Subquery(newest))
        .values("latest_reading_id")
        if row["latest_reading_id"] is not None
    ]
    if not reading_ids:
        return {}

    return {
        reading.device_id: reading
        for reading in DeviceReading.objects.filter(id__in=reading_ids).select_related("device")
    }


def apply_time_filters(qs, query_params, field="timestamp"):
    """Shared `?range=` / `?date=` / `?start=&end=` handling for history
    endpoints, so a frontend can pass whichever fits the view without any of
    them silently no-opping.

    range: "<n><unit>", unit in h/d/w/m/y. Months and years are approximated as
    30 and 365 days — fine for a dashboard window, not for billing-grade math.
    """
    range_param = query_params.get("range")
    if range_param:
        match = re.fullmatch(r"(\d+)([hdwmy])", range_param.strip().lower())
        if match:
            n, unit = int(match.group(1)), match.group(2)
            if unit == "h":
                cutoff = timezone.now() - timedelta(hours=n)
            else:
                days_per_unit = {"d": 1, "w": 7, "m": 30, "y": 365}[unit]
                cutoff = timezone.now() - timedelta(days=n * days_per_unit)
            # A rolling window supersedes date/start/end if they arrive together.
            return qs.filter(**{f"{field}__gte": cutoff})

    date_param = query_params.get("date")
    if date_param:
        day = parse_date(date_param)
        if day:
            day_start = timezone.make_aware(datetime.combine(day, datetime.min.time()))
            day_end = timezone.make_aware(datetime.combine(day, datetime.max.time()))
            return qs.filter(**{f"{field}__gte": day_start, f"{field}__lte": day_end})

    start = query_params.get("start")
    end = query_params.get("end")
    if start:
        start_dt = parse_datetime(start)
        if start_dt:
            qs = qs.filter(**{f"{field}__gte": start_dt})
    if end:
        end_dt = parse_datetime(end)
        if end_dt:
            qs = qs.filter(**{f"{field}__lte": end_dt})
    return qs


CHART_INTERVAL_MAX_MINUTES = 60


def parse_interval(query_params):
    """`?interval=15` -> 15 (minutes); absent or invalid -> None (no thinning)."""
    raw = (query_params.get("interval") or "").strip()
    if not raw.isdigit():
        return None
    minutes = int(raw)
    return minutes if 1 < minutes <= CHART_INTERVAL_MAX_MINUTES else None


def thin_to_interval(qs, minutes, unit_field="inverter_id", field="timestamp"):
    """Keep ONE reading per unit per `minutes`-long clock slot - the first in it.

    The logger reported every minute from 2 Dec to 4 Dec ~15:40 and every 15
    minutes since. Charts ask for ?interval=15 so the old stretch draws at the
    same density as the new one. Nothing is deleted: the 1-minute rows stay in
    the table, and any caller that omits ?interval (exports, the API, the
    Excel sheets) still gets every row.

    Slots are aligned to the local clock (:00/:15/:30/:45 IST) via date_bin,
    so a 15-minute reading at :01/:16/:31/:46 always sits alone in its slot
    and passes through unchanged. Postgres DISTINCT ON picks the earliest row
    per (device, unit, slot).
    """
    if not minutes:
        return qs
    # Written as SQL because the ORM cannot DISTINCT ON a computed slot inside
    # an __in subquery. Identifiers come from the model, never from the
    # request; the interval and the inner query's values are bound parameters.
    inner_sql, inner_params = qs.order_by().values("pk").query.sql_with_params()
    table = qs.model._meta.db_table
    slot = f"date_bin(%s::interval, t.{field}, TIMESTAMPTZ '2000-01-01 00:00:00+05:30')"
    keep = RawSQL(
        f"SELECT DISTINCT ON (t.device_id, t.{unit_field}, {slot}) t.id "
        f"FROM {table} t WHERE t.id IN ({inner_sql}) "
        f"ORDER BY t.device_id, t.{unit_field}, {slot}, t.{field}",
        (f"{minutes} minutes", *inner_params, f"{minutes} minutes"),
    )
    return qs.filter(pk__in=keep)


def _command_dict(command):
    return {
        "id": command.id,
        "device": command.device_id,
        "unit_id": command.unit_id,
        "cmd": command.cmd,
        "msgid": command.msgid,
        "topic": command.topic,
        "status": command.status,
        "publish_error": command.publish_error or None,
        "response": command.response,
        "responded_at": command.responded_at,
        "created_at": command.created_at,
        "requested_by": getattr(command.requested_by, "email", None),
    }


class ReadingsPagination(PageNumberPagination):
    """Client-tunable page size for the history feeds.

    Default stays at the global PAGE_SIZE so existing callers see no change; a
    detail page pulling a device's full history passes ?page_size=5000 instead
    of crawling 50+ sequential pages. max_page_size caps abuse.
    """

    page_size = 100
    page_size_query_param = "page_size"
    max_page_size = 5000


class ManufacturerViewSet(viewsets.ModelViewSet):
    queryset = Manufacturer.objects.all()
    serializer_class = ManufacturerSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ["country", "company_name"]
    search_fields = ["company_name", "company_alias", "gst_number"]
    ordering_fields = ["company_name", "created_at"]


class DeviceViewSet(viewsets.ModelViewSet):
    serializer_class = DeviceSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ["city", "state", "country", "manufacturer", "device_type"]
    search_fields = ["name", "serial_number", "city"]
    ordering_fields = ["name", "installation_date", "created_at"]

    def get_queryset(self):
        # Annotate last_seen_at (newest LIVE, non-backlog reading) with one
        # correlated subquery across the whole list, rather than one query per
        # device — see Device.last_seen_at, which reads this when present.
        latest_live = DeviceReading.objects.filter(
            device=OuterRef("pk"), queued_offline=False
        ).order_by("-timestamp")

        qs = (
            Device.objects.select_related("manufacturer")
            .filter(user=self.request.user)
            .annotate(_last_seen_at_annotated=Subquery(latest_live.values("timestamp")[:1]))
        )
        # Hidden devices drop out of the LIST view only — a direct detail lookup
        # still works. This is visibility, not access control.
        if self.action == "list":
            qs = qs.filter(is_hidden=False)
        return qs

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    # Named live_status rather than `status` so the method does not shadow the
    # imported DRF `status` module inside this class body. url_path keeps the
    # endpoint at /devices/<id>/status/.
    @action(detail=True, methods=["get"], url_path="status")
    def live_status(self, request, pk=None):
        device = self.get_object()
        return Response(
            {
                "serial_number": device.serial_number,
                "status": device.live_status,
                "is_online": device.is_online,
                "last_seen": device.last_seen_at,
                "last_ingest_at": device.last_ingest_at,
            }
        )

    @action(detail=False, methods=["get"])
    def latest_telemetry(self, request):
        """Newest LIVE reading for every device the user owns, in one query.

        Replaces a frontend firing one request per device on each poll. Keyed by
        device id so the client does a lookup rather than matching a list. A
        device with no live reading is simply absent.
        """
        device_ids = list(
            Device.objects.filter(user=request.user, is_hidden=False).values_list("id", flat=True)
        )
        latest_by_device = latest_readings_for(device_ids)

        serialized = DeviceReadingSerializer(
            latest_by_device.values(), many=True, context={"request": request}
        ).data
        return Response({str(row["device"]): row for row in serialized})

    @action(detail=False, methods=["get"], url_path="fleet-summary")
    def fleet_summary(self, request):
        """Per-datalogger rollup for the device LIST, keyed by device id.

        latest_telemetry/ returns the newest reading for a device, which on a
        gateway is whichever of its inverters reported last — so the fleet table
        was showing one 201 kW inverter as the whole 1.65 MW site, and its
        temperature as the site temperature. This gives the list the same
        sum-vs-average treatment site-summary/ already gives the detail page.

        Power is SUMMED across units; temperature and voltage are AVERAGED.
        Energy comes from each unit's latest row, never summed across history —
        `et` is a cumulative counter, so adding every row would multiply it by
        the reading count.
        """
        device_ids = list(
            Device.objects.filter(user=request.user, is_hidden=False).values_list("id", flat=True)
        )
        if not device_ids:
            return Response({})

        # One row per (device, inverter) with that unit's newest reading time.
        # .order_by() clears DeviceReading.Meta.ordering, which would otherwise
        # be appended to the GROUP BY and split each unit across its readings.
        pairs = (
            DeviceReading.objects.filter(device_id__in=device_ids)
            .order_by()
            .values("device_id", "inverter_id")
            .annotate(latest=Max("timestamp"))
        )
        pairs = list(pairs)
        if not pairs:
            return Response({})

        match = Q()
        for p in pairs:
            match |= Q(
                device_id=p["device_id"],
                inverter_id=p["inverter_id"],
                timestamp=p["latest"],
            )
        rows = DeviceReading.objects.filter(match).select_related("device")

        since = unit_offline_window()
        generating = generating_units(device_ids, since)

        acc = {}
        for r in rows:
            d = acc.setdefault(
                r.device_id,
                {"unit_count": 0, "units_online": 0, "units_faulted": 0,
                 "power": None, "today_energy_kwh": None,
                 "_temp": [], "_volt": [], "last_seen": None},
            )
            d["unit_count"] += 1
            if unit_is_online(r, generating, since):
                d["units_online"] += 1
            if _is_faulted(r):
                d["units_faulted"] += 1
            if r.power is not None:
                d["power"] = (d["power"] or 0) + r.power
            if r.today_energy_kwh is not None:
                d["today_energy_kwh"] = (d["today_energy_kwh"] or 0) + r.today_energy_kwh
            if r.internal_temperature is not None:
                d["_temp"].append(r.internal_temperature)
            elif r.temperature is not None:
                d["_temp"].append(r.temperature)
            if r.voltage is not None:
                d["_volt"].append(float(r.voltage))
            if d["last_seen"] is None or r.timestamp > d["last_seen"]:
                d["last_seen"] = r.timestamp

        out = {}
        for device_id, d in acc.items():
            temps, volts = d.pop("_temp"), d.pop("_volt")
            d["temperature"] = (sum(temps) / len(temps)) if temps else None
            d["voltage"] = (sum(volts) / len(volts)) if volts else None
            out[str(device_id)] = d
        return Response(out)

    @action(detail=False, methods=["get"])
    def overview(self, request):
        """Everything the dashboard's KPI row needs, in one request.

        The alternative is the client fanning out to devices/, latest_telemetry/,
        faults/ and aggregates/ and reducing them itself — four round-trips on
        every poll, with the totals computed differently in each place that
        needs them.
        """
        devices = list(self.get_queryset().filter(is_hidden=False))
        device_ids = [device.id for device in devices]

        latest_by_device = latest_readings_for(device_ids)

        online = sum(1 for device in devices if device.live_status == "live")
        faulted = sum(1 for row in latest_by_device.values() if _is_faulted(row))

        # Live power and temperature only count devices currently reporting —
        # averaging in a dead device's last-known reading would overstate both.
        live_rows = [
            row
            for device in devices
            if device.live_status == "live" and (row := latest_by_device.get(device.id))
        ]
        live_power = sum(float(row.power) for row in live_rows)
        temps = [row.temperature for row in live_rows if row.temperature is not None]

        # "Today" in the project timezone, not UTC — a dashboard read at 02:00
        # IST must not still be showing yesterday's total.
        day_start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
        today_energy = (
            DeviceAggregate.objects.filter(
                device_id__in=device_ids, measurement_time__gte=day_start
            ).aggregate(total=Sum("energy_generated"))["total"]
            or 0
        )
        lifetime_energy = (
            DeviceAggregate.objects.filter(device_id__in=device_ids).aggregate(
                total=Sum("energy_generated")
            )["total"]
            or 0
        )

        # Full state breakdown, not just online/offline — "recovering" and
        # "unsynced" are actionable states the binary split would hide.
        breakdown = {"live": 0, "recovering": 0, "unsynced": 0, "offline": 0}
        for device in devices:
            breakdown[device.live_status] = breakdown.get(device.live_status, 0) + 1

        # Standard grid-displacement equivalents. Factors are settings so a
        # different grid region can be configured without a code change.
        co2_factor = float(getattr(settings, "CO2_KG_PER_KWH", 0.71))
        coal_factor = float(getattr(settings, "COAL_KG_PER_KWH", 0.4))
        tree_factor = float(getattr(settings, "KWH_PER_TREE_YEAR", 21.77))
        lifetime = float(lifetime_energy)

        return Response(
            {
                "devices_total": len(devices),
                "devices_online": online,
                "devices_offline": len(devices) - online,
                "status_breakdown": breakdown,
                "co2_avoided_kg": round(lifetime * co2_factor, 2),
                "coal_saved_kg": round(lifetime * coal_factor, 2),
                "trees_equivalent": round(lifetime / tree_factor, 1) if tree_factor else 0,
                "active_faults": faulted,
                "live_power_w": round(live_power, 2),
                "avg_temperature_c": round(sum(temps) / len(temps), 2) if temps else None,
                "today_energy_kwh": float(today_energy),
                "lifetime_energy_kwh": float(lifetime_energy),
                "total_capacity_w": float(sum(device.capacity or 0 for device in devices)),
                "generated_at": timezone.now(),
            }
        )

    @action(detail=False, methods=["get"])
    def generation(self, request):
        """Time-bucketed power series for the dashboard chart.

        `?range=` picks the window (1h/24h/3d/7d/30d) and the bucket size follows
        from it. `?device=` narrows to one datalogger; otherwise this is the
        fleet total. `?inverter_id=` isolates one unit behind a gateway.

        TWO THINGS HERE ARE EASY TO GET WRONG.

        1. POWER ACROSS UNITS IS A SUM, NOT AN AVERAGE. A datalogger fronts up
           to 32 inverters, so a bucket holds one row per unit per sample. A
           flat Avg("power") reported 236 kW for a site producing 1893 kW -
           exactly one inverter's worth, and plausible enough to go unnoticed.
           The rollup is therefore two-level: average each UNIT's samples
           within the bucket (two 30s readings describe the same machine, so
           averaging them is right), then SUM those per-unit values across
           units and devices.

        2. RESOLUTION IS ABOUT THE SHAPE OF THE CURVE. A short window on hourly
           rollups draws only a few points, so real behaviour becomes a
           straight line between dots. Keep observed readings through three
           days; longer windows use daily aggregates to keep the response
           compact.
        """
        range_param = (request.query_params.get("range") or "24h").strip().lower()
        device_id = request.query_params.get("device")
        inverter_id = request.query_params.get("inverter_id")

        match = re.fullmatch(r"(\d+)([hdwmy])", range_param)
        if not match:
            return Response(
                {"error": "range must look like 1h, 24h, 3d, 7d or 30d"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        amount, unit = int(match.group(1)), match.group(2)

        if unit == "h":
            window = timedelta(hours=amount)
        else:
            window = timedelta(days=amount * {"d": 1, "w": 7, "m": 30, "y": 365}[unit])

        start = timezone.now() - window
        if unit != "h":
            # Day-based ranges cover whole local days: today plus the previous
            # N-1 days, from midnight. Counting back from "now" started the
            # window mid-afternoon, so the oldest day was cut in half (and its
            # daily bar under-counted) even though every reading was stored.
            first_day = timezone.localdate() - (window - timedelta(days=1))
            start = timezone.make_aware(
                datetime.combine(first_day, datetime.min.time())
            )

        def rollup(rows, energy_key=None):
            """Sum per-unit values into one series point per bucket.

            `rows` arrives grouped by (bucket, device, inverter) so each row
            describes ONE machine. Summing them per bucket is what turns eight
            inverters into a site total instead of an eight-way average.
            """
            by_bucket = {}
            for row in rows:
                slot = by_bucket.setdefault(
                    row["bucket"], {"power": 0.0, "energy": 0.0, "units": 0, "samples": 0}
                )
                slot["power"] += float(row["power"] or 0)
                if energy_key:
                    slot["energy"] += float(row[energy_key] or 0)
                slot["units"] += 1
                slot["samples"] += row.get("samples") or 0
            return by_bucket

        # Up to three days, plot only observed readings, grouped into their
        # actual minute buckets. Do not fabricate samples between reports.
        # `?detail=readings` (the device page's 1 Week tab) extends that to a
        # week, so the curve and its MF gaps show instead of daily bars.
        raw_limit = timedelta(days=3)
        if request.query_params.get("detail") == "readings":
            raw_limit = timedelta(days=7)
        if window <= raw_limit:
            qs = DeviceReading.objects.filter(
                device__user=request.user, device__is_hidden=False, timestamp__gte=start
            )
            if device_id:
                qs = qs.filter(device_id=device_id)
            if inverter_id:
                qs = qs.filter(inverter_id=inverter_id)
            # ?interval=15: one reading per 15 min, so the 1-minute days
            # (2-4 Dec) draw like the 15-minute ones. No rows are removed.
            qs = thin_to_interval(qs, parse_interval(request.query_params))

            rows = (
                qs.annotate(bucket=TruncMinute("timestamp"))
                .values("bucket", "device_id", "inverter_id")
                .annotate(power=Avg("power"), samples=Count("id"))
                .order_by()
            )
            by_bucket = rollup(rows)
            points = [
                {
                    "time": bucket,
                    "power_w": slot["power"],
                    "units": slot["units"],
                    "samples": slot["samples"],
                }
                for bucket, slot in sorted(by_bucket.items())
            ]
            return Response({"range": range_param, "bucket": "minute", "points": points})

        qs = DeviceAggregate.objects.filter(
            device__user=request.user, device__is_hidden=False, measurement_time__gte=start
        )
        if device_id:
            qs = qs.filter(device_id=device_id)
        if inverter_id:
            qs = qs.filter(inverter_id=inverter_id)

        # The raw-reading branch covers the first three days. Longer windows
        # use daily totals to keep the chart readable.
        by_day = window > timedelta(days=3)
        truncate = TruncDay if by_day else TruncHour
        rows = (
            qs.annotate(bucket=truncate("measurement_time"))
            .values("bucket", "device_id", "inverter_id")
            # Avg over the bucket's hours for power (a rate), Sum for energy (an
            # amount). Using Sum for power would multiply a site by its hours.
            .annotate(power=Avg("avg_power"), energy=Sum("energy_generated"))
            .order_by()
        )
        by_bucket = rollup(rows, energy_key="energy")
        points = [
            {
                "time": bucket,
                "energy_kwh": slot["energy"],
                "power_w": slot["power"],
                "units": slot["units"],
            }
            for bucket, slot in sorted(by_bucket.items())
        ]
        return Response(
            {"range": range_param, "bucket": "day" if by_day else "hour", "points": points}
        )

    @action(detail=False, methods=["get"])
    def energy_summary(self, request):
        """Energy totals bucketed by day, month or year — the bar chart behind
        the dashboard's Day/Month/Year tabs.

        Aggregating server-side keeps the client from pulling thousands of
        hourly rows just to sum them, and means every view of "this month's
        total" is computed the same way.
        """
        period = (request.query_params.get("period") or "day").strip().lower()
        device_id = request.query_params.get("device")

        windows = {
            "day": (TruncDay, timedelta(days=30)),
            "month": (TruncMonth, timedelta(days=365)),
            "year": (TruncYear, timedelta(days=365 * 6)),
        }
        if period not in windows:
            return Response(
                {"error": "period must be day, month or year"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        truncate, window = windows[period]
        inverter_id = request.query_params.get("inverter_id")

        qs = DeviceAggregate.objects.filter(
            device__user=request.user,
            device__is_hidden=False,
            measurement_time__gte=timezone.now() - window,
        )
        if device_id:
            qs = qs.filter(device_id=device_id)
        if inverter_id and inverter_id.isdigit():
            qs = qs.filter(inverter_id=int(inverter_id))

        buckets = (
            qs.annotate(bucket=truncate("measurement_time"))
            .values("bucket")
            .annotate(energy=Sum("energy_generated"), peak_power=Max("avg_power"))
            .order_by("bucket")
        )
        points = [
            {
                "time": row["bucket"],
                "energy_kwh": float(row["energy"] or 0),
                "peak_power_w": float(row["peak_power"] or 0),
            }
            for row in buckets
        ]
        total = sum(point["energy_kwh"] for point in points)
        return Response({"period": period, "total_energy_kwh": round(total, 3), "points": points})

    @action(detail=False, methods=["get"])
    def comparison(self, request):
        """One series per device over the same buckets, for the multi-device
        comparison chart.

        Returned as {"buckets": [...], "series": [{device, name, values}]} —
        aligned on a shared bucket list so the client can plot it directly
        instead of merging N separate responses and guessing at gaps.
        """
        range_param = (request.query_params.get("range") or "7d").strip().lower()
        match = re.fullmatch(r"(\d+)([hdwmy])", range_param)
        if not match:
            return Response(
                {"error": "range must look like 24h, 3d, 7d or 30d"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        amount, unit = int(match.group(1)), match.group(2)
        if unit == "h":
            window = timedelta(hours=amount)
        else:
            window = timedelta(days=amount * {"d": 1, "w": 7, "m": 30, "y": 365}[unit])

        by_day = window > timedelta(days=2)
        truncate = TruncDay if by_day else TruncHour
        start = timezone.now() - window

        rows = (
            DeviceAggregate.objects.filter(
                device__user=request.user,
                device__is_hidden=False,
                measurement_time__gte=start,
            )
            .annotate(bucket=truncate("measurement_time"))
            .values("bucket", "device_id", "device__name")
            .annotate(energy=Sum("energy_generated"))
            .order_by("bucket")
        )

        buckets = sorted({row["bucket"] for row in rows})
        bucket_index = {bucket: position for position, bucket in enumerate(buckets)}

        series = {}
        for row in rows:
            entry = series.setdefault(
                row["device_id"],
                {
                    "device": row["device_id"],
                    "name": row["device__name"],
                    # None, not 0, for a bucket with no data — a device that was
                    # offline did not generate zero, it reported nothing.
                    "values": [None] * len(buckets),
                },
            )
            entry["values"][bucket_index[row["bucket"]]] = float(row["energy"] or 0)

        return Response(
            {
                "range": range_param,
                "bucket": "day" if by_day else "hour",
                "buckets": buckets,
                "series": sorted(series.values(), key=lambda item: item["name"]),
            }
        )

    @action(detail=False, methods=["get"])
    def faults(self, request):
        """Fault log for the user's devices.

        `live` — devices whose latest reading is currently faulted.
        `history` — past fault events, newest first. `?limit=` caps it
        (default 300, max 2000).
        """
        try:
            limit = int(request.query_params.get("limit", 300))
        except (TypeError, ValueError):
            limit = 300
        limit = max(1, min(limit, 2000))

        devices = list(
            Device.objects.filter(user=request.user, is_hidden=False).select_related("manufacturer")
        )
        by_id = {device.id: device for device in devices}
        if not by_id:
            return Response({"live": [], "history": [], "history_truncated": False})

        def _row(reading, device):
            mask_int = _mask_to_int(reading.fault_bitmask)
            return {
                "device_id": device.id,
                "device_name": device.name,
                "serial_number": device.serial_number,
                "timestamp": reading.timestamp,
                "fault_bitmask": reading.fault_bitmask,
                "fault_value": mask_int,
                "fault_hex": "0x{:08X}".format(mask_int),
                "hw_fault": bool(reading.hw_fault),
            }

        live = []
        for device in devices:
            latest = device.readings.first()  # Meta ordering is -timestamp
            if latest and _is_faulted(latest):
                row = _row(latest, device)
                row["status"] = device.live_status
                live.append(row)
        live.sort(key=lambda r: r["timestamp"], reverse=True)

        # Narrow in SQL, then confirm in Python — masks are stored as hex
        # strings, so a precise "> 0" test is not expressible in the query.
        candidates = (
            DeviceReading.objects.filter(device_id__in=by_id.keys())
            .filter(Q(hw_fault=True) | ~Q(fault_bitmask__in=list(_ZERO_MASKS)))
            .order_by("-timestamp")
            .select_related("device")
            # Night faults are skipped below, so a fixed slice could run out
            # before `limit` visible rows; stream instead, capped for safety.
            [: limit * 20]
            .iterator(chunk_size=500)
        )
        history = []
        for reading in candidates:
            if not _is_faulted(reading):
                continue
            history.append(_row(reading, by_id[reading.device_id]))
            if len(history) >= limit:
                break

        return Response(
            {
                "live": live,
                "history": history,
                "history_truncated": len(history) >= limit,
            }
        )

    @action(detail=True, methods=["get"])
    def units(self, request, pk=None):
        """Every inverter behind one datalogger, with its latest reading.

        A datalogger is a gateway, not a single machine: one carries up to 247
        Modbus slaves and the portal was showing whichever reported last as if
        it were the whole site. This is the list the UI's per-logger dropdown
        expands into, and each row drills through to that unit alone via
        ?device=<pk>&inverter_id=<n> on the readings endpoint.

        Units come from two places, unioned: those announced on the retained
        inverter-status topic (InverterUnit, which also carries spm/tz_off/
        nameplate), and any that have actually sent telemetry. A unit that
        reports without ever announcing itself still appears — it is producing
        data, so hiding it until a status message arrives would be worse.
        """
        device = self.get_object()

        units = {
            u.unit_id: {
                "unit_id": u.unit_id,
                "state": u.state or None,
                "state_reason": u.state_reason or None,
                "serial_number": u.serial_number or None,
                "rated_kw": u.rated_kw,
                "rated_v": u.rated_v,
                "n_mppt": u.n_mppt,
                "n_str": u.n_str,
                "spm": u.spm,
                "tz_off": u.tz_off,
                "logger_slot": u.bus_id if u.bus_id is not None else u.unit_id,
                "name": u.name or None,
                "configured": True,
            }
            for u in device.units.all()
        }

        # .order_by() FIRST: DeviceReading.Meta.ordering is ["-timestamp"], and
        # Django appends ordering columns to the SELECT — so .distinct() would
        # be distinct over (inverter_id, timestamp) and return one entry per
        # READING rather than per unit. Clearing the ordering is what makes this
        # a real DISTINCT on inverter_id.
        reporting = (
            DeviceReading.objects.filter(device=device)
            .order_by()
            .values_list("inverter_id", flat=True)
            .distinct()
        )
        for unit_id in reporting:
            units.setdefault(unit_id, {"unit_id": unit_id, "name": None, "configured": False})

        since = unit_offline_window()
        generating = generating_units([device.id], since)
        for unit_id, row in units.items():
            latest = (
                DeviceReading.objects.filter(device=device, inverter_id=unit_id)
                .order_by("-timestamp")
                .first()
            )
            row["reading_count"] = DeviceReading.objects.filter(
                device=device, inverter_id=unit_id
            ).count()
            if latest is None:
                row.update(latest=None, is_online=False)
                continue
            row["is_online"] = unit_is_online(latest, generating, since)
            night = is_night_fault(latest, device)
            row["latest"] = {
                "timestamp": latest.timestamp,
                "voltage": latest.voltage,
                "current": latest.current,
                "power": latest.power,
                "grid_frequency": latest.grid_frequency,
                "power_factor": latest.power_factor,
                "efficiency": latest.efficiency,
                "internal_temperature": latest.internal_temperature,
                "total_dc_power": latest.total_dc_power,
                "today_energy_kwh": latest.today_energy_kwh,
                "total_energy_kwh": latest.total_energy_kwh,
                "device_status": latest.device_status,
                "grid_connected": latest.grid_connected,
                "hw_fault": latest.hw_fault and not night,
                "active_faults": [] if night else latest.active_faults,
                "night_faults_hidden": night,
                "active_alarms": latest.active_alarms,
                "queued_offline": latest.queued_offline,
            }

        ordered = [units[k] for k in sorted(units)]
        return Response(
            {
                "device": device.pk,
                "serial_number": device.serial_number,
                "unit_count": len(ordered),
                "units_online": sum(1 for u in ordered if u.get("is_online")),
                "units": ordered,
            }
        )

    @action(detail=True, methods=["patch"], url_path=r"units/(?P<unit_id>\d+)/rename")
    def rename_unit(self, request, pk=None, unit_id=None):
        """Set the display name of one inverter behind this logger.

        PATCH {"name": "..."}; an empty name resets to "Inverter <n>". Scoped
        like every device edit (get_object() only finds the caller's devices).
        A unit that has reported but never announced itself gets its
        InverterUnit row created here, keyed by the portal number as usual.
        """
        from .models import InverterUnit

        device = self.get_object()
        unit_id = int(unit_id)
        name = str(request.data.get("name", "")).strip()
        if len(name) > 80:
            return Response({"detail": "Name must be 80 characters or fewer."},
                            status=status.HTTP_400_BAD_REQUEST)
        known = (
            InverterUnit.objects.filter(device=device, unit_id=unit_id).exists()
            or DeviceReading.objects.filter(device=device, inverter_id=unit_id).exists()
        )
        if not known:
            return Response({"detail": "No such inverter on this device."},
                            status=status.HTTP_404_NOT_FOUND)
        unit, _ = InverterUnit.objects.get_or_create(device=device, unit_id=unit_id)
        unit.name = name
        unit.save(update_fields=["name", "updated_at"])
        return Response({"device": device.pk, "unit_id": unit_id, "name": unit.name or None})

    @action(detail=True, methods=["post"], url_path=r"units/(?P<unit_id>\d+)/command")
    def command(self, request, pk=None, unit_id=None):
        """Send start / shutdown / reset to one inverter behind this gateway.

        POST {"cmd": "start"|"shutdown"|"reset", "confirm": true}

        Staff only, and only on a device the caller owns (get_object() is
        scoped). `confirm` must be literally true so a stray or replayed
        request body cannot operate plant equipment. 202 on publish, 502 if the
        broker refused it — either way the attempt is logged permanently.
        """
        from .commands import ALLOWED_COMMANDS, CommandsDisabled, send_command
        from .models import InverterUnit
        from .services import UnitSlotAmbiguous

        if not (request.user.is_staff or request.user.is_superuser):
            return Response({"detail": "Only staff can send inverter commands."},
                            status=status.HTTP_403_FORBIDDEN)
        device = self.get_object()
        unit_id = int(unit_id)
        cmd = str(request.data.get("cmd", "")).lower()
        if cmd not in ALLOWED_COMMANDS:
            return Response({"detail": f"cmd must be one of {sorted(ALLOWED_COMMANDS)}."},
                            status=status.HTTP_400_BAD_REQUEST)
        if request.data.get("confirm") is not True:
            return Response({"detail": 'Set "confirm": true to send a command.'},
                            status=status.HTTP_400_BAD_REQUEST)

        unit = InverterUnit.objects.filter(device=device, unit_id=unit_id).first()
        if unit is None and not DeviceReading.objects.filter(
            device=device, inverter_id=unit_id
        ).exists():
            return Response({"detail": f"Unit {unit_id} has never reported on this gateway."},
                            status=status.HTTP_404_NOT_FOUND)

        try:
            command = send_command(device, unit_id, cmd, request.user,
                                   site_id=(unit.site_id if unit and unit.site_id else "default"))
        except CommandsDisabled:
            return Response({"detail": "Remote commands are not configured on this server."},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except UnitSlotAmbiguous as exc:
            # Refuse rather than guess: a guessed slot could start or stop the
            # wrong inverter.
            return Response({"detail": f"Logger slot for this inverter is not known yet ({exc}). "
                                       "Wait for its next status message."},
                            status=status.HTTP_409_CONFLICT)

        body = _command_dict(command)
        if command.status == command.PUBLISH_FAILED:
            body["detail"] = f"Could not send to the MQTT broker: {command.publish_error}"
            return Response(body, status=status.HTTP_502_BAD_GATEWAY)
        return Response(body, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=["get"])
    def meter(self, request, pk=None):
        """Energy-meter (RS485) readings for this gateway — the stream that runs
        in parallel with the inverter (Modbus TCP) readings.

        ?range=24h (also date/start/end, as for readings) &meter_id=<n>
        Returns every meter's latest reading plus the series, newest first.
        The series is paginated for date-range exports (max page size 5000).
        """
        from .models import MeterReading

        device = self.get_object()
        qs = MeterReading.objects.filter(device=device)
        meter_param = request.query_params.get("meter_id", "")
        if meter_param.isdigit():
            qs = qs.filter(meter_id=int(meter_param))

        fields = [
            f.name for f in MeterReading._meta.concrete_fields
            if f.name not in ("device", "created_at")
        ]
        meters = []
        for meter_id in qs.order_by().values_list("meter_id", flat=True).distinct():
            latest = (
                qs.filter(meter_id=meter_id, queued_offline=False)
                .order_by("-timestamp").values(*fields).first()
            )
            if latest:
                meters.append({"meter_id": meter_id, "meter_serial": latest["meter_serial"],
                               "latest": latest})
        meters.sort(key=lambda m: m["meter_id"])

        params = request.query_params.copy()
        if not any(params.get(k) for k in ("range", "date", "start", "end")):
            params["range"] = "24h"
        series = thin_to_interval(
            apply_time_filters(qs, params), parse_interval(params), unit_field="meter_id"
        ).order_by("-timestamp").values(*fields)
        count = series.count()
        try:
            page = max(1, int(request.query_params.get("page", 1)))
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = max(1, min(int(request.query_params.get("page_size", 2000)), 5000))
        except (TypeError, ValueError):
            page_size = 2000
        start_index = (page - 1) * page_size
        results = list(series[start_index : start_index + page_size])
        return Response({
            "meters": meters,
            "count": count,
            "page": page,
            "page_size": page_size,
            "results": results,
        })

    @action(detail=True, methods=["get"])
    def commands(self, request, pk=None):
        """Command history for this gateway, newest first. ?unit_id=&limit= (max 200)."""
        device = self.get_object()
        qs = device.commands.select_related("requested_by")
        if request.query_params.get("unit_id", "").isdigit():
            qs = qs.filter(unit_id=int(request.query_params["unit_id"]))
        try:
            limit = max(1, min(int(request.query_params.get("limit", 50)), 200))
        except ValueError:
            limit = 50
        return Response({"results": [_command_dict(c) for c in qs[:limit]]})

    @action(detail=True, methods=["get"], url_path="site-summary")
    def site_summary(self, request, pk=None):
        """Whole-site totals for one datalogger — the overview card.

        Power and DC power are SUMMED across units (a site's output is the sum
        of its inverters), while voltage, frequency and temperature are
        AVERAGED — summing 8 inverters' grid voltage would report 6.4 kV on an
        800 V site. Energy counters are summed from each unit's latest reading
        rather than across history, because `et` is a cumulative counter and
        adding every row would multiply it by the number of readings.
        """
        device = self.get_object()
        since = unit_offline_window()
        generating = generating_units([device.id], since)

        # .order_by() before .distinct() — see the note in units() above.
        unit_ids = list(
            DeviceReading.objects.filter(device=device)
            .order_by()
            .values_list("inverter_id", flat=True)
            .distinct()
        )

        latest_rows, online = [], 0
        for unit_id in unit_ids:
            latest = (
                DeviceReading.objects.filter(device=device, inverter_id=unit_id)
                .order_by("-timestamp")
                .first()
            )
            if latest is None:
                continue
            latest_rows.append(latest)
            if unit_is_online(latest, generating, since):
                online += 1

        def _sum(attr):
            vals = [getattr(r, attr) for r in latest_rows if getattr(r, attr) is not None]
            return sum(vals) if vals else None

        def _avg(attr):
            vals = [getattr(r, attr) for r in latest_rows if getattr(r, attr) is not None]
            return (sum(vals) / len(vals)) if vals else None

        faults, alarms = [], []
        for r in latest_rows:
            if is_night_fault(r, device):
                r.active_faults = []
                r.hw_fault = False
            for f in (r.active_faults or []):
                faults.append({"unit_id": r.inverter_id, "fault": f})
            for a in (r.active_alarms or []):
                alarms.append({"unit_id": r.inverter_id, "alarm": a})

        return Response(
            {
                "device": device.pk,
                "serial_number": device.serial_number,
                "unit_count": len(unit_ids),
                "units_online": online,
                "units_faulted": sum(1 for r in latest_rows if r.hw_fault),
                # Summed — site output
                "power": _sum("power"),
                "total_dc_power": _sum("total_dc_power"),
                "reactive_power": _sum("reactive_power"),
                "today_energy_kwh": _sum("today_energy_kwh"),
                "total_energy_kwh": _sum("total_energy_kwh"),
                # Averaged — summing these would be meaningless
                "voltage": _avg("voltage"),
                "current": _avg("current"),
                "grid_frequency": _avg("grid_frequency"),
                "power_factor": _avg("power_factor"),
                "efficiency": _avg("efficiency"),
                "internal_temperature": _avg("internal_temperature"),
                "last_seen": max((r.timestamp for r in latest_rows), default=None),
                "active_faults": faults,
                "active_alarms": alarms,
            }
        )

    @action(detail=True, methods=["get"])
    def hourly_energy(self, request, pk=None):
        device = self.get_object()
        measurement_time = request.query_params.get("measurement_time")
        try:
            when = (
                datetime.fromisoformat(measurement_time) if measurement_time else timezone.now()
            )
        except ValueError:
            return Response(
                {"error": "Invalid datetime format"}, status=status.HTTP_400_BAD_REQUEST
            )
        return Response({"energy_generated": device.get_hourly_energy(when)})

    @action(detail=True, methods=["get"])
    def weekly_energy(self, request, pk=None):
        device = self.get_object()
        start_date = request.query_params.get("start_date")
        try:
            start = datetime.fromisoformat(start_date) if start_date else timezone.now()
        except ValueError:
            return Response(
                {"error": "Invalid datetime format"}, status=status.HTTP_400_BAD_REQUEST
            )
        return Response({"total_energy": device.get_weekly_energy(start)})

    @action(detail=True, methods=["get"])
    def monthly_energy(self, request, pk=None):
        """Total energy for one calendar month. Requires ?year= and ?month=."""
        device = self.get_object()
        year = request.query_params.get("year")
        month = request.query_params.get("month")

        if not year or not month:
            return Response(
                {"error": "year and month query parameters are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            year, month = int(year), int(month)
            if not 1 <= month <= 12:
                raise ValueError("Invalid month")
        except ValueError:
            return Response({"error": "Invalid year or month"}, status=status.HTTP_400_BAD_REQUEST)

        start_date = datetime(year, month, 1)
        end_date = datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)

        total = (
            device.aggregates.filter(
                measurement_time__gte=start_date, measurement_time__lt=end_date
            ).aggregate(total=Sum("energy_generated"))["total"]
            or 0
        )
        return Response({"year": year, "month": month, "total_energy": float(total)})

    @action(detail=True, methods=["get"])
    def yearly_energy(self, request, pk=None):
        device = self.get_object()
        year = request.query_params.get("year")
        try:
            year = int(year) if year else timezone.now().year
        except ValueError:
            return Response({"error": "Invalid year format"}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"total_energy": device.get_yearly_energy(year)})

    @action(detail=True, methods=["get"])
    def all_weekly_totals(self, request, pk=None):
        return Response(list(self.get_object().get_all_weekly_totals()))

    @action(detail=True, methods=["get"])
    def all_yearly_totals(self, request, pk=None):
        return Response(list(self.get_object().get_all_yearly_totals()))


class ActivationViewSet(viewsets.ModelViewSet):
    serializer_class = ActivationSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_fields = ["device"]
    ordering_fields = ["activation_time"]

    def get_queryset(self):
        return Activation.objects.select_related("device").filter(user=self.request.user)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class DeviceReadingViewSet(viewsets.ModelViewSet):
    serializer_class = DeviceReadingSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = ReadingsPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    # `queued_offline` lets the dashboard ask for live-only rows, so a device
    # replaying backlog does not surface a backlog point as its current reading.
    # The dict form adds timestamp__gte / timestamp__lte so a time window is
    # filtered server-side instead of by crawling full history.
    filterset_fields = {
        "device": ["exact"],
        "grid_connected": ["exact"],
        "hw_fault": ["exact"],
        "queued_offline": ["exact"],
        "timestamp": ["gte", "lte"],
        # Isolate one inverter on a shared RS485 bus, e.g. ?inverter_id=3.
        # ?inverter_id=3 for one slave; ?inverter_id=0 for a direct publisher.
        "inverter_id": ["exact"],
    }
    # `id` is monotonic with ARRIVAL order, so ?ordering=-id returns the
    # most-recently-RECEIVED readings regardless of reading time — that is how
    # freshly replayed backlog surfaces, which a timestamp window would hide.
    ordering_fields = ["timestamp", "id", "created_at"]
    ordering = ["-timestamp"]

    def get_queryset(self):
        qs = DeviceReading.objects.select_related("device__manufacturer").filter(
            device__user=self.request.user
        )
        qs = apply_time_filters(qs, self.request.query_params, field="timestamp")
        # Charts pass ?interval=15; exports and other callers get every row.
        return thin_to_interval(qs, parse_interval(self.request.query_params))


class DeviceAggregateViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = DeviceAggregateSerializer
    permission_classes = [permissions.IsAuthenticated]
    # Same tunable page size as the readings feed: a 7d/30d chart needs 200-700
    # hourly rows in one shot, which the fixed 100-row page silently truncated.
    pagination_class = ReadingsPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    # inverter_id lets the UI chart one slave behind a gateway rather than an
    # average across the whole bus.
    filterset_fields = ["device", "inverter_id"]
    ordering_fields = ["measurement_time"]
    ordering = ["measurement_time"]  # chronological, matching chart usage

    def get_queryset(self):
        qs = DeviceAggregate.objects.filter(device__user=self.request.user).select_related(
            "device", "device__manufacturer"
        )
        return apply_time_filters(qs, self.request.query_params, field="measurement_time")

    @action(detail=False, methods=["get"])
    def analytics(self, request):
        """Rolled-up energy over `?hours=` (default 24), optionally for one
        device, at `?aggregation=` raw | hourly | daily."""
        try:
            hours = int(request.query_params.get("hours", 24))
        except (TypeError, ValueError):
            hours = 24

        serial = request.query_params.get("serial_number")
        aggregation = request.query_params.get("aggregation", "hourly")

        end_time = timezone.now()
        start_time = end_time - timedelta(hours=hours)

        queryset = self.get_queryset().filter(
            measurement_time__gte=start_time, measurement_time__lte=end_time
        )
        if serial:
            queryset = queryset.filter(device__serial_number=serial)

        if aggregation == "raw":
            data = self._raw_data(queryset)
        elif aggregation == "daily":
            data = self._daily_data(queryset)
        else:
            data = self._hourly_data(queryset)

        return Response({"status": "success", "data": data, "summary": self._summary(queryset)})

    def _raw_data(self, queryset):
        return [
            {
                "time": row.measurement_time,
                "device": row.device.serial_number,
                "energy": float(row.energy_generated),
            }
            for row in queryset
        ]

    def _hourly_data(self, queryset):
        return list(
            queryset.annotate(hour=TruncHour("measurement_time"))
            .values("hour", "device__serial_number")
            .annotate(total=Sum("energy_generated"))
            .order_by("hour")
        )

    def _daily_data(self, queryset):
        return list(
            queryset.annotate(day=TruncDay("measurement_time"))
            .values("day", "device__serial_number")
            .annotate(total=Sum("energy_generated"))
            .order_by("day")
        )

    def _summary(self, queryset):
        agg = queryset.aggregate(
            total=Sum("energy_generated"),
            avg=Avg("energy_generated"),
            max=Max("energy_generated"),
            min=Min("energy_generated"),
            count=Count("id"),
        )
        return {
            "records": agg["count"],
            "total_energy": float(agg["total"] or 0),
            "average_energy": float(agg["avg"] or 0),
            "max_energy": float(agg["max"] or 0),
            "min_energy": float(agg["min"] or 0),
        }

    @action(detail=False, methods=["get"], url_path="user-total")
    def user_total(self, request):
        """Grand total across every device the user owns."""
        agg = self.get_queryset().aggregate(
            total_energy=Sum("energy_generated"),
            device_count=Count("device", distinct=True),
        )
        return Response(
            {
                "user_id": request.user.id,
                "total_devices": agg["device_count"],
                "total_energy_kwh": float(agg["total_energy"] or 0),
            }
        )

    @action(detail=False, methods=["get"], url_path="user-summary")
    def user_summary(self, request):
        """Per-device totals plus live status — one dashboard-ready payload."""
        qs = self.get_queryset()

        energy_map = {
            row["device_id"]: {
                "device_id": row["device_id"],
                "serial_number": row["device__serial_number"],
                "name": row["device__name"],
                "energy_kwh": float(row["total_energy"] or 0),
            }
            for row in qs.values("device_id", "device__serial_number", "device__name").annotate(
                total_energy=Sum("energy_generated")
            )
        }

        devices = Device.objects.filter(id__in=energy_map.keys(), user=request.user)
        for device in devices:
            energy_map[device.id]["status"] = device.live_status
            energy_map[device.id]["is_online"] = device.is_online

        grand_total = qs.aggregate(total=Sum("energy_generated"))["total"] or 0

        return Response(
            {
                "total_energy_kwh": float(grand_total),
                "devices": list(energy_map.values()),
            }
        )


class MQTTViewSet(viewsets.ViewSet):
    permission_classes = [permissions.IsAuthenticated]

    @action(detail=False, methods=["post"])
    def publish(self, request):
        topic = request.data.get("topic")
        message = request.data.get("message")

        if not topic or not message:
            return Response(
                {"error": "topic and message are required"}, status=status.HTTP_400_BAD_REQUEST
            )

        if not mqtt_client or not mqtt_client.is_connected():
            return Response(
                {"error": "MQTT not connected"}, status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        mqtt_client.publish(topic, message)
        return Response({"status": "published"})

    @action(detail=False, methods=["get"])
    def health(self, request):
        return Response(
            {
                "connected": bool(mqtt_client and mqtt_client.is_connected()),
                "last_message": get_last_message_timestamp(),
                "queue_depth": queue_depth(),
            }
        )


class HealthViewSet(viewsets.ViewSet):
    permission_classes = [permissions.IsAuthenticated]

    @action(detail=False, methods=["get"])
    def db(self, request):
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            return Response({"database": "ok"})
        except Exception as exc:
            return Response(
                {"database": "error", "details": str(exc)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
