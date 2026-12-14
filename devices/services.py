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
    # Schema v2: ornate/<site>/<gw_serial>/inv/<unit>/data. Identity is in the
    # TOPIC, not the payload — the gateway serial is the device, the unit is the
    # Modbus slave behind it (captured separately by V2_DATA_TOPIC below).
    re.compile(r"^ornate/[^/]+/([^/]+)/inv/\d+/data$"),
    # MNRE draft annexure-2: ornate/<site>/<gw_serial>/mnre/data. One message
    # carries every inverter behind the gateway as IG-<n>-... key blocks.
    re.compile(r"^ornate/[^/]+/([^/]+)/mnre/data$"),
    # RS485 energy meter on its own topic (same MNRE MS- keys).
    re.compile(r"^ornate/[^/]+/([^/]+)/meter/data$"),
]

# ── Schema v2 (UnityESS datalogger firmware v1.4+) ───────────────────────────
# One inverter per message; three topic shapes. Routing is by TOPIC and never
# by payload shape — per the contract, "a topic you cannot parse is a schema
# change you have not deployed for: log it and drop it, never guess".
V2_DATA_TOPIC = re.compile(r"^ornate/([^/]+)/([^/]+)/inv/(\d+)/data$")
V2_INV_STATUS_TOPIC = re.compile(r"^ornate/([^/]+)/([^/]+)/inv/(\d+)/status$")
V2_GW_STATUS_TOPIC = re.compile(r"^ornate/([^/]+)/([^/]+)/status$")

# v2 key -> the key validate_message() already understands. Only renames live
# here; units already match (p/q/pdc are W/var/W in v2, same as this backend).
#
# Deliberately NOT mapped, because they need real handling rather than a rename:
#   sc/mv/mp  positional arrays — see v2_to_internal()
#   fw/aw     raw fault words   — see v2_to_internal()
#   ts        epoch int, not a datetime string
#   ef        fraction 0..1, scaled to percent in normalize_reading()
#   tup/tdn   carry a commissioning offset; need tz_off from the status topic
V2_KEY_MAP = {
    "uab": "Uab", "ubc": "Ubc", "uca": "Uca",
    "ia": "Ia", "ib": "Ib", "ic": "Ic",
    "p": "power", "q": "reactive_power", "pf": "PF", "f": "F",
    "ti": "internal_temperature", "gc": "grid_connected",
    "ed": "today_energy_kwh", "et": "total_energy_kwh",
    "hd": "today_runtime_hours", "ht": "total_runtime_hours",
    "co2": "co2_kg", "pdc": "total_dc_power", "ef": "efficiency",
    "id": "inverter_id", "qo": "queued_offline",
}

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


def is_v2_payload(data: Any) -> bool:
    """v2 messages are always a single object carrying {"v": 2}."""
    return isinstance(data, dict) and data.get("v") == 2


