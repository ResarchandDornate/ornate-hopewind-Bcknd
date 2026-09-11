"""Hopewind utility PV inverter — Modbus-RTU register map and decoder.

Source: "Utility PV Inverter Communication Protocol", Shenzhen Hopewind Electric,
issue 1.0 (2023-12-04), for the 350-385 kW utility string inverter.

Transport (from the document, section 2):
    Modbus-RTU over RS485, 9600 bps default (9600/38400/57600/115200),
    8 data bits, no parity, 1 stop bit, slave address 1-247 (default 1).
    Function 0x03 read, 0x06 write single, 0x10 write multiple.
    At most 100 registers per read.

Two decoding rules are easy to get wrong and produce plausible-but-wrong numbers
rather than obvious errors, so they are handled here once:

1. **32-bit word order is swapped.** Section 4.1: U32/I32 transmit "low word
   first, high word last", with each word big-endian. So a U32 at address N is
   `(reg[N+1] << 16) | reg[N]`, NOT the other way round. Reading it big-endian
   turns 15,000 kWh into roughly 2.5 billion — wrong, but not obviously so.

2. **Register addresses are literal, not offset.** The worked examples in
   section 7 confirm it: address 40500 is sent as 0x9E34 (= 40500 decimal), and
   40000 as 0x9C40 (= 40000). This is NOT the common "4xxxx holding register"
   convention where you subtract 40001 before putting it on the wire.

Gain (section 4.2): actual value = raw / gain.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

U16 = "U16"
I16 = "I16"
U32 = "U32"
I32 = "I32"

WORD_TYPES = {U16: 1, I16: 1, U32: 2, I32: 2}


@dataclass(frozen=True)
class Register:
    """One entry from the protocol's register tables."""

    key: str
    address: int
    dtype: str
    unit: str = ""
    gain: float = 1
    name: str = ""
    note: str = ""
    # Power registers use a gain that depends on the inverter model
    # (250 kW -> 100, 350 kW -> 10). Resolved at decode time.
    model_gain: bool = False

    @property
    def words(self) -> int:
        return WORD_TYPES[self.dtype]


# ---------------------------------------------------------------------------
# 6.1 Telemetry (read only)
# ---------------------------------------------------------------------------

# MPPT input voltage, 12 channels. Note in the source: MPPT9-12 are "350 kW
# string not involved", i.e. absent on the 350 kW model.
MPPT_VOLTAGE = [
    Register(f"mppt{i + 1}_voltage", 40300 + i, I16, "V", 10, f"MPPT{i + 1} input voltage")
    for i in range(12)
]

# String input current, 32 channels. Strings 25-32 are "250 kW string not
# involved". Note the asymmetry with MPPT above — the two model notes exclude
# different ranges, so neither model exposes the full table.
STRING_CURRENT = [
    Register(f"string{i + 1:02d}_current", 40316 + i, I16, "A", 100, f"String {i + 1:02d} input current")
    for i in range(32)
]

# MPPT input power, 12 channels.
MPPT_POWER = [
    Register(f"mppt{i + 1}_power", 40348 + i, U16, "kW", 100, f"MPPT{i + 1} input power")
    for i in range(12)
]

GRID_AND_STATE = [
    # The inverter reports LINE voltages (Uab/Ubc/Uca), not phase-to-neutral.
    Register("voltage_ab", 40364, I16, "V", 10, "Grid AB line voltage"),
    Register("voltage_bc", 40365, I16, "V", 10, "Grid BC line voltage"),
    Register("voltage_ca", 40366, I16, "V", 10, "Grid CA line voltage"),
    Register("current_a", 40367, I16, "A", 10, "Grid A-phase current (Ia)"),
    Register("current_b", 40368, I16, "A", 10, "Grid B-phase current (Ib)"),
    Register("current_c", 40369, I16, "A", 10, "Grid C-phase current (Ic)"),
    Register("grid_frequency", 40370, I16, "Hz", 100, "Grid frequency"),
    Register("active_power", 40371, I16, "kW", 1, "AC active power", model_gain=True),
    Register("reactive_power", 40372, I16, "kVar", 1, "AC reactive power", model_gain=True),
    Register("dc_power", 40373, I16, "kW", 1, "DC input power", model_gain=True),
    Register("efficiency", 40374, U16, "%", 100, "Inverter efficiency"),
    Register("power_factor", 40375, I16, "", 1000, "Power factor"),
    Register("internal_temperature", 40376, I16, "C", 10, "Internal temperature"),
    Register("on_off_status", 40378, U16, "", 1, "Inverter on/off status"),
    Register("state_bits", 40379, U16, "", 1, "Inverter state (bitfield)"),
    Register("energy_today", 40380, U32, "kWh", 100, "Daily power generation"),
    Register("energy_total", 40382, U32, "kWh", 100, "Cumulative power generation"),
    Register("co2_reduction", 40384, U32, "kg", 100, "CO2 emission reduction"),
    Register("runtime_today", 40386, U16, "h", 100, "Daily running time"),
    Register("runtime_total", 40387, U32, "h", 100, "Cumulative running time"),
    Register("startup_time", 40389, U32, "", 1, "Inverter startup time (time_t)"),
    Register("shutdown_time", 40391, U32, "", 1, "Inverter shutdown time (time_t)"),
]

