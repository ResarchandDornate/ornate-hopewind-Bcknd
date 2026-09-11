"""Service layer for MQTT telemetry processing.

Pure functions for validating and normalising device payloads before they are
persisted. Keeping the logic here means the MQTT callback and the queue worker
share one implementation instead of two copies drifting apart.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

from django.conf import settings

logger = logging.getLogger(__name__)

# Two topic shapes are accepted, because two device families publish here:
#
#   device/<serial>/data                      - this portal's own shape
#   IIOT-1/Ongridrooftop/<IMEI>/data/pub      - the MNRE spec the existing
#                                               Ornate fleet already uses
#
# Matching both means one broker subscription serves both, instead of the
# existing fleet needing a firmware change to be visible in this portal.
TOPIC_PATTERNS = [
    re.compile(r"(?:^|/)device/([^/]+)/data(?:/|$)"),
    re.compile(r"(?:^|/)Ongridrooftop/([^/]+)/(?:data|heartbeat)/pub(?:/|$)", re.IGNORECASE),
]

# Kept for callers that import it by name.
TOPIC_REGEX = TOPIC_PATTERNS[0]

NOT_SYNCED = "not synced"

# Fields the raw payload may carry that already have dedicated columns — any
# OTHER key is preserved verbatim in DeviceReading.metrics rather than dropped.
KNOWN_PAYLOAD_KEYS = {
    # AC summary
    "VG", "IG", "VPV", "IPV", "V", "I", "voltage", "current",
    "POWER", "Power", "power", "active_power", "P",
    # AC line-to-line (utility three-phase inverters measure phase-to-phase)
    "Uab", "Ubc", "Uca", "UAB", "UBC", "UCA",
    "voltage_ab", "voltage_bc", "voltage_ca",
    # AC per phase
    "Ua", "Ub", "Uc", "UA", "UB", "UC",
    "voltage_a", "voltage_b", "voltage_c",
    "Ia", "Ib", "Ic", "IA", "IB", "IC",
    "current_a", "current_b", "current_c",
    "F", "freq", "frequency", "grid_frequency",
    "Q", "reactive_power", "S", "apparent_power",
    "PF", "pf", "power_factor",
    # DC / strings
    "strings", "pv_strings", "mppt", "mppt_inputs",
    "total_dc_power", "Pdc", "dc_power",
    "active_faults", "active_alarms", "fault_words", "co2_kg",
    # Energy and runtime counters
    "E_today", "e_today", "today_energy", "today_energy_kwh",
    "E_total", "e_total", "total_energy", "total_energy_kwh",
    "h_today", "today_runtime", "today_runtime_hours",
    "h_total", "total_runtime", "total_runtime_hours",
    # Health
    "temp", "TEMP", "temperature", "hum", "humidity",
    "T_inv", "internal_temp", "internal_temperature",
    "T_heatsink", "heatsink_temp", "heatsink_temperature",
    "Riso", "insulation_resistance", "I_leak", "leakage_current",
    "eff", "efficiency", "status", "device_status",
    # Envelope
    "grid_connected", "fault_bitmask", "hw_fault",
    "timestamp", "queued_offline", "device_id", "serial_number",
    "inverter_id", "unit", "unit_id", "slave_id",
}

# PV string keys look like PV1_V / PV1_I / PV1_P (or pv1_v ...). Matched by
# pattern rather than listed, since string count varies by inverter model.
PV_STRING_KEY = re.compile(r"^pv(\d{1,2})_(v|i|p)$", re.IGNORECASE)
# MPPT channels use MPPT1_V / MPPT1_P (no current register on this protocol).
MPPT_KEY = re.compile(r"^mppt(\d{1,2})_(v|p)$", re.IGNORECASE)


def parse_pv_strings(data: Dict[str, Any]) -> list:
    """Collect per-string DC values into an ordered list.

    Two payload shapes are accepted, because firmware differs:
      1. A ready-made list under "strings"/"pv_strings":
         [{"voltage": 370.2, "current": 3.1}, ...]
      2. Flat keys: {"PV1_V": 370.2, "PV1_I": 3.1, "PV2_V": ...}

    Power is taken as reported, otherwise derived as V x I — a string whose
    voltage and current are known but whose power is not should still chart.
    """
    supplied = data.get("strings") or data.get("pv_strings")
    if isinstance(supplied, list):
        strings = []
        for index, entry in enumerate(supplied, start=1):
            if not isinstance(entry, dict):
                continue
            voltage = _as_float(_first_present(entry, "voltage", "v", "V"), None)
            current = _as_float(_first_present(entry, "current", "i", "I"), None)
            power = _as_float(_first_present(entry, "power", "p", "P"), None)
            if power is None and voltage is not None and current is not None:
                power = voltage * current
            strings.append(
                {
                    "index": entry.get("index", index),
                    "voltage": voltage,
                    "current": current,
                    "power": round(power, 2) if power is not None else None,
                }
            )
        return strings

    by_index: Dict[int, Dict[str, Any]] = {}
    for key, value in data.items():
        match = PV_STRING_KEY.match(str(key))
        if not match:
            continue
        index = int(match.group(1))
        slot = by_index.setdefault(index, {"index": index})
        slot[{"v": "voltage", "i": "current", "p": "power"}[match.group(2).lower()]] = _as_float(
            value, None
        )

    strings = []
    for index in sorted(by_index):
        entry = by_index[index]
        voltage, current = entry.get("voltage"), entry.get("current")
        power = entry.get("power")
        if power is None and voltage is not None and current is not None:
            power = voltage * current
        strings.append(
            {
                "index": index,
                "voltage": voltage,
                "current": current,
                "power": round(power, 2) if power is not None else None,
            }
        )
    return strings


def parse_mppt_channels(data: Dict[str, Any]) -> list:
    """Collect per-MPPT voltage and power.

    Accepts a ready-made "mppt" list, or flat MPPT1_V / MPPT1_P keys. Unlike
    strings, an MPPT channel has no current register on the Hopewind, so
    current is only derived when both voltage and power are present - never
    invented from one of them.
    """
    supplied = data.get("mppt") or data.get("mppt_inputs")
    entries = []

    if isinstance(supplied, list):
        for position, entry in enumerate(supplied, start=1):
            if not isinstance(entry, dict):
                continue
            entries.append(
                {
                    "index": entry.get("index", position),
                    "voltage": _as_float(_first_present(entry, "voltage", "v", "V"), None),
                    "power": _as_float(_first_present(entry, "power", "p", "P"), None),
                }
            )
    else:
        by_index: Dict[int, Dict[str, Any]] = {}
        for key, value in data.items():
            match = MPPT_KEY.match(str(key))
            if not match:
                continue
            index = int(match.group(1))
            slot = by_index.setdefault(index, {"index": index})
            slot[{"v": "voltage", "p": "power"}[match.group(2).lower()]] = _as_float(value, None)
        entries = [by_index[index] for index in sorted(by_index)]

    for entry in entries:
        voltage, power = entry.get("voltage"), entry.get("power")
        entry["current"] = round(power / voltage, 2) if voltage and power else None
    return entries


def device_timezone() -> ZoneInfo:
    """Timezone the firmware stamps readings in — a firmware contract, not a
    user preference, so it lives in settings rather than being guessed."""
    return ZoneInfo(getattr(settings, "DEVICE_TIMEZONE", "Asia/Kolkata"))


def parse_device_timestamp(ts: Any) -> Optional[datetime]:
    """Parse the device's local timestamp string into an aware datetime.

    Returns None when the clock has not synced (the 'not synced' sentinel) or
    the value is missing/unparseable — the caller then stores the reading under
    arrival time and flags it. With USE_TZ the aware datetime is stored as UTC,
    so (device, timestamp) stays canonical for de-duplicating backlog resends
    and QoS-1 redeliveries.
    """
    if not ts or str(ts).strip().lower() == NOT_SYNCED:
        return None
    raw = str(ts).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            naive = datetime.strptime(raw, fmt)
        except (TypeError, ValueError):
            continue
        return naive.replace(tzinfo=device_timezone())
    return None


@dataclass
class NormalizedReading:
    """Strongly-typed representation of a single device reading."""

    device_id: str
    voltage: Decimal
    current: Decimal
    power: Decimal
    dc_voltage: Optional[Decimal]
    dc_current: Optional[Decimal]
    temperature: Optional[float]
    humidity: Optional[float]
    grid_connected: bool
    power_factor: Optional[Decimal]
    fault_bitmask: Optional[str]
    hw_fault: bool
    timestamp: Any  # aware datetime, or None when the device clock is unsynced
    # --- three-phase AC detail ---
    voltage_a: Optional[Decimal] = None
    voltage_b: Optional[Decimal] = None
    voltage_c: Optional[Decimal] = None
    current_a: Optional[Decimal] = None
    current_b: Optional[Decimal] = None
    current_c: Optional[Decimal] = None
    voltage_ab: Optional[Decimal] = None
    voltage_bc: Optional[Decimal] = None
    voltage_ca: Optional[Decimal] = None
    mppt_inputs: list = field(default_factory=list)
    active_faults: list = field(default_factory=list)
    active_alarms: list = field(default_factory=list)
    fault_words: dict = field(default_factory=dict)
    grid_frequency: Optional[Decimal] = None
    reactive_power: Optional[Decimal] = None
    apparent_power: Optional[Decimal] = None
    # --- DC side ---
    total_dc_power: Optional[Decimal] = None
    pv_strings: list = field(default_factory=list)
    # --- counters ---
    today_energy_kwh: Optional[Decimal] = None
    total_energy_kwh: Optional[Decimal] = None
    today_runtime_hours: Optional[Decimal] = None
    total_runtime_hours: Optional[Decimal] = None
    # --- health ---
    internal_temperature: Optional[float] = None
    heatsink_temperature: Optional[float] = None
    insulation_resistance: Optional[Decimal] = None
    leakage_current: Optional[Decimal] = None
    efficiency: Optional[Decimal] = None
    device_status: Optional[str] = None
    # Modbus slave address behind a gateway; 0 for direct MQTT publishers.
    inverter_id: int = 0
    queued_offline: bool = False
    metrics: Dict[str, Any] = field(default_factory=dict)


def generate_message_id() -> str:
    """Unique id for correlating a message across logs."""
    return str(uuid.uuid4())


def extract_device_id(topic: str, payload: Dict[str, Any]) -> Optional[str]:
    """Pull the device serial from the MQTT topic, falling back to the payload."""
    for pattern in TOPIC_PATTERNS:
        match = pattern.search(topic or "")
        if match:
            return match.group(1)
    if isinstance(payload, dict):
        for key in ("device_id", "serial_number", "IMEI", "imei"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def _as_float(value: Any, default: Optional[float] = 0.0) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_unit_address(value: Any) -> Optional[int]:
    """Coerce a Modbus slave address to an int in 1-247, else None.

    Accepts the string form ("3") that JSON-from-firmware often carries, and
    rejects 0 and 248+ — both are outside the protocol's addressable range, so
    storing them would put a value in the column that can never match a real
    unit on the bus.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        unit = int(value)
    except (TypeError, ValueError):
        return None
    return unit if 1 <= unit <= 247 else None