def v2_to_internal(doc: Dict[str, Any], spm: Optional[int] = None) -> Dict[str, Any]:
    """Translate one schema-v2 telemetry body into this backend's key names.

    Three rules from the contract are load-bearing here:

      1. ABSENT IS NOT ZERO. Every lookup is a plain membership test — no
         `.get(k, 0)` anywhere. A key the device did not send stays absent, so
         it lands as NULL rather than a fabricated reading.
      2. null INSIDE AN ARRAY PRESERVES POSITION. sc[i] is always string i+1.
         Filtering nulls would attribute string 18's current to string 17
         permanently, and the numbers would still look plausible.
      3. UNKNOWN KEYS ARE IGNORED, not rejected — additive firmware changes do
         not bump "v", so an unknown key must never fail the message.

    `spm` (strings per MPPT) comes from the retained inverter-status topic and
    is what attaches a voltage to each string. Without it the currents are
    still valid and are kept; only their voltages stay unknown. Never guess it.
    """
    out: Dict[str, Any] = {}

    for v2_key, internal_key in V2_KEY_MAP.items():
        if v2_key in doc:                      # rule 1: presence, not truthiness
            out[internal_key] = doc[v2_key]

    # ts: epoch SECONDS (int), not the "YYYY-MM-DD HH:MM:SS" string v1 sent.
    # Absent means the device clock was unsynced — leave it absent so the
    # caller stamps arrival time and flags it estimated.
    if doc.get("ts") is not None:
        out["timestamp"] = datetime.fromtimestamp(doc["ts"], tz=ZoneInfo("UTC"))

    # fw[] = fault words 1-8, aw[] = alarm words 3-7. hw_fault is no longer
    # sent by the firmware because it is derivable: any non-zero fault word.
    # Alarms are warnings and deliberately do NOT set it.
    fw = doc.get("fw")
    if fw is not None:
        out["fault_words"] = {f"w{i + 1}": w for i, w in enumerate(fw)}
        out["hw_fault"] = 1 if any(fw) else 0
        out["active_faults"] = decode_fault_words(fw, FAULT_BITS, base=1)
    aw = doc.get("aw")
    if aw is not None:
        out["active_alarms"] = decode_fault_words(aw, ALARM_BITS, base=3)
    if doc.get("hf") is not None:              # backlog records carry the flag only
        out["hw_fault"] = doc["hf"]

    # MPPT: mv[] voltages and mp[] powers, positional and same length.
    mv, mp = doc.get("mv"), doc.get("mp")
    if mv is not None:
        out["mppt"] = [
            {
                "index": i + 1,
                "voltage": v,
                "power": mp[i] if mp is not None and i < len(mp) else None,
            }
            for i, v in enumerate(mv)
        ]

    # Strings: sc[] currents only — this inverter has NO per-string voltage
    # register. Strings paralleled onto one tracker share its voltage, which is
    # why spm is required to resolve it.
    sc = doc.get("sc")
    if sc is not None:
        strings = []
        for i, current in enumerate(sc):       # rule 2: index never shifts
            voltage = None
            if spm and mv:
                tracker = i // spm
                if tracker < len(mv):
                    voltage = mv[tracker]
            power = (voltage * current) if (voltage is not None and current is not None) else None
            strings.append(
                {"index": i + 1, "voltage": voltage, "current": current, "power": power}
            )
        out["strings"] = strings

    # st is a state bitfield, not a string — render the set bits by name so the
    # UI shows "Grid-connected running" rather than an opaque 8.
    if doc.get("st") is not None:
        out["status"] = ", ".join(decode_state_bits(doc["st"])) or str(doc["st"])

    # Rule 3: anything not recognised is preserved verbatim rather than dropped,
    # so a firmware that adds a key stays fully visible without a backend change.
    for key, value in doc.items():
        if key not in V2_KEY_MAP and key not in (
            "v", "ts", "fw", "aw", "hf", "mv", "mp", "sc", "st"
        ):
            out.setdefault(key, value)

    return out


# ── MNRE draft annexure-2 (SunSpec datalogger, OSL-DL-* gateways) ────────────
# Topic: ornate/<site>/<gw_serial>/mnre/data. Payload is one flat object: an
# envelope (TIMESTAMP, IMEI, backlog, ...) plus one block of keys per inverter,
# named IG-<inverter>-<sub>---<FIELD>, e.g. "IG-1-0---POW" (three-phase), or
# IS-<inverter>-... for single-phase SunSpec models. Units are MNRE's:
# kW / kVA / kvar / kWh, so power-type fields are scaled to W here to match
# every other column in this backend.
MNRE_DATA_TOPIC = re.compile(r"^ornate/([^/]+)/([^/]+)/mnre/data$")
MNRE_KEY = re.compile(r"^I[GS]-(\d+)-(\d+)-+([A-Za-z0-9_]+)$")
MNRE_DC_KEY = re.compile(r"^DC(V|I|KW)(\d{1,2})$")
MNRE_FAULT_KEY = re.compile(r"^FT(\d{1,2})$")

# MNRE field -> (internal key, multiplier). Only plain renames/rescales.
MNRE_FIELD_MAP = {
    "RPHV": ("Ua", 1), "YPHV": ("Ub", 1), "BPHV": ("Uc", 1),
    "RPHI": ("Ia", 1), "YPHI": ("Ib", 1), "BPHI": ("Ic", 1),
    "POW": ("power", 1000),             # kW  -> W
    "APOW": ("apparent_power", 1000),   # kVA -> VA
    "RPOW": ("reactive_power", 1000),   # kvar -> var
    "FREQ": ("F", 1), "PF": ("PF", 1),
    "TEMP": ("internal_temperature", 1),
    "TKWH": ("today_energy_kwh", 1),
    "LKWH": ("total_energy_kwh", 1),
}


def is_mnre_payload(topic: str, data: Any) -> bool:
    """Route on the topic; also accept the self-declared schema on any topic,
    so a gateway published to a slightly different path is still parsed
    rather than stored as an empty reading."""
    if MNRE_DATA_TOPIC.match(topic or "") or METER_DATA_TOPIC.match(topic or ""):
        return True
    if has_meter_keys(data):
        return True
    return isinstance(data, dict) and str(data.get("schema", "")).lower().startswith("mnre")