FAULT_WORDS = [
    Register(f"fault_word_{i}", 40392 + i, U16, "", 1, f"Inverter fault word {i}")
    for i in range(1, 9)
]  # 40393 .. 40400

# The document jumps from fault word 8 (40400) straight to alarm word 3 (40403).
# Alarm words 1 and 2 — presumably 40401 and 40402 — are not documented in this
# issue. They are polled anyway and kept raw rather than silently skipped.
ALARM_WORDS = [
    Register("alarm_word_1", 40401, U16, "", 1, "Inverter alarm word 1 (undocumented)"),
    Register("alarm_word_2", 40402, U16, "", 1, "Inverter alarm word 2 (undocumented)"),
    Register("alarm_word_3", 40403, U16, "", 1, "Inverter alarm word 3"),
    Register("alarm_word_4", 40404, U16, "", 1, "Inverter alarm word 4"),
    Register("alarm_word_5", 40405, U16, "", 1, "Inverter alarm word 5"),
    Register("alarm_word_6", 40406, U16, "", 1, "Inverter alarm word 6"),
    Register("alarm_word_7", 40407, U16, "", 1, "Inverter alarm word 7"),
]

MISC_STATE = [
    Register("pid_status", 40409, U16, "", 1, "PID status"),
    # 40410-40417 are regional grid-code state words. Each encodes the same
    # machine differently for a specific Chinese provincial grid, so at most one
    # is meaningful for a given site — they are not alternative readings of one
    # value and must never be merged.
    Register("state_xinjiang", 40410, U16, "", 1, "Inverter state (Xinjiang grid)"),
    Register("state_heilongjiang", 40411, U16, "", 1, "Inverter state (Heilongjiang grid)"),
    Register("state_ningxia", 40412, U16, "", 1, "Inverter state (Ningxia grid)"),
    Register("state_sichuan", 40413, U16, "", 1, "Inverter state (Sichuan grid)"),
    Register("state_xibei", 40414, U16, "", 1, "Inverter state (Xibei grid)"),
    Register("state_tianjin", 40415, U16, "", 1, "Inverter state (Tianjin grid)"),
    Register("state_xinjiang_bits", 40416, U16, "", 1, "Inverter state bits (Xinjiang grid)"),
    Register("state_jibei_bits", 40417, U16, "", 1, "Inverter state bits (Jibei grid)"),
]

# ---------------------------------------------------------------------------
# 6.4 Device characteristic information (read only)
# ---------------------------------------------------------------------------

DEVICE_INFO = [
    # 30 registers of serial number => up to 60 ASCII characters.
    Register("serial_number", 40601, U16, "", 1, "Device electronic serial number"),
    Register("sw_version_dc_ac", 40631, U32, "", 1, "Software version DC_AC"),
    Register("sw_version_dc_dc", 40633, U32, "", 1, "Software version DC_DC"),
    Register("sw_version_fpga", 40635, U32, "", 1, "Software version FPGA"),
    Register("param_version_dc_ac", 40637, U32, "", 1, "Parameter version DC_AC"),
    Register("sw_version_bootloader", 40639, U32, "", 1, "Software version bootloader"),
    Register("protocol_version", 40641, U32, "", 1, "Communication protocol version"),
    Register("param_version_dc_dc", 40643, U32, "", 1, "Parameter version DC_DC"),
    Register("rated_power", 40646, U16, "kW", 1, "Rated power"),
    Register("rated_voltage", 40647, U16, "V", 1, "Rated voltage"),
]