def _dec(value: Any, places: int = 2) -> Optional[Decimal]:
    """Float -> Decimal for a nullable model field. None stays None, so a
    parameter the device does not report reads as "no data" rather than zero."""
    if value is None:
        return None
    try:
        return Decimal(f"{float(value):.{places}f}")
    except (TypeError, ValueError):
        return None


def _first_present(data: Dict[str, Any], *keys):
    """First key actually present in the payload, so an explicit 0 is honoured
    instead of falling through to the next candidate the way `or` would."""
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


def validate_message(data: Dict[str, Any]) -> Dict[str, Any]:
    """Coerce a raw device payload into stable internal field names.

    Never raises on a bad individual value — a garbage number becomes its
    default so one malformed field cannot cost the whole reading.
    """
    cleaned: Dict[str, Any] = {}

    cleaned["VG"] = _as_float(_first_present(data, "VG", "V", "voltage"), 0.0)
    cleaned["IG"] = _as_float(_first_present(data, "IG", "I", "current"), 0.0)
    cleaned["VPV"] = _as_float(_first_present(data, "VPV"), None)
    cleaned["IPV"] = _as_float(_first_present(data, "IPV"), None)
    cleaned["POWER"] = _as_float(_first_present(data, "POWER", "Power", "power"), 0.0)
    cleaned["TEMP"] = _as_float(_first_present(data, "temp", "TEMP", "temperature"), None)
    cleaned["HUM"] = _as_float(_first_present(data, "hum", "humidity"), None)
    cleaned["PF"] = _as_float(_first_present(data, "PF", "pf", "power_factor"), None)

    # ---- Three-phase AC detail. Absent keys stay None so a single-phase
    # device does not get invented B/C phases reading zero. ----
    cleaned["UA"] = _as_float(_first_present(data, "Ua", "UA", "voltage_a"), None)
    cleaned["UB"] = _as_float(_first_present(data, "Ub", "UB", "voltage_b"), None)
    cleaned["UC"] = _as_float(_first_present(data, "Uc", "UC", "voltage_c"), None)
    cleaned["IA"] = _as_float(_first_present(data, "Ia", "IA", "current_a"), None)
    cleaned["IB"] = _as_float(_first_present(data, "Ib", "IB", "current_b"), None)
    cleaned["IC"] = _as_float(_first_present(data, "Ic", "IC", "current_c"), None)
    cleaned["UAB"] = _as_float(_first_present(data, "Uab", "UAB", "voltage_ab"), None)
    cleaned["UBC"] = _as_float(_first_present(data, "Ubc", "UBC", "voltage_bc"), None)
    cleaned["UCA"] = _as_float(_first_present(data, "Uca", "UCA", "voltage_ca"), None)
    cleaned["FREQ"] = _as_float(_first_present(data, "F", "freq", "frequency", "grid_frequency"), None)
    cleaned["Q"] = _as_float(_first_present(data, "Q", "reactive_power"), None)
    cleaned["S"] = _as_float(_first_present(data, "S", "apparent_power"), None)

    # ---- DC side ----
    cleaned["PDC"] = _as_float(_first_present(data, "Pdc", "dc_power", "total_dc_power"), None)
    cleaned["STRINGS"] = parse_pv_strings(data)
    # MPPT channels are a separate structure from strings: a tracker reports
    # voltage and power, a string reports current. Keeping them apart is what
    # lets the UI say "MPPT3 is down" rather than guessing.
    cleaned["MPPT"] = parse_mppt_channels(data)
    # Fault/alarm labels already decoded by the gateway. Decoding needs the
    # bit map, which lives with the protocol module; re-deriving it here would
    # be a second copy free to drift.
    cleaned["ACTIVE_FAULTS"] = list(data.get("active_faults") or [])
    cleaned["ACTIVE_ALARMS"] = list(data.get("active_alarms") or [])
    cleaned["FAULT_WORDS"] = dict(data.get("fault_words") or {})

    # ---- Device-reported energy and runtime counters ----
    cleaned["E_TODAY"] = _as_float(
        _first_present(data, "E_today", "e_today", "today_energy", "today_energy_kwh"), None
    )
    cleaned["E_TOTAL"] = _as_float(
        _first_present(data, "E_total", "e_total", "total_energy", "total_energy_kwh"), None
    )
    cleaned["H_TODAY"] = _as_float(
        _first_present(data, "h_today", "today_runtime", "today_runtime_hours"), None
    )
    cleaned["H_TOTAL"] = _as_float(
        _first_present(data, "h_total", "total_runtime", "total_runtime_hours"), None
    )

    # ---- Health ----
    cleaned["T_INT"] = _as_float(
        _first_present(data, "T_inv", "internal_temp", "internal_temperature"), None
    )
    cleaned["T_HEATSINK"] = _as_float(
        _first_present(data, "T_heatsink", "heatsink_temp", "heatsink_temperature"), None
    )
    cleaned["RISO"] = _as_float(_first_present(data, "Riso", "insulation_resistance"), None)
    cleaned["I_LEAK"] = _as_float(_first_present(data, "I_leak", "leakage_current"), None)
    cleaned["EFF"] = _as_float(_first_present(data, "eff", "efficiency"), None)

    raw_state = _first_present(data, "status", "device_status")
    cleaned["DEVICE_STATUS"] = str(raw_state)[:50] if raw_state is not None else None

    # Modbus slave address of the inverter behind a gateway. Out-of-range or
    # unparseable values become None rather than failing the reading — the same
    # rule every other field here follows, and a bad address is no reason to
    # lose otherwise good telemetry.
    cleaned["INVERTER_ID"] = _as_unit_address(
        _first_present(data, "inverter_id", "unit", "unit_id", "slave_id")
    )

    # Explicit grid/link flag when the firmware sends one; None means "fall back
    # to the voltage heuristic in normalize_reading".
    raw_grid = data.get("grid_connected")
    if raw_grid is None:
        cleaned["GRID_CONNECTED"] = None
    else:
        try:
            cleaned["GRID_CONNECTED"] = bool(int(raw_grid))
        except (TypeError, ValueError):
            cleaned["GRID_CONNECTED"] = bool(raw_grid)

    raw_mask = data.get("fault_bitmask")
    cleaned["FAULT_BITMASK"] = str(raw_mask) if raw_mask is not None else None

    try:
        cleaned["HW_FAULT"] = bool(int(data.get("hw_fault", 0)))
    except (TypeError, ValueError):
        cleaned["HW_FAULT"] = bool(data.get("hw_fault"))

    # The device's own reading time — do NOT substitute arrival time here;
    # backlog points legitimately carry an older reading time.
    cleaned["timestamp"] = data.get("timestamp")

    # Backlog flag is present (not truthy) only on offline-queued points.
    cleaned["queued_offline"] = "queued_offline" in data

    # Everything the schema does not model, kept rather than discarded.
    cleaned["EXTRA"] = {k: v for k, v in data.items() if k not in KNOWN_PAYLOAD_KEYS}

    return cleaned


