"""Hopewind Modbus decoder tests.

Where the protocol document gives a worked example, the test asserts against
that example rather than against my own reading of the spec.
"""

from django.test import TestCase

from devices.protocols import hopewind as hw


class AddressingTests(TestCase):
    def test_addresses_are_literal_not_offset(self):
        # Section 7 worked examples: 40500 goes on the wire as 0x9E34, and
        # 40000 as 0x9C40. Confirms no 40001 subtraction.
        self.assertEqual(0x9E34, 40500)
        self.assertEqual(0x9C40, 40000)
        self.assertEqual(0x9C41, 40001)
        self.assertEqual(0x9D08, 40200)
        self.assertEqual(hw.MPPT_VOLTAGE[0].address, 40300)
        self.assertEqual(hw.CONTROL_REGISTERS["start"].address, 40200)


class ScalarDecodingTests(TestCase):
    def test_documented_gain_example(self):
        # Section 4.2: MPPT1 input voltage, raw 5642, gain 10 -> 564.2 V.
        register = hw.REGISTERS_BY_KEY["mppt1_voltage"]
        self.assertAlmostEqual(hw.decode_register(register, [5642]), 564.2, places=3)

    def test_documented_efficiency_example(self):
        # Section 6.1 note: 9800 means 98.00%.
        register = hw.REGISTERS_BY_KEY["efficiency"]
        self.assertAlmostEqual(hw.decode_register(register, [9800]), 98.00, places=3)

    def test_signed_16_bit(self):
        # Reverse power / reactive import is negative.
        self.assertEqual(hw.decode_value([0xFFFF], hw.I16), -1)
        self.assertEqual(hw.decode_value([0x8000], hw.I16), -32768)
        self.assertEqual(hw.decode_value([0xFFFF], hw.U16), 65535)

    def test_u32_is_low_word_first(self):
        # Section 4.1: low word first, high word last. 0x0001_86A0 = 100000
        # arrives as [0x86A0, 0x0001]. Read the other way round it would be
        # 0x86A00001 - plausible-looking and completely wrong.
        self.assertEqual(hw.decode_value([0x86A0, 0x0001], hw.U32), 100000)
        self.assertNotEqual(hw.decode_value([0x86A0, 0x0001], hw.U32), 0x86A00001)

    def test_i32_negative_low_word_first(self):
        self.assertEqual(hw.decode_value([0xFFFF, 0xFFFF], hw.I32), -1)

    def test_cumulative_energy_round_trip(self):
        # 15,234.56 kWh at gain 100 -> raw 1523456
        raw = 1523456
        words = [raw & 0xFFFF, (raw >> 16) & 0xFFFF]
        register = hw.REGISTERS_BY_KEY["energy_total"]
        self.assertAlmostEqual(hw.decode_register(register, words), 15234.56, places=2)


class ModelGainTests(TestCase):
    def test_gain_depends_on_model(self):
        # Section 6.1: AC power gain is 100 on the 250 kW model and 10 on the
        # 350 kW. The same raw word means a ten-fold different power.
        self.assertEqual(hw.power_gain(250), 100)
        self.assertEqual(hw.power_gain(350), 10)

    def test_unknown_rated_power_assumes_350kw_and_says_so(self):
        self.assertEqual(hw.power_gain(None), 10)
        decoded = hw.decode_telemetry({40371: 1000}, rated_power_kw=None)
        self.assertTrue(decoded["rated_power_kw_assumed"])
        self.assertEqual(decoded["active_power"], 100.0)

    def test_same_word_decodes_differently_per_model(self):
        as_350 = hw.decode_telemetry({40371: 1000}, rated_power_kw=350)
        as_250 = hw.decode_telemetry({40371: 1000}, rated_power_kw=250)
        self.assertEqual(as_350["active_power"], 100.0)
        self.assertEqual(as_250["active_power"], 10.0)