def mnre_to_internal(doc: Dict[str, Any]) -> list:
    """Split one MNRE annexure-2 message into one internal point per inverter.

    Same rules as v2: a null or missing value stays absent (never zero), and
    anything not mapped is kept in metrics rather than dropped.
    """
    envelope: Dict[str, Any] = {}
    blocks: Dict[int, Dict[str, Any]] = {}
    for key, value in doc.items():
        m = MNRE_KEY.match(str(key))
        if m:
            blocks.setdefault(int(m.group(1)), {})[m.group(3).upper()] = value
        elif MNRE_METER_KEY.match(str(key)) or key in MNRE_METER_ENVELOPE:
            continue                      # meter data — see mnre_meter_points()
        else:
            envelope[key] = value

    points = []
    for inverter, fields in sorted(blocks.items()):
        out: Dict[str, Any] = {}
        dc: Dict[int, Dict[str, Any]] = {}
        faults: Dict[str, Any] = {}
        extra: Dict[str, Any] = {}

        for name, value in fields.items():
            if name in MNRE_FIELD_MAP:
                if value is None:
                    continue                      # absent is not zero
                internal, scale = MNRE_FIELD_MAP[name]
                number = _as_float(value, None)
                if number is not None:
                    out[internal] = number * scale
                continue
            m = MNRE_DC_KEY.match(name)
            if m:
                slot = dc.setdefault(int(m.group(2)), {"index": int(m.group(2))})
                number = _as_float(value, None)
                if m.group(1) == "KW" and number is not None:
                    number *= 1000                # kW -> W
                slot[{"V": "voltage", "I": "current", "KW": "power"}[m.group(1)]] = number
                continue
            m = MNRE_FAULT_KEY.match(name)
            if m:
                faults[f"ft{m.group(1)}"] = value
                continue
            if name == "IST":
                if value is not None:
                    out["status"] = str(value)
                continue
            extra[f"mnre_{name.lower()}"] = value  # ASN_32, POWR/Y/B, TON, LON, ...

        if dc:
            # One entry per DC input. MNRE reports V, I and kW for each, so it
            # fills the string view; the same values seed the MPPT view.
            out["strings"] = [dc[i] for i in sorted(dc)]
            out["mppt"] = [
                {"index": i, "voltage": dc[i].get("voltage"), "power": dc[i].get("power")}
                for i in sorted(dc)
            ]
            powers = [e["power"] for e in out["strings"] if e.get("power") is not None]
            if powers:
                out["total_dc_power"] = sum(powers)
        if faults:
            out["fault_words"] = faults
            active = [f"{k.upper()}={v}" for k, v in sorted(faults.items()) if v not in (None, 0, "0")]
            out["active_faults"] = active
            out["hw_fault"] = 1 if active else 0

        out["inverter_id"] = inverter
        if envelope.get("TIMESTAMP"):
            out["timestamp"] = envelope["TIMESTAMP"]   # local time, DEVICE_TIMEZONE
        if envelope.get("backlog") in (True, 1, "1", "true", "True"):
            out["queued_offline"] = True
        for key, value in envelope.items():
            if key not in ("TIMESTAMP", "backlog"):
                out.setdefault(key, value)
        out.update(extra)
        points.append(out)
    return points


# ── MNRE energy meter (RS485, e.g. Schneider EM6400) ─────────────────────────
# Keys MS-<meter>-<sub>---<FIELD>, sent either in the same mnre/data message
# as the IG- inverter blocks or on their own (mnre/data or meter/data). They
# are stored in MeterReading, never DeviceReading — see that model.
MNRE_METER_KEY = re.compile(r"^MS-(\d+)-(\d+)-+([A-Za-z0-9_]+)$")
MNRE_METER_ENVELOPE = {"ASN_22", "MTDET"}
METER_DATA_TOPIC = re.compile(r"^ornate/([^/]+)/([^/]+)/meter/data$")

# MNRE meter field -> (MeterReading column, multiplier). kW/kvar/kVA -> W/var/VA.
MNRE_METER_FIELD_MAP = {
    "VRN": ("voltage_a", 1), "VYN": ("voltage_b", 1), "VBN": ("voltage_c", 1),
    "VRY": ("voltage_ab", 1), "VYB": ("voltage_bc", 1), "VBR": ("voltage_ca", 1),
    "IR": ("current_a", 1), "IY": ("current_b", 1), "IB": ("current_c", 1),
    "PF": ("power_factor", 1),
    "PFR": ("power_factor_a", 1), "PFY": ("power_factor_b", 1), "PFB": ("power_factor_c", 1),
    "FRQ": ("grid_frequency", 1),
    "POW": ("power", 1000),
    "POWR": ("power_a", 1000), "POWY": ("power_b", 1000), "POWB": ("power_c", 1000),
    "RPOW": ("reactive_power", 1000),
    "RPOWR": ("reactive_power_a", 1000), "RPOWY": ("reactive_power_b", 1000),
    "RPOWB": ("reactive_power_c", 1000),
    "APOW": ("apparent_power", 1000),
    "APOWR": ("apparent_power_a", 1000), "APOWY": ("apparent_power_b", 1000),
    "APOWB": ("apparent_power_c", 1000),
    "KWHIMP": ("energy_import_kwh", 1), "KWHEXP": ("energy_export_kwh", 1),
    "KWHNET": ("energy_net_kwh", 1),
    "KVAHIMP": ("apparent_energy_import_kvah", 1),
    "KVAHEXP": ("apparent_energy_export_kvah", 1),
    "KVAHNET": ("apparent_energy_net_kvah", 1),
}
# Decimal places per column, matching the model.
_METER_PLACES = {
    "power_factor": 4, "power_factor_a": 4, "power_factor_b": 4, "power_factor_c": 4,
    "energy_import_kwh": 3, "energy_export_kwh": 3, "energy_net_kwh": 3,
    "apparent_energy_import_kvah": 3, "apparent_energy_export_kvah": 3,
    "apparent_energy_net_kvah": 3,
}