def normalize_reading(device_id: str, cleaned: Dict[str, Any]) -> NormalizedReading:
    """Turn a cleaned payload into the typed reading the models expect.

    Power rule: trust the device's reported power when it sends one, otherwise
    derive it as V x I.
    """
    vg = cleaned.get("VG") or 0.0
    ig = cleaned.get("IG") or 0.0
    vpv = cleaned.get("VPV")
    ipv = cleaned.get("IPV")

    reported_power = cleaned.get("POWER") or 0.0
    power = reported_power if reported_power > 0 else vg * ig

    grid_connected = cleaned.get("GRID_CONNECTED")
    if grid_connected is None:
        # Heuristic fallback for firmware that predates the explicit flag.
        grid_connected = vg > 200

    pf = cleaned.get("PF")

    # Per-reading detail is debug-level on purpose: at fleet scale this fires
    # thousands of times a minute, and an INFO-level line here would bury every
    # batch summary the worker prints.
    logger.debug(
        "NORMALIZED | device=%s V=%.2f I=%.2f DC_V=%s DC_I=%s POWER=%.2f "
        "PF=%s GRID=%s FAULTS=%s HW_FAULT=%s",
        device_id, vg, ig, vpv, ipv, power, pf, grid_connected,
        cleaned.get("FAULT_BITMASK"), cleaned.get("HW_FAULT"),
    )

    strings = cleaned.get("STRINGS") or []
    total_dc = cleaned.get("PDC")
    if total_dc is None and strings:
        # Derive the DC total from the strings when the device reports the parts
        # but not the sum, so the DC/AC comparison still works.
        string_powers = [s["power"] for s in strings if s.get("power") is not None]
        if string_powers:
            total_dc = sum(string_powers)
    if total_dc is None and vpv is not None and ipv is not None:
        total_dc = vpv * ipv

    efficiency = cleaned.get("EFF")
    if efficiency is None and total_dc and total_dc > 0:
        # Only ever derived from a real DC figure — computing it against a zero
        # or missing DC input would report a meaningless 0% at night.
        efficiency = min(power / total_dc * 100.0, 999.99)

    return NormalizedReading(
        device_id=device_id,
        voltage=Decimal(f"{vg:.2f}"),
        current=Decimal(f"{ig:.2f}"),
        power=Decimal(f"{power:.2f}"),
        dc_voltage=Decimal(f"{vpv:.2f}") if vpv is not None else None,
        dc_current=Decimal(f"{ipv:.2f}") if ipv is not None else None,
        temperature=cleaned.get("TEMP"),
        humidity=cleaned.get("HUM"),
        grid_connected=bool(grid_connected),
        power_factor=Decimal(f"{pf:.4f}") if pf is not None else None,
        fault_bitmask=cleaned.get("FAULT_BITMASK"),
        hw_fault=bool(cleaned.get("HW_FAULT", False)),
        timestamp=parse_device_timestamp(cleaned.get("timestamp")),
        voltage_a=_dec(cleaned.get("UA")),
        voltage_b=_dec(cleaned.get("UB")),
        voltage_c=_dec(cleaned.get("UC")),
        current_a=_dec(cleaned.get("IA")),
        current_b=_dec(cleaned.get("IB")),
        current_c=_dec(cleaned.get("IC")),
        voltage_ab=_dec(cleaned.get("UAB")),
        voltage_bc=_dec(cleaned.get("UBC")),
        voltage_ca=_dec(cleaned.get("UCA")),
        mppt_inputs=cleaned.get("MPPT") or [],
        active_faults=cleaned.get("ACTIVE_FAULTS") or [],
        active_alarms=cleaned.get("ACTIVE_ALARMS") or [],
        fault_words=cleaned.get("FAULT_WORDS") or {},
        grid_frequency=_dec(cleaned.get("FREQ")),
        reactive_power=_dec(cleaned.get("Q")),
        apparent_power=_dec(cleaned.get("S")),
        total_dc_power=_dec(total_dc),
        pv_strings=strings,
        today_energy_kwh=_dec(cleaned.get("E_TODAY"), 3),
        total_energy_kwh=_dec(cleaned.get("E_TOTAL"), 3),
        today_runtime_hours=_dec(cleaned.get("H_TODAY")),
        total_runtime_hours=_dec(cleaned.get("H_TOTAL")),
        internal_temperature=cleaned.get("T_INT"),
        heatsink_temperature=cleaned.get("T_HEATSINK"),
        insulation_resistance=_dec(cleaned.get("RISO")),
        leakage_current=_dec(cleaned.get("I_LEAK"), 3),
        efficiency=_dec(efficiency),
        device_status=cleaned.get("DEVICE_STATUS"),
        # 0, not None: inverter_id is part of the reading's unique key and the
        # column is non-nullable. A device with no Modbus bus behind it sits at 0.
        inverter_id=cleaned.get("INVERTER_ID") or 0,
        queued_offline=bool(cleaned.get("queued_offline", False)),
        metrics=cleaned.get("EXTRA") or {},
    )