class BitfieldTests(TestCase):
    def test_state_bits(self):
        self.assertEqual(hw.decode_bits(0b1000, hw.STATE_BITS), ["Grid-connected running"])

    def test_fault_word_3_grid_bits(self):
        value = (1 << 0) | (1 << 8)
        labels = hw.decode_bits(value, hw.FAULT_BITS["fault_word_3"])
        self.assertEqual(labels, ["Uab overvoltage", "Grid overfrequency"])

    def test_fault_word_8_top_bit(self):
        labels = hw.decode_bits(1 << 15, hw.FAULT_BITS["fault_word_8"])
        self.assertEqual(labels, ["Booster-side short circuit"])

    def test_alarm_word_6_merges_both_documented_rows(self):
        # The source lists alarm word 6 twice at the same address, once with
        # bit 4 and once with bits 5-6. They are one register.
        bits = hw.ALARM_BITS["alarm_word_6"]
        self.assertEqual(
            sorted(bits.values()),
            ["AC SPD abnormal", "External fan abnormal", "Internal fan abnormal"],
        )

    def test_no_bits_set_is_empty_not_none(self):
        self.assertEqual(hw.decode_bits(0, hw.STATE_BITS), [])
        self.assertEqual(hw.decode_bits(None, hw.STATE_BITS), [])


class TelemetryDecodingTests(TestCase):
    def _registers(self):
        return {
            40300: 6420, 40301: 6395,
            40316: 850, 40317: 842, 40318: 610,
            40348: 4200, 40349: 4150,
            40364: 6900, 40365: 6890, 40366: 6910,
            40367: 2900, 40368: 2890, 40369: 2910,
            40370: 5001,
            40371: 3400,
            40372: 300,
            40373: 3480,
            40374: 9770,
            40375: 996,
            40376: 412,
            40378: 1,
            40379: 1 << 3,
            40380: 180000 & 0xFFFF, 40381: 180000 >> 16,
            40382: 1523456 & 0xFFFF, 40383: 1523456 >> 16,
        }

    def test_engineering_units(self):
        out = hw.decode_telemetry(self._registers(), rated_power_kw=350)
        self.assertAlmostEqual(out["voltage_ab"], 690.0, places=2)
        self.assertAlmostEqual(out["current_a"], 290.0, places=2)
        self.assertAlmostEqual(out["grid_frequency"], 50.01, places=2)
        self.assertAlmostEqual(out["efficiency"], 97.70, places=2)
        self.assertAlmostEqual(out["power_factor"], 0.996, places=3)
        self.assertAlmostEqual(out["internal_temperature"], 41.2, places=1)
        self.assertAlmostEqual(out["energy_today"], 1800.00, places=2)
        self.assertAlmostEqual(out["energy_total"], 15234.56, places=2)

    def test_power_converted_from_kw_to_watts(self):
        out = hw.decode_telemetry(self._registers(), rated_power_kw=350)
        self.assertAlmostEqual(out["active_power"], 340.0, places=2)
        self.assertAlmostEqual(out["power_w"], 340000.0, places=1)
        self.assertAlmostEqual(out["dc_power_w"], 348000.0, places=1)

    def test_apparent_power_derived_from_triangle(self):
        out = hw.decode_telemetry(self._registers(), rated_power_kw=350)
        expected = (340000.0 ** 2 + 30000.0 ** 2) ** 0.5
        self.assertAlmostEqual(out["apparent_power_va"], round(expected, 2), places=1)

    def test_mppt_and_strings_are_separate_structures(self):
        out = hw.decode_telemetry(self._registers(), rated_power_kw=350)
        self.assertEqual(out["mppt"][0]["index"], 1)
        self.assertAlmostEqual(out["mppt"][0]["voltage"], 642.0, places=1)
        self.assertAlmostEqual(out["mppt"][0]["power"], 42000.0, places=1)
        # Strings carry current only - the protocol has no per-string voltage
        # or power register, so none may be invented.
        self.assertEqual(out["strings"][0], {"index": 1, "current": 8.5})
        self.assertNotIn("power", out["strings"][0])

    def test_unread_registers_are_absent_not_zero(self):
        out = hw.decode_telemetry({40370: 5000}, rated_power_kw=350)
        self.assertIn("grid_frequency", out)
        self.assertNotIn("voltage_ab", out)
        self.assertNotIn("active_power", out)

    def test_state_and_status_labels(self):
        out = hw.decode_telemetry(self._registers(), rated_power_kw=350)
        self.assertEqual(out["on_off_label"], "Grid-connected running")
        self.assertEqual(out["state_labels"], ["Grid-connected running"])

    def test_faults_decoded_across_words(self):
        registers = self._registers()
        registers[40395] = 1 << 8
        registers[40400] = 1 << 15
        out = hw.decode_telemetry(registers, rated_power_kw=350)
        self.assertIn("Grid overfrequency", out["active_faults"])
        self.assertIn("Booster-side short circuit", out["active_faults"])
        self.assertTrue(out["has_fault"])

    def test_no_faults_is_clean(self):
        out = hw.decode_telemetry(self._registers(), rated_power_kw=350)
        self.assertEqual(out["active_faults"], [])
        self.assertFalse(out["has_fault"])
        self.assertEqual(out["fault_bitmask"], "0x" + "0" * 32)