def has_meter_keys(data: Any) -> bool:
    return isinstance(data, dict) and any(MNRE_METER_KEY.match(str(k)) for k in data)


def _meter_block_timestamp(fields: Dict[str, Any]) -> Optional[str]:
    """MS-n-0---DATE (yymmdd) + TIME (hhmmss) -> 'YYYY-MM-DD HH:MM:SS' (IST)."""
    date, time_ = fields.get("DATE"), fields.get("TIME")
    if date in (None, "") or time_ in (None, ""):
        return None
    try:
        d, t = f"{int(date):06d}", f"{int(time_):06d}"
    except (TypeError, ValueError):
        return None
    return f"20{d[0:2]}-{d[2:4]}-{d[4:6]} {t[0:2]}:{t[2:4]}:{t[4:6]}"


def mnre_meter_points(doc: Dict[str, Any]) -> list:
    """One dict per MS-<n> meter block: MeterReading column values (Decimals
    in W/var/VA, kWh/kVAh), plus meter_id, meter_serial, timestamp (aware or
    None when the logger clock is unsynced), queued_offline and metrics."""
    blocks: Dict[int, Dict[str, Any]] = {}
    envelope: Dict[str, Any] = {}
    for key, value in doc.items():
        m = MNRE_METER_KEY.match(str(key))
        if m:
            blocks.setdefault(int(m.group(1)), {})[m.group(3).upper()] = value
        elif not MNRE_KEY.match(str(key)):
            envelope[key] = value

    points = []
    for meter_id, fields in sorted(blocks.items()):
        row: Dict[str, Any] = {"meter_id": meter_id}
        metrics: Dict[str, Any] = {}
        for name, value in fields.items():
            if name in MNRE_METER_FIELD_MAP:
                column, scale = MNRE_METER_FIELD_MAP[name]
                number = _as_float(value, None)       # null stays null
                row[column] = (
                    _dec(number * scale, _METER_PLACES.get(column, 2))
                    if number is not None else None
                )
            else:
                metrics[f"ms_{name.lower()}"] = value  # DATE, TIME, anything new

        # Envelope TIMESTAMP first (same clock as the inverter rows), else the
        # meter block's own DATE/TIME.
        raw_ts = envelope.get("TIMESTAMP") or _meter_block_timestamp(fields)
        row["timestamp"] = parse_device_timestamp(raw_ts)
        row["queued_offline"] = envelope.get("backlog") in (True, 1, "1", "true", "True")
        row["meter_serial"] = str(envelope.get("ASN_22") or "")[:64]
        for key, value in envelope.items():
            if key not in ("TIMESTAMP", "backlog", "ASN_22"):
                metrics.setdefault(key, value)
        row["metrics"] = metrics
        points.append(row)
    return points


# Register 40379, protocol §6.1 no.71.
STATE_BITS = {
    0: "Standby", 1: "Standby self-test", 2: "Start grid connection",
    3: "Grid-connected running", 4: "Alarm running", 5: "Limit power running",
    6: "Scheduling running", 7: "Fault shutdown", 8: "Command shutdown",
}


def decode_state_bits(word: int) -> list:
    return [name for bit, name in STATE_BITS.items() if word & (1 << bit)]


def decode_fault_words(words, table, base: int) -> list:
    """words[i] is word number (base + i); returns the set bits by name.

    An undocumented bit renders as "word3.bit7 (undocumented)" rather than being
    hidden — a bit nobody named is still information.
    """
    active = []
    for i, word in enumerate(words or []):
        if not word:
            continue
        wordno = base + i
        names = table.get(wordno, {})
        for bit in range(16):
            if word & (1 << bit):
                active.append(names.get(bit, f"word{wordno}.bit{bit} (undocumented)"))
    return active