SERIAL_NUMBER_ADDRESS = 40601
SERIAL_NUMBER_WORDS = 30

# ---------------------------------------------------------------------------
# 6.2 / 6.3 Remote control (writable)
# ---------------------------------------------------------------------------

CONTROL_REGISTERS = {
    "start": Register("start", 40200, U16, "", 1, "Start command (1 = start)"),
    "shutdown": Register("shutdown", 40201, U16, "", 1, "Shutdown command (1 = shutdown)"),
    "reset": Register("reset", 40202, U16, "", 1, "Reset command (1 = reset)"),
    "svg_startup": Register("svg_startup", 40203, U16, "", 1, "SVG startup (1 = valid)"),
    "date_settings": Register("date_settings", 40000, U32, "", 1, "Date settings (time_t + tz offset)"),
    "reactive_mode": Register("reactive_mode", 40002, U16, "", 1, "Reactive power regulation mode 0-5"),
    "power_factor_set": Register("power_factor_set", 40003, I16, "", 1000, "Power factor regulation"),
    "reactive_kvar_set": Register("reactive_kvar_set", 40004, I16, "kVar", 10, "Reactive kVar regulation"),
    "reactive_ratio_set": Register("reactive_ratio_set", 40005, I16, "%", 100, "Reactive power ratio"),
    "active_mode": Register("active_mode", 40011, U16, "", 1, "Active power regulation mode"),
    "active_power_set": Register(
        "active_power_set", 40012, I16, "kW", 1, "Active power value regulation", model_gain=True
    ),
}

# ---------------------------------------------------------------------------
# Bit maps
# ---------------------------------------------------------------------------

STATE_BITS = {
    0: "Standby",
    1: "Standby self-test",
    2: "Start grid connection",
    3: "Grid-connected running",
    4: "Alarm running",
    5: "Limit power running",
    6: "Scheduling running",
    7: "Fault shutdown",
    8: "Command shutdown",
}

FAULT_BITS = {
    "fault_word_1": {
        0: "RAM self-test failed",
        1: "EEPROM parameters back to default values",
        2: "EEPROM read/write failure",
        3: "FPGA version mismatch",
        5: "Internal communication fault",
    },
    "fault_word_2": {
        0: "A-phase hardware overcurrent",
        1: "B-phase hardware overcurrent",
        2: "C-phase hardware overcurrent",
        3: "A-phase CBC timeout",
        4: "B-phase CBC timeout",
        5: "C-phase CBC timeout",
        6: "Busbar hardware overvoltage",
        7: "Bus neutral point overvoltage",
    },
    "fault_word_3": {
        0: "Uab overvoltage",
        1: "Ubc overvoltage",
        2: "Uca overvoltage",
        3: "Uab undervoltage",
        4: "Ubc undervoltage",
        5: "Uca undervoltage",
        8: "Grid overfrequency",
        9: "Grid underfrequency",
        11: "Anti-islanding protection",
        12: "AC insulation abnormal",
        14: "LVRT protection",
    },
    "fault_word_4": {
        0: "Module A-phase software overcurrent",
        1: "Module B-phase software overcurrent",
        2: "Module C-phase software overcurrent",
        3: "Module current imbalance",
        4: "Filter capacitor undervoltage",
        5: "Module overtemperature",
        6: "Internal overtemperature",
        7: "DC injection threshold exceeded",
        8: "AD sampling zero drift abnormal",
        9: "Residual current threshold exceeded continuously",
        10: "Residual current self-test failed",
        13: "Abnormal low efficiency",
        14: "Residual current break-variable threshold exceeded",
    },
    "fault_word_5": {
        0: "Inverter synchronization overtime",
        1: "Bus short circuit",
        5: "Bus overvoltage",
        6: "Bus undervoltage",
        7: "Bus voltage imbalance",
    },
    "fault_word_6": {
        0: "AC relay open circuit",
        1: "AC relay short circuit",
    },
    "fault_word_7": {
        0: "Auxiliary power fault",
        2: "Bus hardware overvoltage",
        3: "Hardware overcurrent",
        4: "Unit hardware overcurrent",
        12: "CBC timeout",
    },
    "fault_word_8": {
        0: "AD sampling zero drift abnormal",
        1: "RAM self-test failed",
        2: "EEPROM parameters back to default values",
        3: "Historical fault storage failure",
        4: "CAN communication abnormal",
        7: "Bus software overvoltage",
        8: "Unit 1 software overcurrent",
        9: "Unit 2 software overcurrent",
        10: "Unit 3 software overcurrent",
        11: "Unit 4 software overcurrent",
        12: "Input polarity is reverse",
        13: "Abnormal insulation of positive busbar to ground",
        14: "Abnormal insulation of negative busbar to ground",
        15: "Booster-side short circuit",
    },
}