def should_save_message(_: Dict[str, Any]) -> bool:
    """Hook for filtering, deduplication or rate limiting. Always True today —
    it exists so the MQTT callback has one obvious place to grow a policy."""
    return True


def build_reading_defaults(normalized: NormalizedReading) -> Dict[str, Any]:
    """Columns to write, EXCLUDING the (device, timestamp) lookup key."""
    return {
        "voltage": normalized.voltage,
        "current": normalized.current,
        "power": normalized.power,
        "dc_voltage": normalized.dc_voltage,
        "dc_current": normalized.dc_current,
        "temperature": normalized.temperature,
        "humidity": normalized.humidity,
        "grid_connected": normalized.grid_connected,
        "power_factor": normalized.power_factor,
        "fault_bitmask": normalized.fault_bitmask,
        "hw_fault": normalized.hw_fault,
        "voltage_a": normalized.voltage_a,
        "voltage_b": normalized.voltage_b,
        "voltage_c": normalized.voltage_c,
        "current_a": normalized.current_a,
        "current_b": normalized.current_b,
        "current_c": normalized.current_c,
        "voltage_ab": normalized.voltage_ab,
        "voltage_bc": normalized.voltage_bc,
        "voltage_ca": normalized.voltage_ca,
        "mppt_inputs": normalized.mppt_inputs,
        "active_faults": normalized.active_faults,
        "active_alarms": normalized.active_alarms,
        "fault_words": normalized.fault_words,
        "grid_frequency": normalized.grid_frequency,
        "reactive_power": normalized.reactive_power,
        "apparent_power": normalized.apparent_power,
        "total_dc_power": normalized.total_dc_power,
        "pv_strings": normalized.pv_strings,
        "today_energy_kwh": normalized.today_energy_kwh,
        "total_energy_kwh": normalized.total_energy_kwh,
        "today_runtime_hours": normalized.today_runtime_hours,
        "total_runtime_hours": normalized.total_runtime_hours,
        "internal_temperature": normalized.internal_temperature,
        "heatsink_temperature": normalized.heatsink_temperature,
        "insulation_resistance": normalized.insulation_resistance,
        "leakage_current": normalized.leakage_current,
        "efficiency": normalized.efficiency,
        "device_status": normalized.device_status,
        "inverter_id": normalized.inverter_id or 0,
        "metrics": normalized.metrics,
        "queued_offline": normalized.queued_offline,
    }


