"""Domain models for IoT device monitoring.

Three layers, same shape as the rest of the portal family:

  Device            - the physical unit (one row per serial number)
  DeviceReading     - raw telemetry, one row per (device, reading timestamp)
  DeviceAggregate   - hourly rollup, recomputed from readings on ingest

Readings are keyed on (device, timestamp) so a device replaying its offline
backlog, or an MQTT QoS-1 redelivery, upserts instead of duplicating.
"""

from datetime import datetime, timedelta

import logging

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Sum
from django.db.models.functions import TruncWeek, TruncYear
from django.utils import timezone

from master.models import BaseModel

logger = logging.getLogger(__name__)


class Manufacturer(BaseModel):
    """Vendor of a device. Optional on Device — auto-provisioned devices get a
    placeholder manufacturer rather than being blocked at ingest."""

    company_name = models.CharField(max_length=100, unique=True, verbose_name="Company Name")
    company_alias = models.CharField(max_length=100, blank=True, null=True, verbose_name="Company Alias")
    company_address = models.CharField(max_length=255, blank=True, null=True, verbose_name="Address")
    phone = models.CharField(max_length=20, blank=True, verbose_name="Phone")
    email = models.EmailField(blank=True, verbose_name="Email")
    country = models.CharField(max_length=100, blank=True, null=True, verbose_name="Country")
    website = models.URLField(blank=True, null=True, verbose_name="Website")
    gst_number = models.CharField(
        max_length=15,
        blank=True,
        null=True,
        unique=True,
        verbose_name="GST Number",
        help_text="15-character GST registration number",
    )

    def __str__(self):
        return self.company_name

    class Meta:
        ordering = ["company_name"]
        verbose_name = "Manufacturer"
        verbose_name_plural = "Manufacturers"


