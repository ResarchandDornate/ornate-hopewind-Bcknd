# Hopewind inverter protocol — analysis

Against *Utility PV Inverter Communication Protocol*, Shenzhen Hopewind Electric,
issue 1.0 (2023-12-04), for the 350–385 kW utility string inverter.

Implementation: [`devices/protocols/hopewind.py`](devices/protocols/hopewind.py),
tested in [`devices/tests_hopewind.py`](devices/tests_hopewind.py) — 27 tests,
including the document's own worked examples.

---

## 1. The transport is not what the portal assumed

**The inverter speaks Modbus-RTU over RS485. It has no network stack and no
concept of MQTT.** It is a serial *slave*: it never initiates anything, and only
answers when polled.

The portal was built around devices that publish to MQTT of their own accord.
That model does not fit this hardware, so a gateway has to sit between them:

```
Hopewind inverter  --RS485 (9600 8N1)-->  gateway  --MQTT/TLS-->  HiveMQ
                                             |
                                    manage.py poll_modbus
                                             |
                        HiveMQ --> start_mqtt --> Redis --> consume_device_queue --> DB
```

`manage.py poll_modbus` is that gateway. It runs at the plant, not on the portal
server. Everything downstream of the broker is unchanged.

| Setting | Value |
|---|---|
| Physical | RS485, half duplex |
| Framing | 8 data bits, no parity, 1 stop bit |
| Baud | 9600 default (9600 / 38400 / 57600 / 115200) |
| Slave address | 1–247, default 1 |
| Functions | 0x03 read, 0x06 write single, 0x10 write multiple |
| Max read | 100 registers per request |
| Checksum | CRC-16 (Modbus) |

Practical consequence: at 9600 baud a full telemetry sweep (~160 registers
across four blocks) takes roughly a second per inverter. Polling faster than
about 30 s per inverter on a shared bus is not realistic, which sets the
resolution of everything the portal can chart.

---

## 2. Two decoding rules that fail silently

These produce *plausible* wrong numbers rather than errors, so they are handled
once in the decoder and pinned by tests.

**32-bit values are word-swapped.** Section 4.1: U32/I32 are "low word first,
high word last", each word big-endian. Cumulative generation at 40382 is
therefore `(reg[40383] << 16) | reg[40382]`. Read the natural way round, a
15,234 kWh lifetime total reads as ~2.25 billion kWh — wrong, but not obviously
so on a dashboard that just shows a big number.

**Register addresses are literal.** Section 7's frames confirm it: 40500 goes on
the wire as `0x9E34` (= 40500), 40000 as `0x9C40` (= 40000). This is *not* the
common 4xxxx convention where you subtract 40001 first. Subtracting would read
the wrong register and mostly return zeros.

---

## 3. The trap: power gain depends on the model

Section 6.1 gives registers 40371 (AC active), 40372 (AC reactive) and 40373
(DC input) a **model-dependent gain**:

| Model | Gain | Raw 3400 means |
|---|---|---|
| 250 kW | 100 | 34 kW |
| 350 kW | 10 | 340 kW |

**The same word means a ten-fold different power.** Nothing in the frame says
which model sent it. The discriminator is rated power at register 40646, so the
gateway reads that first and derives the gain from it. When 40646 cannot be
read, the decoder assumes the 350 kW gain (this document covers that model) and
sets `rated_power_kw_assumed`, and `poll_modbus` prints a warning — an assumption
that silently scales an entire plant's output by 10 is not one to make quietly.

The same gain applies to the writable active-power setpoint at 40012.

---

## 4. Full parameter check

### Telemetry (6.1, read-only)

| Registers | Parameter | Type | Gain | In portal |
|---|---|---|---|---|
| 40300–40311 | MPPT 1–12 input voltage | I16 | 10 | `mppt_inputs[].voltage` |
| 40316–40347 | String 01–32 input current | I16 | 100 | `pv_strings[].current` |
| 40348–40359 | MPPT 1–12 input power | U16 | 100 | `mppt_inputs[].power` |
| 40364–40366 | Grid **line** voltage Uab/Ubc/Uca | I16 | 10 | `voltage_ab/bc/ca` |
| 40367–40369 | Grid phase current Ia/Ib/Ic | I16 | 10 | `current_a/b/c` |
| 40370 | Grid frequency | I16 | 100 | `grid_frequency` |
| 40371 | AC active power | I16 | model | `power` |
| 40372 | AC reactive power | I16 | model | `reactive_power` |
| 40373 | DC input power | I16 | model | `total_dc_power` |
| 40374 | Inverter efficiency | U16 | 100 | `efficiency` |
| 40375 | Power factor | I16 | 1000 | `power_factor` |
| 40376 | Internal temperature | I16 | 10 | `internal_temperature` |
| 40378 | On/off status | U16 | 1 | `grid_connected` |
| 40379 | Inverter state (bitfield) | U16 | 1 | `device_status` |
| 40380 | Daily generation | U32 | 100 | `today_energy_kwh` |
| 40382 | Cumulative generation | U32 | 100 | `total_energy_kwh` |
| 40384 | CO₂ reduction | U32 | 100 | *see §6* |
| 40386 | Daily running time | U16 | 100 | `today_runtime_hours` |
| 40387 | Cumulative running time | U32 | 100 | `total_runtime_hours` |
| 40389 / 40391 | Startup / shutdown time | U32 | 1 | decoded, not stored |
| 40393–40400 | Fault words 1–8 | U16 | 1 | `fault_words`, `active_faults` |
| 40403–40407 | Alarm words 3–7 | U16 | 1 | `fault_words`, `active_alarms` |
| 40409 | PID status | U16 | 1 | decoded |
| 40410–40417 | Regional grid state words | U16 | 1 | decoded, not stored |