def get_or_create_device(device_id: str):
    """Resolve a serial number to a Device, auto-provisioning on first sight.

    A device that shows up on the broker before anyone registered it in the
    portal still gets its data stored — under a system owner, ready to be
    reassigned — rather than having its readings dropped on the floor.
    """
    import os

    from django.contrib.auth import get_user_model

    from .models import Device, Manufacturer

    try:
        return Device.objects.get(serial_number=device_id)
    except Device.DoesNotExist:
        pass

    User = get_user_model()
    system_email = os.getenv("SYSTEM_USER_EMAIL", "system@krishnabox.local")

    system_user, created = User.objects.get_or_create(
        email=system_email,
        defaults={
            "is_active": True,
            "is_verified": True,
            "role": User.ADMIN,
            "department": "System",
        },
    )
    if created:
        # No usable password — this account exists to own orphaned devices, not
        # to be logged into.
        system_user.set_unusable_password()
        system_user.save(update_fields=["password"])

    manufacturer, _ = Manufacturer.objects.get_or_create(
        company_name=os.getenv("DEFAULT_MANUFACTURER", "Unknown Manufacturer"),
    )

    device = Device.objects.create(
        user=system_user,
        manufacturer=manufacturer,
        serial_number=device_id,
        name=f"Device {device_id}",
    )
    logger.info("Auto-provisioned device from telemetry | device_id=%s", device_id)
    return device


def build_reading_instance(device, normalized: NormalizedReading):
    """Build an UNSAVED DeviceReading for `normalized`.

    The bulk-friendly counterpart to update_or_create()-per-point: the worker
    collects many of these across a whole batch and issues ONE
    bulk_create(update_conflicts=True) instead of a round-trip per reading.

    A device with an unsynced clock still gets a row — under arrival time,
    flagged timestamp_is_estimated. Returns (instance, is_estimated).
    """
    from django.utils import timezone

    from .models import DeviceReading

    is_estimated = normalized.timestamp is None
    ts = timezone.now() if is_estimated else normalized.timestamp

    defaults = build_reading_defaults(normalized)
    defaults["timestamp_is_estimated"] = is_estimated

    return DeviceReading(device=device, timestamp=ts, **defaults), is_estimated