ALARM_BITS = {
    "alarm_word_3": {
        6: "Grid abnormal",
        7: "Grid voltage imbalance threshold exceeded",
        10: "Grid phase sequence reverse",
        13: "Grid voltage abnormal",
    },
    "alarm_word_4": {
        12: "Abnormal high efficiency",
    },
    "alarm_word_5": {
        2: "DC voltage detection abnormal",
        8: "DC input voltage high",
    },
    # The source lists alarm word 6 (40406) twice, in two rows both numbered 90:
    # one giving bit 4, the other bits 5 and 6. Same address, so they are one
    # register and the bits are merged here.
    "alarm_word_6": {
        4: "AC SPD abnormal",
        5: "Internal fan abnormal",
        6: "External fan abnormal",
    },
    "alarm_word_7": {
        0: "DC SPD abnormal",
        6: "Booster side open circuit",
        8: "PV string abnormal",
    },
}

ON_OFF_STATUS = {0: "Shutdown", 1: "Grid-connected running"}
PID_STATUS = {0: "Not running", 1: "Normal running"}

MODBUS_ERRORS = {
    0x01: "Illegal function code",
    0x02: "Illegal data address",
    0x03: "Illegal data value",
    0x04: "Slave node device failure",
    0x05: "Master node receiving service invocation",
    0x06: "Slave device busy",
    0x07: "Data frame length error",
    0x08: "Data frame check error",
    0x09: "Data frame error",
}

# ---------------------------------------------------------------------------
# Read plan
# ---------------------------------------------------------------------------

ALL_TELEMETRY = (
    MPPT_VOLTAGE + STRING_CURRENT + MPPT_POWER + GRID_AND_STATE
    + FAULT_WORDS + ALARM_WORDS + MISC_STATE
)

REGISTERS_BY_KEY = {register.key: register for register in ALL_TELEMETRY + DEVICE_INFO}


@dataclass(frozen=True)
class ReadBlock:
    start: int
    count: int
    label: str


# Contiguous polling blocks, each within the protocol's 100-register cap
# (section 3). Gaps in the map (40312-40315, 40360-40363, 40377, 40408) are read
# straight through rather than split: one larger read costs far less on a 9600
# baud line than several round trips.
READ_BLOCKS = [
    ReadBlock(40300, 60, "MPPT voltages, string currents, MPPT powers"),  # 40300-40359
    ReadBlock(40364, 44, "Grid, power, energy, faults"),                  # 40364-40407
    ReadBlock(40409, 9, "PID and regional state words"),                  # 40409-40417
    ReadBlock(40601, 47, "Device characteristic information"),            # 40601-40647
]


# ---------------------------------------------------------------------------
# Decoding
# ---------------------------------------------------------------------------

def _to_signed(value: int, bits: int) -> int:
    limit = 1 << (bits - 1)
    return value - (1 << bits) if value >= limit else value


def decode_value(words: List[int], dtype: str) -> int:
    """Decode raw 16-bit register words into a Python int.

    32-bit values are LOW WORD FIRST (section 4.1) — the single most common way
    to misread this protocol.
    """
    if dtype in (U16, I16):
        raw = words[0] & 0xFFFF
        return _to_signed(raw, 16) if dtype == I16 else raw

    low, high = words[0] & 0xFFFF, words[1] & 0xFFFF
    raw = (high << 16) | low
    return _to_signed(raw, 32) if dtype == I32 else raw