class DeviceInfoTests(TestCase):
    def test_serial_number_is_packed_ascii(self):
        text = "HW350K-2024-000123"
        padded = text.ljust(60, "\x00")
        words = [(ord(padded[i]) << 8) | ord(padded[i + 1]) for i in range(0, 60, 2)]
        registers = {hw.SERIAL_NUMBER_ADDRESS + i: word for i, word in enumerate(words)}
        info = hw.decode_device_info(registers)
        self.assertEqual(info["serial_number"], text)

    def test_rated_power_read_plainly(self):
        registers = {40646: 350, 40647: 800}
        info = hw.decode_device_info(registers)
        self.assertEqual(info["rated_power"], 350)
        self.assertEqual(info["rated_voltage"], 800)


class PortalPayloadTests(TestCase):
    def test_payload_uses_line_voltage_keys(self):
        out = hw.decode_telemetry(
            {40364: 6900, 40365: 6890, 40366: 6910, 40371: 3400, 40378: 1},
            rated_power_kw=350,
        )
        payload = hw.to_portal_payload(out, "HW-001")
        self.assertEqual(payload["device_id"], "HW-001")
        # Line voltages, NOT phase - the inverter measures Uab/Ubc/Uca.
        self.assertAlmostEqual(payload["Uab"], 690.0, places=1)
        self.assertNotIn("Ua", payload)
        self.assertAlmostEqual(payload["power"], 340000.0, places=1)
        self.assertEqual(payload["grid_connected"], 1)

    def test_read_blocks_respect_the_100_register_cap(self):
        for block in hw.READ_BLOCKS:
            self.assertLessEqual(block.count, 100, block.label)


class TopicShapeTests(TestCase):
    """Both device families publish to this broker, so both topic shapes
    must resolve to a device id."""

    def test_portal_topic_shape(self):
        from devices.services import extract_device_id

        self.assertEqual(extract_device_id("device/HW350K-001/data", {}), "HW350K-001")

    def test_mnre_topic_shape(self):
        from devices.services import extract_device_id

        topic = "IIOT-1/Ongridrooftop/860123456789012/data/pub"
        self.assertEqual(extract_device_id(topic, {}), "860123456789012")

    def test_mnre_heartbeat_topic(self):
        from devices.services import extract_device_id

        topic = "IIOT-1/Ongridrooftop/860123456789012/heartbeat/pub"
        self.assertEqual(extract_device_id(topic, {}), "860123456789012")

    def test_imei_in_payload_is_a_fallback(self):
        from devices.services import extract_device_id

        self.assertEqual(extract_device_id("unknown/topic", {"IMEI": "860999"}), "860999")

    def test_unrelated_topic_yields_nothing(self):
        from devices.services import extract_device_id

        self.assertIsNone(extract_device_id("some/other/topic", {}))