class Device(BaseModel):
    """A monitored device, identified across MQTT by its `serial_number`."""

    CONTROLLER = "controller"
    SENSOR = "sensor"
    METER = "meter"
    GATEWAY = "gateway"
    OTHER = "other"

    DEVICE_TYPE_CHOICES = [
        (CONTROLLER, "Controller"),
        (SENSOR, "Sensor"),
        (METER, "Meter"),
        (GATEWAY, "Gateway"),
        (OTHER, "Other"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="user_devices",
        verbose_name="Owner",
    )
    manufacturer = models.ForeignKey(
        Manufacturer,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="manufacturer_devices",
        verbose_name="Manufacturer",
    )
    name = models.CharField(
        max_length=100,
        default="Unnamed",
        verbose_name="Name",
        help_text="Human-readable name for the device",
    )
    device_type = models.CharField(
        max_length=20,
        choices=DEVICE_TYPE_CHOICES,
        default=OTHER,
        verbose_name="Device Type",
    )
    model = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        verbose_name="Model",
        help_text="Manufacturer model number or identifier",
    )
    description = models.TextField(null=True, blank=True, verbose_name="Description")
    serial_number = models.CharField(
        max_length=50,
        unique=True,
        verbose_name="Serial Number",
        help_text="Unique serial number — also the device's MQTT identity",
    )
    firmware_version = models.CharField(max_length=50, blank=True, null=True)
    capacity = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0.0,
        validators=[MinValueValidator(0.0)],
        verbose_name="Rated Capacity (W)",
        help_text="Rated capacity in Watts (0 if not applicable)",
    )
    installation_date = models.DateField(null=True, blank=True, verbose_name="Installation Date")
    address = models.CharField(max_length=255, blank=True, null=True, verbose_name="Address")
    city = models.CharField(max_length=100, blank=True, null=True, verbose_name="City")
    state = models.CharField(max_length=100, blank=True, null=True, verbose_name="State/Province")
    country = models.CharField(max_length=100, blank=True, null=True, verbose_name="Country")
    latitude = models.FloatField(null=True, blank=True, help_text="GPS latitude (-90 to 90)")
    longitude = models.FloatField(null=True, blank=True, help_text="GPS longitude (-180 to 180)")

    # Hides the device from list/dashboard views without touching its data —
    # ingestion, history and aggregates are all unaffected. A visibility flag,
    # not a soft delete: still readable via a direct detail lookup or the admin.
    is_hidden = models.BooleanField(
        default=False,
        verbose_name="Hidden",
        help_text="Exclude from list/dashboard views without deleting any data",
    )

    # --- Gateway link state (schema v2 status topic + Last Will) ---------
    # Separate from reading freshness ON PURPOSE. "Is the datalogger powered on
    # and connected?" and "is telemetry flowing?" are different questions, and
    # answering the first with the second is why a logger that was plainly
    # switched on still read Offline: is_online only ever looked at the newest
    # reading, so a gateway that was connected but between polls — or connected
    # and not publishing at all — was indistinguishable from one unplugged.
    #
    # The broker already knows the truth. The v2 gateway status topic is
    # retained AND registered as the MQTT Last Will, so "online" arrives on
    # connect and "offline" is published by the broker itself the moment the
    # TCP session dies.
    link_state = models.CharField(
        max_length=16, blank=True, default="",
        help_text="online / offline, from the gateway status topic and Last Will.",
    )
    # When the state last CHANGED (for "offline since 14:03"), as opposed to
    # when we last received a status message at all. Both are needed: the first
    # is what an operator reads, the second is how we know the claim is fresh.
    link_state_since = models.DateTimeField(null=True, blank=True)
    link_reported_at = models.DateTimeField(null=True, blank=True)
    # Configured poll interval (intv_s). Staleness is 3x this rather than a
    # fixed 15 minutes — a logger polling every 60s and one polling every 15min
    # cannot share one window without either false alarms or blind spots.
    poll_interval_s = models.PositiveIntegerField(null=True, blank=True)
    units_configured = models.PositiveSmallIntegerField(null=True, blank=True)
    units_answering = models.PositiveSmallIntegerField(null=True, blank=True)
    link_path = models.CharField(
        max_length=16, blank=True, default="",
        help_text="Ethernet / WiFi / GSM / none, as reported by the gateway.",
    )
    firmware_reported = models.CharField(max_length=32, blank=True, default="")

    # --- Ingest tracking (drives live_status) ---------------------------
    # Updated on EVERY message stored for this device, so status answers
    # "what did we last receive" rather than being inferred from per-row
    # timestamps that backlog replay makes unreliable.
    last_ingest_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # The most recent message was an offline-backlog point (queued_offline) —
    # the device reconnected and is replaying its buffer right now.
    last_ingest_was_backlog = models.BooleanField(default=False)
    # The most recent message had an unsynced device clock. The reading is
    # still stored (under arrival time, flagged timestamp_is_estimated), but
    # its reading TIME cannot be trusted — a device that pings constantly with
    # a bad clock must not read as healthy just because data keeps arriving.
    last_ingest_was_quarantined = models.BooleanField(default=False)

    # ---------------- Live status ----------------
    def _latest_reading(self):
        return self.readings.order_by("-timestamp").first()

    def _latest_live_reading(self):
        # Newest NON-backlog reading. Backlog points carry old reading times and
        # must not count as "seen live", or a device replaying its buffer would
        # look online.
        return self.readings.filter(queued_offline=False).order_by("-timestamp").first()

    @property
    def last_seen_at(self):
        """Time of the most recent LIVE reading, or None.

        List views annotate this with a single correlated subquery across the
        whole queryset (see DeviceViewSet.get_queryset), so N devices cost one
        extra query rather than N. Falls back to a per-instance query for
        detail views and shell access, where the annotation is absent.
        """
        if hasattr(self, "_last_seen_at_annotated"):
            return self._last_seen_at_annotated
        latest = self._latest_live_reading()
        return latest.timestamp if latest else None

    @property
    def stale_after_seconds(self):
        """How long without data before this device counts as stale.

        3x the gateway's own configured poll interval when it told us one (the
        v2 contract's rule), otherwise the fixed global window.

        Floored at DEVICE_MIN_ONLINE_WINDOW_SECONDS. The contract's 3x rule is
        written for per-unit alerting, where reacting in 90s is the point; a
        dashboard badge on that timer flaps Offline on a single dropped publish
        or one slow Modbus sweep. The floor keeps the badge steady without
        blunting the 3x rule for the slow loggers it was written for.
        """
        window = getattr(settings, "DEVICE_ONLINE_WINDOW_MINUTES", 15) * 60
        if self.poll_interval_s:
            window = self.poll_interval_s * 3
        return max(window, getattr(settings, "DEVICE_MIN_ONLINE_WINDOW_SECONDS", 300))

    def _will_is_contradicted_by_data(self):
        """Has telemetry arrived since the gateway was declared dead?

        Data arriving is the strongest evidence a device is alive — stronger
        than any status message, because it cannot be retained or replayed
        stale. So a Last Will only stands while nothing has been heard since.

        Without this, a gateway whose will fires on a brief network drop and
        then reconnects and resumes publishing — without republishing its
        status topic, which the contract does not require it to do — would read
        Offline forever while streaming perfectly good data.
        """
        if not self.last_ingest_at:
            return False
        if not self.link_reported_at:
            return True
        return self.last_ingest_at > self.link_reported_at

    def _link_claim_is_credible(self):
        """Should a retained "online" status still be believed?

        The status topic is retained, so the broker replays the gateway's last
        claim forever. Normally the Last Will overwrites it the moment the
        session drops — but a will can be lost (an unclean broker restart, a
        session that never registered one), and a stale retained "online" that
        is trusted unconditionally means a dead site shows green indefinitely.
        That fails in the dangerous direction: a missed outage is worse than a
        late one.

        So the claim is honoured generously but not forever — long enough to
        cover a gateway that is connected and simply quiet, short of letting a
        silent site pass for healthy all day.
        """
        multiplier = getattr(settings, "DEVICE_LINK_TRUST_MULTIPLIER", 20)
        # The freshest evidence of life, whichever kind it is. Anchoring on
        # telemetry alone would keep a gateway Offline right after it
        # reconnected and announced itself but before its first poll landed —
        # the exact moment an operator is watching the screen.
        anchor = max(
            (t for t in (self.last_ingest_at, self.link_reported_at) if t is not None),
            default=None,
        )
        if anchor is None:
            return True
        return anchor >= timezone.now() - timedelta(
            seconds=self.stale_after_seconds * multiplier
        )

    @property
    def is_online(self):
        """Is the datalogger up?

        A gateway that reported its link state is believed: it is connected
        until the broker's Last Will says otherwise. That is what makes a
        powered-on logger show Online between polls, instead of dropping off
        every time it goes quiet for longer than the window.

        Devices that never report a link state (legacy v1 firmware) fall back
        to reading freshness, which is all we can know about them.

        That fallback measures ARRIVAL time, not the timestamp inside the
        reading. "Are we hearing from it?" is a question about our clock; the
        device's clock only dates the measurement. Judging it by the payload
        timestamp meant a logger whose RTC was unsynced or sat in local time
        read Offline while its data was landing in the database in real time —
        and it disagreed with live_status, which already used arrival time, so
        the same device could report status "live" and is_online false.
        """
        if self.link_state == "offline" and not self._will_is_contradicted_by_data():
            return False
        if self.link_state == "online" and self._link_claim_is_credible():
            return True
        heard_from = self.last_ingest_at or self.last_seen_at
        if not heard_from:
            return False
        return heard_from >= timezone.now() - timedelta(seconds=self.stale_after_seconds)

    @property
    def live_status(self):
        """Dashboard status: "offline" | "unsynced" | "recovering" | "live".

          live       - live data arriving within the window, clock synced.
          recovering - the last message stored was offline backlog; the device
                       is replaying its buffer.
          unsynced   - the device is talking, but its clock is not synced, so
                       reading times cannot be trusted.
          offline    - nothing received within the window.
        """
        # A Last Will beats any inference from timestamps — the broker observed
        # the session drop. It does NOT beat telemetry that arrived after it:
        # the device evidently came back, whether or not it said so.
        if self.link_state == "offline" and not self._will_is_contradicted_by_data():
            return "offline"

        cutoff = timezone.now() - timedelta(seconds=self.stale_after_seconds)

        last = self.last_ingest_at
        if last is None:
            # Devices that have not ingested since the tracking fields existed
            # fall back to reading-time freshness.
            latest = self._latest_reading()
            return "live" if (latest and latest.timestamp >= cutoff) else "offline"

        if last < cutoff:
            # Connected but not sending is a different fault from disconnected,
            # and conflating them sends an engineer to check the wrong thing.
            if self.link_state == "online" and self._link_claim_is_credible():
                return "stale"
            return "offline"
        if self.last_ingest_was_quarantined:
            return "unsynced"
        if self.last_ingest_was_backlog:
            return "recovering"
        return "live"

    def has_recent_data(self, timeout_minutes=15):
        """Any reading at all (backlog included) within the window."""
        last_data = self._latest_reading()
        if not last_data:
            return False
        return last_data.timestamp >= timezone.now() - timedelta(minutes=timeout_minutes)

    # ---------------- Energy helpers ----------------
    def get_hourly_energy(self, measurement_time):
        """Energy (kWh) recorded for the hour containing `measurement_time`."""
        hour_start = measurement_time.replace(minute=0, second=0, microsecond=0)
        try:
            return self.aggregates.get(measurement_time=hour_start).energy_generated
        except DeviceAggregate.DoesNotExist:
            return 0

    def get_weekly_energy(self, start_date):
        end_date = start_date + timedelta(days=7)
        return (
            self.aggregates.filter(
                measurement_time__gte=start_date, measurement_time__lt=end_date
            ).aggregate(total_energy=Sum("energy_generated"))["total_energy"]
            or 0
        )

    def get_yearly_energy(self, year):
        start_date = datetime(year, 1, 1)
        end_date = datetime(year + 1, 1, 1)
        return (
            self.aggregates.filter(
                measurement_time__gte=start_date, measurement_time__lt=end_date
            ).aggregate(total_energy=Sum("energy_generated"))["total_energy"]
            or 0
        )

    def get_all_weekly_totals(self):
        return (
            self.aggregates.annotate(week=TruncWeek("measurement_time"))
            .values("week")
            .annotate(total_energy=Sum("energy_generated"))
            .order_by("week")
        )

    def get_all_yearly_totals(self):
        return (
            self.aggregates.annotate(year=TruncYear("measurement_time"))
            .values("year")
            .annotate(total_energy=Sum("energy_generated"))
            .order_by("year")
        )

    def __str__(self):
        manufacturer_name = self.manufacturer.company_name if self.manufacturer else "Unknown"
        location = self.city or "Unknown Location"
        return f"{manufacturer_name} {self.name} ({self.serial_number}) in {location}"

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Device"
        verbose_name_plural = "Devices"
        indexes = [
            models.Index(fields=["serial_number"]),
            models.Index(fields=["user", "created_at"]),
            models.Index(fields=["manufacturer"]),
        ]