def power_gain(rated_power_kw: Optional[float]) -> int:
    """Gain for the power registers, which is model-dependent (section 6.1).

    250 kW -> 100, 350 kW -> 10. Rated power (40646) is the discriminator. When
    it is unknown we assume the 350 kW gain, because this document covers the
    350-385 kW model; that assumption is returned to the caller's attention by
    `decode_telemetry`, since guessing wrong scales every power figure by 10.
    """
    if rated_power_kw is None:
        return 10
    return 100 if float(rated_power_kw) <= 300 else 10


def decode_bits(value: Optional[int], bitmap: Dict[int, str]) -> List[str]:
    """Active bit labels for a status/fault word."""
    if not value:
        return []
    return [label for bit, label in sorted(bitmap.items()) if value & (1 << bit)]


def decode_register(register: Register, words: List[int], gain_override: Optional[float] = None):
    raw = decode_value(words, register.dtype)
    gain = gain_override if gain_override is not None else register.gain
    if gain in (1, None):
        return raw
    return raw / gain


def decode_serial_number(words: List[int]) -> str:
    """The serial number occupies 30 registers as packed ASCII, high byte first."""
    chars = []
    for word in words:
        chars.append((word >> 8) & 0xFF)
        chars.append(word & 0xFF)
    text = bytes(c for c in chars if 32 <= c < 127).decode("ascii", "ignore")
    return text.strip().strip("\x00")


def decode_version(value: Optional[int]) -> Optional[str]:
    """Version words render as Vxxx.yyy.zzz (see the protocol-version table)."""
    if value is None:
        return None
    return f"V{(value >> 16) & 0xFFFF:03d}.{(value >> 8) & 0xFF:03d}.{value & 0xFF:03d}"


def decode_telemetry(
    registers: Dict[int, int],
    rated_power_kw: Optional[float] = None,
) -> Dict[str, Any]:
    """Turn raw {address: word} into engineering units.

    `registers` holds every word read, keyed by its literal Modbus address.
    A register that was not read is simply absent from the result — never
    defaulted to zero, because "not polled" and "measured zero" are different
    facts and conflating them invents readings.
    """
    gain_for_power = power_gain(rated_power_kw)
    out: Dict[str, Any] = {}

    def value_of(register: Register):
        words = [registers.get(register.address + offset) for offset in range(register.words)]
        if any(word is None for word in words):
            return None
        override = gain_for_power if register.model_gain else None
        return decode_register(register, words, override)

    for register in ALL_TELEMETRY:
        decoded = value_of(register)
        if decoded is not None:
            out[register.key] = decoded

    # ---- MPPT channels: voltage + power together -------------------------
    mppt = []
    for index in range(1, 13):
        voltage = out.pop(f"mppt{index}_voltage", None)
        power_kw = out.pop(f"mppt{index}_power", None)
        if voltage is None and power_kw is None:
            continue
        mppt.append(
            {
                "index": index,
                "voltage": voltage,
                # Everything downstream works in watts; the protocol reports kW.
                "power": round(power_kw * 1000, 2) if power_kw is not None else None,
            }
        )
    if mppt:
        out["mppt"] = mppt

    # ---- String currents -------------------------------------------------
    # Strings carry CURRENT ONLY in this protocol. Per-string power is not
    # measured, and the document does not state which strings feed which MPPT,
    # so per-string power cannot be derived either.
    strings = []
    for index in range(1, 33):
        current = out.pop(f"string{index:02d}_current", None)
        if current is None:
            continue
        strings.append({"index": index, "current": current})
    if strings:
        out["strings"] = strings

    # ---- Units: the protocol is in kW, the portal stores watts ------------
    for source, target in (
        ("active_power", "power_w"),
        ("reactive_power", "reactive_power_var"),
        ("dc_power", "dc_power_w"),
    ):
        if source in out:
            out[target] = round(out[source] * 1000, 2)

    # Apparent power is not a register; derive it from the power triangle.
    if "power_w" in out and "reactive_power_var" in out:
        p, q = out["power_w"], out["reactive_power_var"]
        out["apparent_power_va"] = round((p * p + q * q) ** 0.5, 2)

    # ---- Status ----------------------------------------------------------
    if "on_off_status" in out:
        out["on_off_label"] = ON_OFF_STATUS.get(int(out["on_off_status"]), "Unknown")
    if "state_bits" in out:
        out["state_labels"] = decode_bits(int(out["state_bits"]), STATE_BITS)
    if "pid_status" in out:
        out["pid_label"] = PID_STATUS.get(int(out["pid_status"]), "Unknown")

    # ---- Faults and alarms ----------------------------------------------
    active_faults, active_alarms = [], []
    for key, bitmap in FAULT_BITS.items():
        active_faults.extend(decode_bits(out.get(key), bitmap))
    for key, bitmap in ALARM_BITS.items():
        active_alarms.extend(decode_bits(out.get(key), bitmap))

    out["active_faults"] = active_faults
    out["active_alarms"] = active_alarms
    out["has_fault"] = bool(active_faults)

    # A single hex digest of all eight fault words, so a fault can be recorded
    # and compared as one value without losing which word it came from.
    fault_digest = 0
    for position, key in enumerate(FAULT_BITS):
        fault_digest |= (out.get(key) or 0) << (16 * position)
    out["fault_bitmask"] = f"0x{fault_digest:032X}"

    out["power_gain_applied"] = gain_for_power
    out["rated_power_kw_assumed"] = rated_power_kw is None

    return out


