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
    non-zero."""
    return bool(getattr(reading, "hw_fault", False)) or _mask_to_int(
        getattr(reading, "fault_bitmask", None)
    ) > 0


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

        `?range=` picks the window (1h/24h/7d/30d, per apply_time_filters) and
        the bucket size follows from it, so the chart gets a sane number of
        points rather than every raw reading over a month. `?device=` narrows to
        one device; otherwise this is the fleet total.

        Short windows read raw readings (average power per bucket); windows of a
        day or more read the hourly aggregates, which is the whole reason those
        aggregates exist.
        """
        range_param = (request.query_params.get("range") or "24h").strip().lower()
        device_id = request.query_params.get("device")

        match = re.fullmatch(r"(\d+)([hdwmy])", range_param)
        if not match:
            return Response(
                {"error": "range must look like 1h, 24h, 7d or 30d"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        amount, unit = int(match.group(1)), match.group(2)

        if unit == "h":
            window = timedelta(hours=amount)
        else:
            window = timedelta(days=amount * {"d": 1, "w": 7, "m": 30, "y": 365}[unit])

        start = timezone.now() - window
        # Under ~6 hours the hourly rollups are too coarse to show anything, so
        # bucket raw readings instead.
        use_readings = window <= timedelta(hours=6)

        if use_readings:
            qs = DeviceReading.objects.filter(
                device__user=request.user, device__is_hidden=False, timestamp__gte=start
            )
            if device_id:
                qs = qs.filter(device_id=device_id)
            buckets = (
                qs.annotate(bucket=TruncMinute("timestamp"))
                .values("bucket")
                .annotate(power=Avg("power"), samples=Count("id"))
                .order_by("bucket")
            )
            points = [
                {
                    "time": row["bucket"],
                    "power_w": float(row["power"] or 0),
                    "samples": row["samples"],
                }
                for row in buckets
            ]
            return Response({"range": range_param, "bucket": "minute", "points": points})

        qs = DeviceAggregate.objects.filter(
            device__user=request.user, device__is_hidden=False, measurement_time__gte=start
        )
        if device_id:
            qs = qs.filter(device_id=device_id)

        # Beyond a couple of days, hourly points make an unreadable chart.
        by_day = window > timedelta(days=2)
        truncate = TruncDay if by_day else TruncHour
        buckets = (
            qs.annotate(bucket=truncate("measurement_time"))
            .values("bucket")
            .annotate(energy=Sum("energy_generated"), power=Avg("avg_power"))
            .order_by("bucket")
        )
        points = [
            {
                "time": row["bucket"],
                "energy_kwh": float(row["energy"] or 0),
                "power_w": float(row["power"] or 0),
            }
            for row in buckets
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

        qs = DeviceAggregate.objects.filter(
            device__user=request.user,
            device__is_hidden=False,
            measurement_time__gte=timezone.now() - window,
        )
        if device_id:
            qs = qs.filter(device_id=device_id)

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
                {"error": "range must look like 24h, 7d or 30d"},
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
            .select_related("device")[: limit + 200]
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
        return apply_time_filters(qs, self.request.query_params, field="timestamp")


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