class Activation(BaseModel):
    """Audit trail of who activated which device and when. Kept separate from
    Device.user so the record survives a change of ownership."""

    device = models.ForeignKey(
        Device, on_delete=models.CASCADE, related_name="activations", verbose_name="Device"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        verbose_name="User",
        help_text="User who activated this device (for audit trail)",
    )
    activation_time = models.DateTimeField(auto_now_add=True, verbose_name="Activation Time")

    def __str__(self):
        serial = self.device.serial_number if self.device else "Unknown"
        return f"Activation #{self.id} for {serial}"

    class Meta:
        ordering = ["-activation_time"]
        verbose_name = "Activation"
        verbose_name_plural = "Activations"
        indexes = [
            models.Index(fields=["device", "activation_time"]),
            models.Index(fields=["user", "activation_time"]),
        ]


class DeviceReading(models.Model):
    """One telemetry sample.

    `timestamp` is the DEVICE's own reading time (not arrival time), which is
    what makes backlog replay idempotent under the (device, timestamp) unique
    key. When the device clock is unsynced the row is stored under arrival time
    and flagged `timestamp_is_estimated` — never dropped, never disguised as a
    real reading time.
    """

    device = models.ForeignKey(
        Device, on_delete=models.CASCADE, related_name="readings", db_index=True
    )
    timestamp = models.DateTimeField(db_index=True)

    # NULLABLE on purpose — schema v2 Rule 1: "an absent key is NOT zero".
    # A missing key means that Modbus block failed to read; a key present with
    # 0 is a real zero reading. These three were NOT NULL, so a failed read was
    # silently stored as 0 V / 0 A / 0 W — a 211 kW inverter recorded as dead,
    # with no error and no log line, quietly corrupting every availability and
    # PR report built on top of it. Do not restore a default here.
    voltage = models.DecimalField(
        max_digits=10, decimal_places=2, validators=[MinValueValidator(0.0)],
        null=True, blank=True,
    )
    current = models.DecimalField(
        max_digits=10, decimal_places=2, validators=[MinValueValidator(0.0)],
        null=True, blank=True,
    )
    power = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    dc_voltage = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0.0)],
        null=True,
        blank=True,
        help_text="DC-side voltage, where the device reports one",
    )
    dc_current = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0.0)],
        null=True,
        blank=True,
        help_text="DC-side current, where the device reports one",
    )
    temperature = models.FloatField(null=True, blank=True)
    humidity = models.FloatField(null=True, blank=True)
    power_factor = models.DecimalField(max_digits=5, decimal_places=4, null=True, blank=True)
    grid_connected = models.BooleanField(default=False)
    # Was max_length=10, sized for a 32-bit mask ("0x" + 8 hex). The Hopewind
    # datalogger concatenates THREE 16-bit Modbus fault words into one string
    # ("0x%04X%04X%04X" in mqtt_payload.c), i.e. 14 characters — so every real
    # reading from that firmware was rejected outright with
    # "value too long for type character varying(10)". 32 leaves room for a
    # 64-bit mask or a fourth fault word without another migration.
    fault_bitmask = models.CharField(
        max_length=32,
        null=True,
        blank=True,
        help_text="Fault mask as a hex string, e.g. 0x00000000 or 0x000200000000 (0 = no faults)",
    )
    hw_fault = models.BooleanField(default=False, help_text="Hardware fault flag from the device")

    # ---- AC output, per phase -------------------------------------------
    # `voltage`/`current`/`power` above stay the single-figure summary the
    # dashboard and aggregates use (power is ACTIVE power). These carry the
    # per-phase detail a three-phase string inverter reports. All nullable:
    # a single-phase device simply leaves B and C empty.
    # Line voltages (Uab/Ubc/Uca). A utility three-phase inverter measures
    # phase-to-PHASE, not phase-to-neutral: the Hopewind protocol has registers
    # for Uab/Ubc/Uca only. Both sets exist because smaller single/three-phase
    # devices do report phase-to-neutral, and showing a line voltage under a
    # phase label would misreport the machine by a factor of root 3.
    voltage_ab = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    voltage_bc = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    voltage_ca = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    voltage_a = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    voltage_b = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    voltage_c = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    current_a = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    current_b = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    current_c = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    grid_frequency = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True, help_text="Grid frequency in Hz"
    )
    reactive_power = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True, help_text="Reactive power (var)"
    )
    apparent_power = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True, help_text="Apparent power (VA)"
    )

    # ---- DC input --------------------------------------------------------
    total_dc_power = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True, help_text="Total DC input power (W)"
    )
    # Per-string/MPPT detail as a list of
    # {"index": 1, "voltage": 370.2, "current": 3.1, "power": 1147.6}.
    #
    # JSON rather than columns because string count is a property of the model,
    # not of the fleet: a 2-MPPT and a 12-MPPT inverter would otherwise need
    # different schemas, and adding a bigger model would mean a migration.
    pv_strings = models.JSONField(default=list, blank=True)

    # MPPT channels are NOT the same thing as strings, and conflating them
    # loses the distinction the hardware makes: an MPPT tracker reports voltage
    # and power, while each string under it reports current only. On the
    # Hopewind there are up to 12 MPPT channels and up to 32 strings, and the
    # protocol does not state which strings feed which tracker.
    mppt_inputs = models.JSONField(default=list, blank=True)

    # ---- Energy and runtime counters -------------------------------------
    # Device-reported totals. Kept alongside DeviceAggregate (which the backend
    # derives from power) because the device's own counter is the figure that
    # reconciles against a revenue meter.
    today_energy_kwh = models.DecimalField(
        max_digits=12, decimal_places=3, null=True, blank=True
    )
    total_energy_kwh = models.DecimalField(
        max_digits=14, decimal_places=3, null=True, blank=True
    )
    today_runtime_hours = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True
    )
    total_runtime_hours = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )

    # ---- Health ----------------------------------------------------------
    internal_temperature = models.FloatField(
        null=True, blank=True, help_text="Internal/ambient temperature (°C)"
    )
    heatsink_temperature = models.FloatField(
        null=True, blank=True, help_text="Heatsink temperature (°C)"
    )
    insulation_resistance = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True, help_text="Riso in kΩ"
    )
    leakage_current = models.DecimalField(
        max_digits=10, decimal_places=3, null=True, blank=True, help_text="Leakage current (mA)"
    )
    efficiency = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True, help_text="Conversion efficiency (%)"
    )
    # The device's own state word, kept verbatim ("Grid Connected", "Standby",
    # "Fault"...). Distinct from Device.live_status, which is what the BACKEND
    # concludes from ingestion timing — the two disagree usefully.
    device_status = models.CharField(max_length=50, null=True, blank=True)

    # Modbus slave address (1-247) of the inverter that produced this reading.
    # One RS485 bus carries several inverters behind a single gateway, so the
    # serial alone does not say WHICH unit answered — that matters when a
    # gateway is misconfigured and two units answer on one address, or when a
    # unit's serial register is unreadable and it falls back to HW-UNIT-<n>.
    # Null for devices that publish MQTT directly and have no Modbus bus.
    # 0 = the device publishes MQTT directly and has no Modbus bus behind it.
    # 1-247 = the slave address of one inverter on a shared RS485 bus.
    #
    # Deliberately NOT nullable. It is part of the row's identity (see Meta), and
    # Postgres treats NULLs as distinct in a unique key — so a nullable column
    # here would stop deduplicating direct-MQTT devices entirely, letting a
    # backlog replay write every point twice. A 0 sentinel keeps one plain
    # unique constraint that ON CONFLICT can actually target.
    inverter_id = models.PositiveSmallIntegerField(
        default=0,
        db_index=True,
        validators=[MaxValueValidator(247)],
        help_text="Modbus slave address (1-247) behind the gateway; 0 if published directly.",
    )

    # Raw fault/alarm words keyed by name, e.g. {"fault_word_3": 256}. Kept
    # alongside the decoded labels so a bit this firmware revision does not
    # document is still recorded rather than thrown away.
    fault_words = models.JSONField(default=dict, blank=True)
    # Human-readable labels decoded from those words at ingest, so the API and
    # the UI never have to carry a copy of the bit map.
    active_faults = models.JSONField(default=list, blank=True)
    active_alarms = models.JSONField(default=list, blank=True)

    # Any device-specific fields that do not warrant a column. Keeps a new
    # firmware revision from needing a migration just to stop losing data.
    metrics = models.JSONField(default=dict, blank=True)

    queued_offline = models.BooleanField(
        default=False,
        help_text=(
            "True if this point came from the device's offline backlog "
            "(timestamp is the reading time, not the time it was sent)."
        ),
    )
    timestamp_is_estimated = models.BooleanField(
        default=False,
        help_text=(
            "True if `timestamp` is arrival time because the device clock was "
            "not synced — not a real device reading time."
        ),
    )
    # Arrival time, as opposed to `timestamp` (reading time). A backlog point
    # has an OLD timestamp but a fresh created_at, which is how "replaying
    # backlog" is told apart from "device is dead".
    created_at = models.DateTimeField(auto_now_add=True, db_index=True, null=True)

    def __str__(self):
        return f"{self.device.serial_number} @ {self.timestamp:%Y-%m-%d %H:%M:%S}"

    class Meta:
        # Identity is (device, inverter_id, timestamp) — NOT (device, timestamp).
        #
        # One gateway fans out up to 247 Modbus slaves behind a SINGLE Device row,
        # and they all report on the same poll cycle, so they share a timestamp to
        # the second. Under the old (device, timestamp) key the first slave won and
        # every other one collided and was discarded — 31 of 32 readings silently
        # lost on a full bus.
        #
        # Must stay a plain unique_together, not a pair of partial constraints:
        # the batch worker upserts with bulk_create(update_conflicts=True), and
        # Postgres cannot match ON CONFLICT against a *partial* unique index.
        unique_together = (("device", "inverter_id", "timestamp"),)
        ordering = ["-timestamp"]
        verbose_name = "Device Reading"
        verbose_name_plural = "Device Readings"
        indexes = [
            models.Index(fields=["timestamp"]),
            models.Index(fields=["device", "timestamp"]),
            models.Index(fields=["device", "-timestamp"]),
            # Per-inverter history for one gateway is the main detail-page query.
            models.Index(fields=["device", "inverter_id", "-timestamp"]),
        ]