def decode_device_info(registers: Dict[int, int]) -> Dict[str, Any]:
    """Decode the 6.4 device-characteristic block."""
    info: Dict[str, Any] = {}

    serial_words = [
        registers.get(SERIAL_NUMBER_ADDRESS + offset) for offset in range(SERIAL_NUMBER_WORDS)
    ]
    if all(word is not None for word in serial_words):
        info["serial_number"] = decode_serial_number(serial_words)

    for register in DEVICE_INFO:
        if register.key == "serial_number":
            continue
        words = [registers.get(register.address + offset) for offset in range(register.words)]
        if any(word is None for word in words):
            continue
        value = decode_register(register, words)
        if register.key.endswith("version"):
            info[register.key] = decode_version(int(value))
        else:
            info[register.key] = value

    return info


def to_portal_payload(
    telemetry: Dict[str, Any],
    serial_number: str,
    inverter_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Map decoded telemetry onto the JSON the portal's MQTT ingestion expects.

    Kept here, beside the register map, so the gateway that polls Modbus and the
    backend that consumes MQTT agree on one contract by construction.

    `inverter_id` is the Modbus slave address the telemetry was read from. It is
    optional so a caller with no bus context still works, but the gateway always
    knows it and should pass it: several inverters share one RS485 bus, and
    without it a reading cannot be traced back to the unit that produced it.
    """
    payload: Dict[str, Any] = {"device_id": serial_number}
    if inverter_id is not None:
        payload["inverter_id"] = inverter_id

    direct = {
        "voltage_ab": "Uab",
        "voltage_bc": "Ubc",
        "voltage_ca": "Uca",
        "current_a": "Ia",
        "current_b": "Ib",
        "current_c": "Ic",
        "grid_frequency": "F",
        "power_w": "power",
        "reactive_power_var": "Q",
        "apparent_power_va": "S",
        "dc_power_w": "Pdc",
        "efficiency": "eff",
        "power_factor": "PF",
        "internal_temperature": "T_inv",
        "energy_today": "E_today",
        "energy_total": "E_total",
        "runtime_today": "h_today",
        "runtime_total": "h_total",
        "co2_reduction": "co2_kg",
    }
    for source, target in direct.items():
        if telemetry.get(source) is not None:
            payload[target] = telemetry[source]

    if telemetry.get("mppt"):
        payload["mppt"] = telemetry["mppt"]
    if telemetry.get("strings"):
        payload["strings"] = telemetry["strings"]

    payload["fault_bitmask"] = telemetry.get("fault_bitmask", "0x0")
    payload["hw_fault"] = 1 if telemetry.get("has_fault") else 0
    payload["active_faults"] = telemetry.get("active_faults", [])
    payload["active_alarms"] = telemetry.get("active_alarms", [])

    # grid_connected follows the device's own on/off status word, not a
    # voltage heuristic.
    if telemetry.get("on_off_status") is not None:
        payload["grid_connected"] = 1 if int(telemetry["on_off_status"]) == 1 else 0

    labels = telemetry.get("state_labels") or []
    if labels:
        payload["status"] = labels[0]
    elif telemetry.get("on_off_label"):
        payload["status"] = telemetry["on_off_label"]

    return payload