# Protocol §6.1 fault/alarm bit names, transcribed from the contract's ingest.py.
FAULT_BITS = {
    1: {0: "RAM self-test failed", 1: "EEPROM defaults restored",
        2: "EEPROM read/write failure", 3: "FPGA version mismatch",
        5: "Internal communication fault"},
    2: {0: "A-phase hardware overcurrent", 1: "B-phase hardware overcurrent",
        2: "C-phase hardware overcurrent", 3: "A-phase CBC timeout",
        4: "B-phase CBC timeout", 5: "C-phase CBC timeout",
        6: "Busbar hardware overvoltage", 7: "Bus neutral point overvoltage"},
    3: {0: "Uab overvoltage", 1: "Ubc overvoltage", 2: "Uca overvoltage",
        3: "Uab undervoltage", 4: "Ubc undervoltage", 5: "Uca undervoltage",
        8: "Grid overfrequency", 9: "Grid underfrequency",
        11: "Anti-islanding protection", 12: "AC insulation abnormal",
        14: "LVRT protection"},
    4: {0: "Module A-phase software overcurrent",
        1: "Module B-phase software overcurrent",
        2: "Module C-phase software overcurrent", 3: "Module current imbalance",
        4: "Filter capacitor undervoltage", 5: "Module overtemperature",
        6: "Internal overtemperature", 7: "DC injection threshold exceeded",
        8: "AD sampling zero drift abnormal",
        9: "Residual current threshold exceeded continuously",
        10: "Residual current self-test failed", 13: "Abnormal low efficiency",
        14: "Residual current break-variable threshold exceeded"},
    5: {0: "Inverter synchronisation overtime", 1: "Bus short circuit",
        5: "Bus overvoltage", 6: "Bus undervoltage", 7: "Bus voltage imbalance"},
    6: {0: "AC relay open circuit", 1: "AC relay short circuit"},
    7: {0: "Auxiliary power fault", 2: "Bus hardware overvoltage",
        3: "Hardware overcurrent", 4: "Unit hardware overcurrent",
        12: "CBC timeout"},
    8: {0: "AD sampling zero drift abnormal", 1: "RAM self-test failed",
        2: "EEPROM defaults restored", 3: "Historical fault storage failure",
        4: "CAN communication abnormal", 7: "Bus software overvoltage",
        8: "Unit 1 software overcurrent", 9: "Unit 2 software overcurrent",
        10: "Unit 3 software overcurrent", 11: "Unit 4 software overcurrent",
        12: "Input polarity is reverse",
        13: "Abnormal insulation of positive busbar to ground",
        14: "Abnormal insulation of negative busbar to ground",
        15: "Booster-side short circuit"},
}