class DeviceAggregate(models.Model):
    """Hourly rollup of a device's readings — what the dashboard charts read.

    Recomputed from scratch for an affected hour whenever readings land, so a
    late backlog replay corrects history instead of double-counting.
    """

    device = models.ForeignKey(
        Device,
        on_delete=models.CASCADE,
        related_name="aggregates",
        verbose_name="Device",
        db_index=True,
    )
    # Which Modbus slave behind the gateway this hour belongs to; 0 for a device
    # that publishes MQTT directly. Without this, the 32 inverters on one bus
    # collapse into a single hourly row and per-inverter generation — the whole
    # point of monitoring them separately — cannot be recovered.
    inverter_id = models.PositiveSmallIntegerField(
        default=0,
        db_index=True,
        validators=[MaxValueValidator(247)],
        help_text="Modbus slave address this aggregate covers; 0 if published directly.",
    )
    measurement_time = models.DateTimeField(
        verbose_name="Measurement Time",
        help_text="Start of the hour this row aggregates",
        db_index=True,
    )
    energy_generated = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        validators=[MinValueValidator(0.0)],
        help_text="Energy in kWh over this hour",
        verbose_name="Energy (kWh)",
    )
    avg_power = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(0.0)],
        null=True,
        blank=True,
        verbose_name="Average Power (W)",
    )
    data_points_count = models.IntegerField(
        default=0, verbose_name="Data Points Count", help_text="Readings used for this row"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # One row per (device, inverter, hour) — see DeviceReading.Meta for why
        # this is a plain unique_together over a 0-sentinel rather than partial
        # constraints over a nullable column.
        unique_together = (("device", "inverter_id", "measurement_time"),)
        ordering = ["-measurement_time"]
        verbose_name = "Device Aggregate"
        verbose_name_plural = "Device Aggregates"
        indexes = [
            models.Index(fields=["measurement_time"]),
            models.Index(fields=["device", "measurement_time"]),
            models.Index(fields=["device", "-measurement_time"]),
            models.Index(fields=["device", "inverter_id", "-measurement_time"]),
        ]

    def save(self, *args, **kwargs):
        if self.energy_generated < 0:
            logger.warning(
                "Negative energy value %s for device %s — clamping to 0",
                self.energy_generated,
                self.device_id,
            )
            self.energy_generated = 0

        # 1 kWh sustained over one hour is 1000 W average.
        if self.avg_power is None and self.energy_generated > 0:
            self.avg_power = self.energy_generated * 1000

        super().save(*args, **kwargs)

    def __str__(self):
        device_name = self.device.name if self.device else "Unknown"
        return f"{device_name} - {self.measurement_time}: {self.energy_generated} kWh"


class InverterUnit(models.Model):
    """One Modbus slave behind a gateway, as reported by the retained
    `ornate/<site>/<gw>/inv/<unit>/status` topic (schema v2).

    This exists because telemetry alone cannot be fully interpreted. `spm`
    (strings per MPPT) is what attaches a voltage to each entry of `sc[]` — the
    inverter has no per-string voltage register, so strings paralleled onto one
    tracker share its voltage. `tz_off` is the offset baked into `tup`/`tdn` by
    whoever set the inverter clock at commissioning; without subtracting it every
    startup and shutdown time on the plant is out by that offset.

    Neither value is ever guessed. Telemetry that arrives before the retained
    status has been processed keeps its string currents and leaves the voltages
    unknown, which is the contract's explicit instruction.
    """

    device = models.ForeignKey(
        Device, on_delete=models.CASCADE, related_name="units", db_index=True,
        help_text="The gateway this unit sits behind.",
    )
    unit_id = models.PositiveSmallIntegerField(
        db_index=True,
        validators=[MinValueValidator(1), MaxValueValidator(247)],
        help_text="Modbus slave address, 1-247.",
    )
    site_id = models.CharField(max_length=64, blank=True, default="")

    state = models.CharField(max_length=16, blank=True, default="")
    state_reason = models.CharField(max_length=32, blank=True, default="")
    state_since = models.DateTimeField(null=True, blank=True)

    serial_number = models.CharField(max_length=64, blank=True, default="")
    rated_kw = models.PositiveIntegerField(null=True, blank=True)
    rated_v = models.PositiveIntegerField(null=True, blank=True)
    n_mppt = models.PositiveSmallIntegerField(null=True, blank=True)
    n_str = models.PositiveSmallIntegerField(null=True, blank=True)
    spm = models.PositiveSmallIntegerField(
        null=True, blank=True,
        help_text="Strings per MPPT. Required to resolve sc[i]'s voltage: mv[i // spm].",
    )
    tz_off = models.IntegerField(
        default=0,
        help_text="Seconds baked into tup/tdn at commissioning. Subtract before storing.",
    )
    # The logger numbers its inverters by its own scan order, and that order can
    # change when an inverter is added (a new SolarEdge took slot 1 and pushed
    # the Fronius to slot 2). unit_id is the PORTAL's number and follows the
    # serial; bus_id is whatever slot the logger currently publishes it on
    # (inv/<bus_id>/...). Null = never mapped: the slot is assumed to equal
    # unit_id, which is how every unit behaved before this field existed.
    bus_id = models.PositiveSmallIntegerField(
        null=True, blank=True,
        help_text="The logger's current slot for this inverter (inv/<bus_id>/ topics).",
    )
    # Display name set by the user in Settings. Blank = "Inverter <unit_id>".
    # Never written by ingest, so a status message cannot overwrite it.
    name = models.CharField(max_length=80, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = (("device", "unit_id"),)
        ordering = ["device", "unit_id"]
        verbose_name = "Inverter Unit"
        verbose_name_plural = "Inverter Units"

    def __str__(self):
        return f"{self.device.serial_number}/unit{self.unit_id} ({self.state or 'unknown'})"


class InverterCommand(models.Model):
    """One remote start/shutdown/reset sent to an inverter behind a gateway.

    Append-only audit log: a row is created before the publish and only ever
    updated with the publish outcome and the logger's cmd/response. Nothing
    deletes these — PROTECT on the device keeps the history with it.

    A logger "success" means the Modbus write was acknowledged, NOT that the
    inverter reached the state; telemetry is the proof.
    """

    START, SHUTDOWN, RESET = "start", "shutdown", "reset"
    CMD_CHOICES = [(START, "Start"), (SHUTDOWN, "Shutdown"), (RESET, "Reset")]

    PENDING = "pending"              # row written, publish not attempted yet
    SENT = "sent"                    # broker accepted the publish (QoS 1 PUBACK)
    PUBLISH_FAILED = "publish_failed"
    SUCCESS = "success"              # logger reported the Modbus write acked
    FAILED = "failed"                # logger reported failure / rejection
    STATUS_CHOICES = [
        (PENDING, "Pending"), (SENT, "Sent"), (PUBLISH_FAILED, "Publish failed"),
        (SUCCESS, "Success"), (FAILED, "Failed"),
    ]

    device = models.ForeignKey(Device, on_delete=models.PROTECT, related_name="commands")
    unit_id = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(247)]
    )
    site_id = models.CharField(max_length=64, default="default")
    cmd = models.CharField(max_length=16, choices=CMD_CHOICES)
    msgid = models.CharField(max_length=64, unique=True)
    topic = models.CharField(max_length=255)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="inverter_commands"
    )
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=PENDING, db_index=True)
    publish_error = models.TextField(blank=True, default="")
    response = models.JSONField(null=True, blank=True)
    responded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["device", "unit_id", "-created_at"])]

    def __str__(self):
        return f"{self.device.serial_number}/unit{self.unit_id} {self.cmd} {self.msgid} ({self.status})"


