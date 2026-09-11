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
    def is_online(self):
        last_seen = self.last_seen_at
        if not last_seen:
            return False
        window = getattr(settings, "DEVICE_ONLINE_WINDOW_MINUTES", 15)
        return last_seen >= timezone.now() - timedelta(minutes=window)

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
        window = getattr(settings, "DEVICE_ONLINE_WINDOW_MINUTES", 15)
        cutoff = timezone.now() - timedelta(minutes=window)

        last = self.last_ingest_at
        if last is None:
            # Devices that have not ingested since the tracking fields existed
            # fall back to reading-time freshness.
            latest = self._latest_reading()
            return "live" if (latest and latest.timestamp >= cutoff) else "offline"

        if last < cutoff:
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

    voltage = models.DecimalField(
        max_digits=10, decimal_places=2, validators=[MinValueValidator(0.0)]
    )
    current = models.DecimalField(
        max_digits=10, decimal_places=2, validators=[MinValueValidator(0.0)]
    )
    power = models.DecimalField(max_digits=12, decimal_places=2)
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