All 8 fault words and 5 alarm words are decoded to labels — 60 distinct fault
bits and 11 alarm bits in total.

### Control (6.2 / 6.3, writable)

Mapped in `CONTROL_REGISTERS` but **not exposed through the portal**: 40200
start, 40201 shutdown, 40202 reset, 40203 SVG startup, 40000 date, 40002–40005
reactive power, 40011–40012 active power.

Deliberate. Writing 40201 shuts down a 350 kW plant. That belongs behind
role-based authorisation and an audit trail, which is a separate piece of work
from reading telemetry — say the word and I will build it.

### Device information (6.4, read-only)

40601 serial number (30 registers, packed ASCII), 40631–40643 software and
parameter versions, 40646 rated power, 40647 rated voltage. The gateway reads
the serial number to identify the device on MQTT, so an inverter self-registers
under its real factory serial.

---

## 5. Where my earlier model was wrong

I built the parameter set from string-inverter convention. Six things the real
protocol contradicts:

**Line voltage, not phase voltage.** The inverter measures Uab/Ubc/Uca
(phase-to-phase). I had `voltage_a/b/c` labelled "Phase A voltage". Showing a
690 V line voltage under a phase label misstates the machine by √3. Added
`voltage_ab/bc/ca` as distinct fields; the phase fields remain for smaller
devices that genuinely report phase-to-neutral.

**MPPT ≠ string.** These are different things and I had merged them. An MPPT
tracker reports **voltage and power**; a string reports **current only**. There
are up to 12 trackers and up to 32 strings, and *the document never says which
strings feed which tracker*. My `pv_strings` assumed voltage+current+power per
string, which does not exist. Added `mppt_inputs` alongside `pv_strings`.

**Per-string power is not measurable.** With current only, and no documented
string→MPPT mapping, per-string power cannot be derived. The decoder leaves it
`None` rather than inventing it. My "weakest string" highlight now compares
current, which is the honest comparison.

**Units are kW, not W.** Every power register is kW. The portal stores watts.
Converted at the decoder boundary, so nothing downstream has to remember.

**Faults are 13 words, not one mask.** I had a single `fault_bitmask`. Now all
13 raw words are kept in `fault_words` plus decoded labels; the flat mask stays
as a digest for compatibility.

**Two parameters do not exist on this inverter.** I had `insulation_resistance`
and `leakage_current` as numeric readings. This protocol exposes neither — only
fault *bits* (word 8 bits 13/14 for busbar insulation, word 4 bits 9/10/14 for
residual current). The fields stay for devices that do report them, and read
`—` here, which is correct: absent, not zero. Also absent: heatsink temperature
(only internal, 40376), humidity, and apparent power (derived from P and Q).

---

## 6. Discrepancies in the document itself

Worth raising with Hopewind — I have coded around each.

1. **Alarm words 1 and 2 are missing.** The table jumps from fault word 8
   (40400) to alarm word 3 (40403). 40401–40402 are presumably alarm words 1–2
   but are undocumented. The gateway reads and stores them raw rather than
   skipping the gap.

2. **Alarm word 6 is listed twice**, both rows numbered 90, both at 40406 — one
   giving bit 4 (AC SPD), the other bits 5–6 (fans). Same address, so it is one
   register; the bits are merged.

3. **The model notes contradict each other.** MPPT 9–12 are marked "350 kW
   string not involved" while strings 25–32 are marked "250 kW string not
   involved". Read literally: the 350 kW has 8 trackers and 32 strings, the
   250 kW has 12 trackers and 24 strings. That is an odd pairing and may be a
   translation slip. The decoder omits any register that reads as absent rather
   than relying on the note.

4. **Two headings both read "6.3 Remote Control"** (contents lists 6.2 and 6.3
   with the same title).

5. **CO₂ is reported by the device** (40384) — and the portal also computes its
   own from lifetime energy. Two numbers that will disagree. The device value
   is the authoritative one for a given inverter; the portal figure covers the
   whole fleet including devices that do not report it. Worth deciding which
   the dashboard should show before anyone reconciles them in a report.

6. **Register 40379 is a bitfield; 40410–40417 are enums.** Same "Inverter
   state" name, different encodings, and the regional words are mutually
   exclusive grid-code variants — only one is meaningful per site. Never merge
   them.

---

## 7. Running the gateway

On the machine wired to the RS485 bus:

```bash
pip install -r requirements-gateway.txt

# Look at the decoded values before publishing anything
python manage.py poll_modbus --port COM3 --unit 1 --dry-run --once

# Then run it for real
python manage.py poll_modbus --port COM3 --unit 1 --unit 2 --interval 60
```

`--rated-power 250` forces the 250 kW gain if register 40646 is unreadable.
Several inverters share one bus: repeat `--unit`. One unresponsive slave is
logged and skipped rather than stopping the others.