def _meter_decimal(help_text="", digits=12, places=2):
    return models.DecimalField(
        max_digits=digits, decimal_places=places, null=True, blank=True, help_text=help_text
    )


class MeterReading(models.Model):
    """One reading from an energy meter (e.g. Schneider EM6400) on the
    datalogger's RS485 bus, sent as MNRE `MS-<n>-0---<FIELD>` keys.

    Deliberately NOT a DeviceReading row. Every generation / site-power /
    aggregate query sums DeviceReading.power across a gateway's units, so a
    meter stored there would be counted as an extra inverter. The inverter
    (Modbus TCP) and the meter (RS485) are two parallel streams.

    Fields the inverter readings already have keep the SAME name and unit
    (voltage_a, voltage_ab, current_a, power_factor, grid_frequency, power,
    reactive_power, apparent_power) so the UI and any future code treat them
    alike. Only meter-specific points are new. Power-type values are stored in
    W / var / VA (MNRE sends kW / kvar / kVA); energy in kWh / kVAh.
    """

    device = models.ForeignKey(Device, on_delete=models.PROTECT, related_name="meter_readings")
    meter_id = models.PositiveSmallIntegerField(help_text="n in MS-<n>-0---… keys")
    meter_serial = models.CharField(max_length=64, blank=True, default="", help_text="ASN_22")
    timestamp = models.DateTimeField(db_index=True)
    timestamp_is_estimated = models.BooleanField(default=False)
    queued_offline = models.BooleanField(default=False)

    # ---- same points as DeviceReading -----------------------------------
    voltage_a = _meter_decimal("VRN (V)")
    voltage_b = _meter_decimal("VYN (V)")
    voltage_c = _meter_decimal("VBN (V)")
    voltage_ab = _meter_decimal("VRY (V)")
    voltage_bc = _meter_decimal("VYB (V)")
    voltage_ca = _meter_decimal("VBR (V)")
    current_a = _meter_decimal("IR (A)")
    current_b = _meter_decimal("IY (A)")
    current_c = _meter_decimal("IB (A)")
    power_factor = _meter_decimal("PF, total", digits=5, places=4)
    grid_frequency = _meter_decimal("FRQ (Hz)", digits=6)
    power = _meter_decimal("POW, total active power (W)")
    reactive_power = _meter_decimal("RPOW, total reactive power (var)")
    apparent_power = _meter_decimal("APOW, total apparent power (VA)")

    # ---- meter-only points ----------------------------------------------
    power_factor_a = _meter_decimal("PFR", digits=5, places=4)
    power_factor_b = _meter_decimal("PFY", digits=5, places=4)
    power_factor_c = _meter_decimal("PFB", digits=5, places=4)
    power_a = _meter_decimal("POWR (W)")
    power_b = _meter_decimal("POWY (W)")
    power_c = _meter_decimal("POWB (W)")
    reactive_power_a = _meter_decimal("RPOWR (var)")
    reactive_power_b = _meter_decimal("RPOWY (var)")
    reactive_power_c = _meter_decimal("RPOWB (var)")
    apparent_power_a = _meter_decimal("APOWR (VA)")
    apparent_power_b = _meter_decimal("APOWY (VA)")
    apparent_power_c = _meter_decimal("APOWB (VA)")
    energy_import_kwh = _meter_decimal("KWHIMP", digits=16, places=3)
    energy_export_kwh = _meter_decimal("KWHEXP", digits=16, places=3)
    energy_net_kwh = _meter_decimal("KWHNET", digits=16, places=3)
    apparent_energy_import_kvah = _meter_decimal("KVAHIMP", digits=16, places=3)
    apparent_energy_export_kvah = _meter_decimal("KVAHEXP", digits=16, places=3)
    apparent_energy_net_kvah = _meter_decimal("KVAHNET", digits=16, places=3)

    metrics = models.JSONField(default=dict, blank=True, help_text="Envelope and unmapped keys")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-timestamp"]
        constraints = [
            models.UniqueConstraint(
                fields=["device", "meter_id", "timestamp"], name="uniq_meter_reading"
            )
        ]
        indexes = [models.Index(fields=["device", "meter_id", "-timestamp"])]

    def __str__(self):
        return f"{self.device.serial_number}/meter{self.meter_id} @ {self.timestamp}"