ALARM_BITS = {
    3: {6: "Grid abnormal", 7: "Grid voltage imbalance threshold exceeded",
        10: "Grid phase sequence reverse", 13: "Grid voltage abnormal"},
    4: {12: "Abnormal high efficiency"},
    5: {2: "DC voltage detection abnormal", 8: "DC input voltage high"},
    6: {4: "AC SPD abnormal", 5: "Internal fan abnormal",
        6: "External fan abnormal"},
    7: {0: "DC SPD abnormal", 6: "Booster side open circuit",
        8: "PV string abnormal"},
}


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
    # Schema v2 sends `ts` as UTC epoch SECONDS, not a local-time string, and
    # v2_to_internal() has already turned it into an aware UTC datetime. Accept
    # both rather than str()-ing a datetime and failing every strptime below.
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=device_timezone())
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        try:
            return datetime.fromtimestamp(ts, tz=ZoneInfo("UTC"))
        except (OverflowError, OSError, ValueError):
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
    # Optional — absent is not zero (schema v2 Rule 1).
    voltage: Optional[Decimal]
    current: Optional[Decimal]
    power: Optional[Decimal]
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
        for key in ("device_id", "serial_number", "gateway_serial", "IMEI", "imei"):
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

    # Default None, never 0.0 — schema v2 Rule 1. `uab`/`ia` are the v2 names;
    # VG/IG are derived by the caller when all three phases arrived.
    cleaned["VG"] = _as_float(_first_present(data, "VG", "V", "voltage"), None)
    cleaned["IG"] = _as_float(_first_present(data, "IG", "I", "current"), None)
    cleaned["VPV"] = _as_float(_first_present(data, "VPV"), None)
    cleaned["IPV"] = _as_float(_first_present(data, "IPV"), None)
    cleaned["POWER"] = _as_float(_first_present(data, "POWER", "Power", "power", "p"), None)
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
    # None means "the device did not report this", and it must stay None all the
    # way to the column (schema v2 Rule 1). `or 0.0` here would undo the nullable
    # columns above and put a fabricated zero back on the row.
    vg = cleaned.get("VG")
    ig = cleaned.get("IG")
    vpv = cleaned.get("VPV")
    ipv = cleaned.get("IPV")

    # v2 derives VG/IG from the three phases rather than sending them, so fall
    # back to the mean of whatever phases arrived before giving up.
    if vg is None:
        phases = [cleaned.get(k) for k in ("UAB", "UBC", "UCA")]
        present = [p for p in phases if p is not None]
        if len(present) == 3:
            vg = sum(present) / 3.0
    if ig is None:
        phases = [cleaned.get(k) for k in ("IA", "IB", "IC")]
        present = [p for p in phases if p is not None]
        if len(present) == 3:
            ig = sum(present) / 3.0

    reported_power = cleaned.get("POWER")
    if reported_power is not None:
        power = reported_power
    elif vg is not None and ig is not None:
        power = vg * ig          # only derivable when both actually arrived
    else:
        power = None             # genuinely unknown — not zero

    grid_connected = cleaned.get("GRID_CONNECTED")
    if grid_connected is None and vg is not None:
        # Heuristic fallback for firmware that predates the explicit flag.
        # Skipped entirely when vg is unknown, rather than reading None > 200.
        grid_connected = vg > 200

    pf = cleaned.get("PF")

    # Per-reading detail is debug-level on purpose: at fleet scale this fires
    # thousands of times a minute, and an INFO-level line here would bury every
    # batch summary the worker prints.
    # %s not %.2f — these are now legitimately None when the block failed to
    # read, and %.2f raises TypeError on None.
    logger.debug(
        "NORMALIZED | device=%s V=%s I=%s DC_V=%s DC_I=%s POWER=%s "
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
    if efficiency is not None and 0 < efficiency <= 1.0:
        # v2 sends efficiency as a FRACTION (0.9812 = 98.12%), v1 sent percent.
        # Anything at or below 1.0 is a fraction — a real inverter never runs at
        # 1% efficiency, so the ambiguity is only theoretical.
        efficiency = efficiency * 100.0
    if efficiency is None and power is not None and total_dc and total_dc > 0:
        # Only ever derived from a real DC figure — computing it against a zero
        # or missing DC input would report a meaningless 0% at night.
        efficiency = min(power / total_dc * 100.0, 999.99)

    return NormalizedReading(
        device_id=device_id,
        voltage=Decimal(f"{vg:.2f}") if vg is not None else None,
        current=Decimal(f"{ig:.2f}") if ig is not None else None,
        power=Decimal(f"{power:.2f}") if power is not None else None,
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
    # Owner for devices that appear on the broker before anyone registered them.
    #
    # DEVICE_OWNER_EMAIL should be a REAL account. The device list is scoped
    # `.filter(user=request.user)`, so a device parked on a synthetic system
    # account is invisible in the dashboard even though its readings are being
    # stored correctly — data arriving into a portal that shows nothing, which
    # is indistinguishable from a broken ingest and wasted real debugging time.
    # Falls back to the first active superuser, then the system placeholder.
    system_email = os.getenv("DEVICE_OWNER_EMAIL") or os.getenv(
        "SYSTEM_USER_EMAIL", "system@krishnabox.local"
    )
    owner = User.objects.filter(email__iexact=system_email, is_active=True).first()
    if owner is None:
        owner = User.objects.filter(is_superuser=True, is_active=True).order_by("id").first()
    if owner is not None:
        manufacturer, _ = Manufacturer.objects.get_or_create(
            company_name=os.getenv("DEFAULT_MANUFACTURER", "Unknown Manufacturer")
        )
        device = Device.objects.create(
            user=owner,
            manufacturer=manufacturer,
            name=f"Device {device_id}",
            serial_number=device_id,
        )
        logger.info(
            "Auto-provisioned device from telemetry | device_id=%s owner=%s",
            device_id, owner.email,
        )
        return device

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


# ── Schema v2 status topics ──────────────────────────────────────────────────

def unit_spm(device, unit_id) -> Optional[int]:
    """Strings-per-MPPT for one unit, or None if its status hasn't arrived.

    None is a legitimate answer and must not be substituted with a guess: the
    contract is explicit that telemetry arriving before the retained status
    keeps its string currents and leaves the voltages unresolved.
    """
    if unit_id is None:
        return None
    from .models import InverterUnit
    return (
        InverterUnit.objects.filter(device=device, unit_id=unit_id)
        .values_list("spm", flat=True)
        .first()
    )


# ── Logger slot ↔ portal inverter ────────────────────────────────────────────
# The logger's inv/<n>/ number is its scan slot, which moves when an inverter
# is added. The portal's inverter number (InverterUnit.unit_id, and
# DeviceReading.inverter_id) follows the SERIAL instead, so history, charts and
# remote commands stay with the right physical inverter.

class UnitSlotAmbiguous(Exception):
    """No status has mapped this slot yet, and assuming slot == inverter would
    land on a unit known to live on a different slot."""


def _slot_of(unit) -> int:
    return unit.bus_id if unit.bus_id is not None else unit.unit_id


def resolve_unit_id(device, bus_id) -> Optional[int]:
    """Portal inverter number for data the logger published on slot bus_id.

    Raises UnitSlotAmbiguous rather than guess when the slot is unmapped and
    its identity number belongs to an inverter that has moved elsewhere —
    storing one inverter's data under another is the failure this prevents.
    """
    if bus_id is None:
        return None
    from .models import InverterUnit
    units = list(InverterUnit.objects.filter(device=device).only("unit_id", "bus_id"))
    for u in units:
        if u.bus_id == bus_id:
            return u.unit_id
    for u in units:
        if u.unit_id == bus_id:
            if u.bus_id is None:
                return u.unit_id
            raise UnitSlotAmbiguous(
                f"gw={device.serial_number} slot {bus_id} is unmapped and inverter "
                f"{u.unit_id} now sits on slot {u.bus_id}"
            )
    return bus_id                              # never seen: identity, as before


def slot_for_unit(device, unit_id: int) -> int:
    """The logger slot to address a command to for portal inverter unit_id."""
    from .models import InverterUnit
    unit = InverterUnit.objects.filter(device=device, unit_id=unit_id).first()
    if unit is None:
        if InverterUnit.objects.filter(device=device, bus_id=unit_id).exists():
            raise UnitSlotAmbiguous(
                f"gw={device.serial_number} slot {unit_id} belongs to another inverter"
            )
        return unit_id
    slot = _slot_of(unit)
    clash = InverterUnit.objects.filter(device=device, bus_id=slot).exclude(pk=unit.pk)
    if unit.bus_id is None and clash.exists():
        raise UnitSlotAmbiguous(
            f"gw={device.serial_number} inverter {unit_id} has no known slot; "
            f"slot {slot} belongs to inverter {clash.first().unit_id}"
        )
    return slot


def _unit_for_status(device, bus_id: int, sn: str):
    """Pick (or create) the InverterUnit an inv/<bus_id>/status belongs to.

    1. A unit already carrying this serial — wherever it used to sit.
    2. The unit currently on this slot, if either side has no serial to compare.
    3. Otherwise a NEW inverter: its own row, so the previous occupant's
       nameplate (rated_kw etc.) is never inherited. It takes inverter number
       bus_id if free, else the lowest free number.
    """
    from .models import InverterUnit
    units = list(InverterUnit.objects.select_for_update().filter(device=device))
    if sn:
        for u in units:
            if u.serial_number == sn:
                return u, False
    holder = next((u for u in units if u.bus_id == bus_id), None) or next(
        (u for u in units if u.bus_id is None and u.unit_id == bus_id), None
    )
    if holder is not None and (not sn or not holder.serial_number):
        return holder, False
    taken = {u.unit_id for u in units}
    number = bus_id
    if number in taken:
        number = 1
        while number in taken:
            number += 1
    return InverterUnit(device=device, unit_id=number), True


def _stale_move(device, unit, created, bus_id, since) -> Optional[str]:
    """Why a status must not re-map slots, or None if it may.

    Only a status that would CHANGE the mapping is checked, and only against
    the `since` of the mapping it would overturn: a logger re-scan restamps
    every unit's `since`, so a genuine move is never older than the mapping it
    replaces. Statuses without `since` are not judged.
    """
    from .models import InverterUnit
    if since is None:
        return None
    if not created and unit.bus_id is not None and unit.bus_id != bus_id:
        if unit.state_since and since < unit.state_since:
            return f"inverter {unit.unit_id} is on slot {unit.bus_id} since {unit.state_since}"
    holder = InverterUnit.objects.filter(device=device, bus_id=bus_id).exclude(
        pk=unit.pk if unit.pk else None
    ).first()
    if holder is not None and holder.state_since and since < holder.state_since:
        return f"slot {bus_id} holds inverter {holder.unit_id} since {holder.state_since}"
    return None


def apply_inv_status(device, site_id: str, unit_id: int, doc: Dict[str, Any]):
    """Upsert one unit's retained status. Carries spm and tz_off.

    unit_id here is the logger's SLOT (from the topic). The row it lands on is
    chosen by serial number, and the slot is recorded on it as bus_id.
    """
    from django.db import transaction
    from .models import InverterUnit

    bus_id = unit_id
    fields = {"site_id": site_id or ""}
    for src, dst in (
        ("state", "state"), ("reason", "state_reason"), ("sn", "serial_number"),
        ("rated_kw", "rated_kw"), ("rated_v", "rated_v"),
        ("n_mppt", "n_mppt"), ("n_str", "n_str"), ("spm", "spm"),
        ("tz_off", "tz_off"),
    ):
        if src in doc:                        # rule 1: absent leaves it untouched
            fields[dst] = doc[src]
    if doc.get("since") is not None:
        fields["state_since"] = datetime.fromtimestamp(doc["since"], tz=ZoneInfo("UTC"))
    if fields.get("serial_number") is None:
        fields.pop("serial_number", None)
    sn = str(fields.get("serial_number") or "")

    with transaction.atomic():
        unit, created = _unit_for_status(device, bus_id, sn)
        stale = _stale_move(device, unit, created, bus_id, fields.get("state_since"))
        if stale:
            # A broker replays its retained copy on every reconnect, and the
            # v3.1.1 bridge drops the retain flag, so the local copy can be a
            # status from BEFORE the logger re-scanned. Letting it move the
            # serial back would file one inverter's data under another.
            logger.warning(
                "Ignored stale inverter status | gw=%s sn=%s slot=%s since=%s — %s",
                device.serial_number, sn or "-", bus_id, fields.get("state_since"), stale,
            )
            return unit
        # One slot, one inverter: whoever held this slot before has moved.
        InverterUnit.objects.filter(device=device, bus_id=bus_id).exclude(
            pk=unit.pk
        ).update(bus_id=None)
        moved_from = None if created else _slot_of(unit)
        for key, value in fields.items():
            setattr(unit, key, value)
        unit.bus_id = bus_id
        unit.save()

    if moved_from is not None and moved_from != bus_id:
        logger.warning(
            "Inverter moved slot | gw=%s sn=%s inverter=%s slot %s -> %s",
            device.serial_number, unit.serial_number or "-", unit.unit_id, moved_from, bus_id,
        )
    logger.info(
        "%s inverter unit | gw=%s unit=%s slot=%s state=%s spm=%s tz_off=%s sn=%s",
        "Created" if created else "Updated",
        device.serial_number, unit.unit_id, bus_id, unit.state, unit.spm, unit.tz_off,
        unit.serial_number or "-",
    )
    return unit


def parse_gw_status(payload: str) -> Optional[Dict[str, Any]]:
    """Gateway status / Last Will.

    The GSM Last Will is the one non-JSON body in the whole schema: it is
    embedded in an AT command string literal, which cannot contain a double
    quote, so it arrives flat as `v=2;state=offline;gw=<serial>`. One character
    tells the two apart.
    """
    text = (payload or "").lstrip()
    if text.startswith("{"):
        return None                            # caller parses it as JSON
    out = {}
    for part in text.split(";"):
        if "=" in part:
            key, _, value = part.partition("=")
            out[key.strip()] = value.strip()
    return out or None


def apply_gw_status(device, doc: Dict[str, Any]):
    """Record a gateway's link state from its retained status topic.

    This is what lets a powered-on datalogger read Online in the UI while it is
    between polls. Before this existed, "online" was inferred purely from the
    newest reading, so a connected logger with a slow interval looked identical
    to one that had been unplugged.
    """
    from django.utils import timezone as dj_tz

    fields = {"link_reported_at": dj_tz.now()}
    state = doc.get("state")
    if state in ("online", "offline"):
        # link_state_since marks the TRANSITION, so a gateway republishing
        # "online" every interval does not keep resetting "online since".
        if device.link_state != state:
            fields["link_state_since"] = dj_tz.now()
        fields["link_state"] = state
    for src, dst in (
        ("intv_s", "poll_interval_s"),
        ("units", "units_configured"),
        ("online", "units_answering"),
        ("path", "link_path"),
        ("fw_ver", "firmware_reported"),
    ):
        if src in doc and doc[src] is not None:
            fields[dst] = doc[src]

    if fields:
        for key, value in fields.items():
            setattr(device, key, value)
        device.save(update_fields=list(fields.keys()))
    return device


def mark_gateway_offline(device):
    """Last Will fired — the broker saw the session die.

    More authoritative than any timestamp inference, so it wins over reading
    freshness in live_status.
    """
    from django.utils import timezone as dj_tz

    now = dj_tz.now()
    fields = ["link_reported_at"]
    device.link_reported_at = now
    if device.link_state != "offline":
        device.link_state = "offline"
        device.link_state_since = now
        fields += ["link_state", "link_state_since"]
    device.save(update_fields=fields)
    logger.warning(
        "Gateway OFFLINE (last will) | gw=%s — every unit behind it is now stale",
        device.serial_number,
    )
    return device