# ---------------------------------------------------------------------------
# Firmware OTA (protocol and engine: devices/ota.py; worker: run_ota)
#
# Append-only like InverterCommand: releases, campaigns, jobs and events are
# never deleted, and every FK is PROTECT so history stays with the device.
# ---------------------------------------------------------------------------


class FirmwareRelease(models.Model):
    """One immutable firmware BIN. Size and SHA-256 are computed by the server
    from the uploaded bytes; the signature (if any) comes from the offline
    release-signing step and is passed through to the logger untouched."""

    product = models.CharField(max_length=64, default="SOLAR_DATALOGGER")
    hardware_revision = models.CharField(max_length=32, default="V1")
    version = models.CharField(max_length=32)
    firmware_id = models.CharField(max_length=128, unique=True)
    file_name = models.CharField(max_length=255, blank=True, default="")
    file_size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64, db_index=True)
    signature = models.TextField(blank=True, default="")
    # Version/project read out of the ESP-IDF app descriptor in the BIN, so a
    # mislabelled upload is visible before it reaches a logger.
    embedded_version = models.CharField(max_length=32, blank=True, default="")
    embedded_project = models.CharField(max_length=32, blank=True, default="")
    # Target chip from the image header (esp32s3, esp32, ...).
    chip = models.CharField(max_length=16, blank=True, default="")
    notes = models.TextField(blank=True, default="")
    data = models.BinaryField()
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="firmware_releases"
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["product", "hardware_revision", "version"], name="uniq_fw_release"
            )
        ]

    def __str__(self):
        return self.firmware_id


class FirmwareAsset(models.Model):
    """Other build outputs uploaded with a release (bootloader, partition
    table, ota_data_initial, signature, build info). Stored for the record and
    for USB/factory flashing; only the release's app image goes over the air."""

    APP = "app"
    BOOTLOADER = "bootloader"
    PARTITION_TABLE = "partition_table"
    OTA_DATA = "ota_data"
    MERGED_IMAGE = "merged_image"
    SIGNATURE = "signature"
    BUILD_INFO = "build_info"
    OTHER = "other"
    KIND_CHOICES = [(k, k.replace("_", " ").title()) for k in (
        APP, BOOTLOADER, PARTITION_TABLE, OTA_DATA, MERGED_IMAGE, SIGNATURE, BUILD_INFO, OTHER)]

    release = models.ForeignKey(FirmwareRelease, on_delete=models.PROTECT, related_name="assets")
    kind = models.CharField(max_length=24, choices=KIND_CHOICES)
    file_name = models.CharField(max_length=255)
    file_size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    data = models.BinaryField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]


class OtaCampaign(models.Model):
    """One rollout of a release to a set of loggers (all, or a selection)."""

    RUNNING, PAUSED, CANCELLED, COMPLETED = "running", "paused", "cancelled", "completed"
    STATUS_CHOICES = [
        (RUNNING, "Running"), (PAUSED, "Paused"),
        (CANCELLED, "Cancelled"), (COMPLETED, "Completed"),
    ]

    name = models.CharField(max_length=128, blank=True, default="")
    release = models.ForeignKey(FirmwareRelease, on_delete=models.PROTECT, related_name="campaigns")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=RUNNING, db_index=True)
    chunk_size = models.PositiveIntegerField(
        default=4096, validators=[MinValueValidator(256), MaxValueValidator(65536)]
    )
    # How many loggers download at once. Each one is stop-and-wait on its own.
    max_parallel = models.PositiveSmallIntegerField(
        default=5, validators=[MinValueValidator(1), MaxValueValidator(500)]
    )
    skip_if_current = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="ota_campaigns"
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name or self.release.firmware_id} ({self.status})"


class OtaJob(models.Model):
    """One logger inside a campaign: its own session and transfer state."""

    QUEUED = "queued"
    REQUESTED = "requested"        # START_UPDATE + metadata sent, waiting READY
    DOWNLOADING = "downloading"    # chunks flowing, stop-and-wait
    VERIFYING = "verifying"        # all chunks ACKed; device checks hash/signature
    INSTALLING = "installing"
    REBOOTING = "rebooting"
    SUCCESS = "success"
    ROLLBACK = "rollback"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"            # already on the release version
    STATE_CHOICES = [(s, s.title()) for s in (
        QUEUED, REQUESTED, DOWNLOADING, VERIFYING, INSTALLING, REBOOTING,
        SUCCESS, ROLLBACK, FAILED, CANCELLED, SKIPPED,
    )]
    TRANSFER_STATES = (REQUESTED, DOWNLOADING)
    POST_TRANSFER_STATES = (VERIFYING, INSTALLING, REBOOTING)
    ACTIVE_STATES = TRANSFER_STATES + POST_TRANSFER_STATES
    FINAL_STATES = (SUCCESS, ROLLBACK, FAILED, CANCELLED, SKIPPED)

    campaign = models.ForeignKey(OtaCampaign, on_delete=models.PROTECT, related_name="jobs")
    device = models.ForeignKey(Device, on_delete=models.PROTECT, related_name="ota_jobs")
    state = models.CharField(max_length=16, choices=STATE_CHOICES, default=QUEUED, db_index=True)
    session_id = models.PositiveBigIntegerField(null=True, blank=True, db_index=True)
    total_chunks = models.PositiveIntegerField(default=0)
    # Chunks the logger has ACKed (= index of the next chunk to send).
    next_chunk = models.PositiveIntegerField(default=0)
    resends = models.PositiveIntegerField(default=0)
    attempt = models.PositiveSmallIntegerField(default=0)
    from_version = models.CharField(max_length=32, blank=True, default="")
    reported_version = models.CharField(max_length=32, blank=True, default="")
    error = models.TextField(blank=True, default="")
    started_at = models.DateTimeField(null=True, blank=True)
    last_activity_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["campaign_id", "id"]
        constraints = [
            models.UniqueConstraint(fields=["campaign", "device"], name="uniq_ota_job")
        ]

    @property
    def progress(self) -> float:
        if self.state == self.SUCCESS:
            return 100.0
        if not self.total_chunks:
            return 0.0
        return round(100.0 * self.next_chunk / self.total_chunks, 1)

    def __str__(self):
        return f"{self.device.serial_number} {self.state} {self.next_chunk}/{self.total_chunks}"


class OtaEvent(models.Model):
    """Audit trail for a job: state changes, resends, device messages, errors."""

    job = models.ForeignKey(OtaJob, on_delete=models.PROTECT, related_name="events")
    at = models.DateTimeField(auto_now_add=True, db_index=True)
    kind = models.CharField(max_length=24)
    message = models.TextField(blank=True, default="")
    detail = models.JSONField(null=True, blank=True)

    class Meta:
        ordering = ["at", "id"]
