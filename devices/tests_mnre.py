"""MNRE draft annexure-2 payloads (OSL-DL-* SunSpec dataloggers)."""

import json
from datetime import datetime
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from devices.management.commands.consume_device_queue import Command
from devices.models import Device, DeviceReading
from devices.services import (
    extract_device_id,
    is_mnre_payload,
    mnre_to_internal,
    normalize_reading,
    validate_message,
)

TOPIC = "ornate/default/OSL-DL-A4C1387F/mnre/data"

# Verbatim from the hardware team's MNRE_SERVER_TEST_SAMPLE.json.
SAMPLE = {
    "schema": "mnre-draft-annexure-2", "uplink": "WiFi", "source": "SUNSPEC",
    "backlog": False, "gateway_serial": "OSL-DL-A4C1387F", "IMEI": "123456789012345",
    "VD": 5, "TIMESTAMP": "2026-12-01 10:30:00", "DATE": 261201, "MAXINDEX": 288,
    "INDEX": 127, "LOAD": 0, "STINTERVAL": 5, "MSGID": 0, "POTP": 0, "COTP": 0,
    "IG-1-0---ASN_32": "FRONIUS123", "IG-1-0---IST": 1,
    "IG-1-0---DCV1": 400.0, "IG-1-0---DCI1": 8.0, "IG-1-0---DCKW1": 3.2,
    "IG-1-0---DCV2": 410.0, "IG-1-0---DCI2": 8.1, "IG-1-0---DCKW2": 3.3,
    "IG-1-0---RPHV": 230.0, "IG-1-0---RPHI": 10.0, "IG-1-0---POWR": 2.295,
    "IG-1-0---YPHV": 231.0, "IG-1-0---YPHI": 11.0, "IG-1-0---POWY": 2.536,
    "IG-1-0---BPHV": 229.0, "IG-1-0---BPHI": 12.0, "IG-1-0---POWB": 2.743,
    "IG-1-0---POW": 6.5, "IG-1-0---TKWH": None, "IG-1-0---TON": None,
    "IG-1-0---LKWH": 12345.6, "IG-1-0---LON": None, "IG-1-0---TEMP": 45.0,
    "IG-1-0---FREQ": 50.0, "IG-1-0---PF": 0.998, "IG-1-0---APOW": 6.512,
    "IG-1-0---RPOW": 0.4,
    "IG-1-0---FT1": 0, "IG-1-0---FT2": 0, "IG-1-0---FT3": 0, "IG-1-0---FT4": 0,
    "IG-1-0---FT5": 0,
    "FAULT_MAPPING": "generic_only", "PHASE_POWER_METHOD": "V*I*PF_estimate",
}


def _normalized(point):
    return normalize_reading("OSL-DL-A4C1387F", validate_message(point))


class MnreParsingTests(TestCase):
    def test_routing_and_identity(self):
        self.assertTrue(is_mnre_payload(TOPIC, SAMPLE))
        self.assertTrue(is_mnre_payload("ornate/x/y/inv/1/data", SAMPLE))  # by schema
        self.assertFalse(is_mnre_payload("ornate/x/y/inv/1/data", {"v": 2}))
        self.assertEqual(extract_device_id(TOPIC, {}), "OSL-DL-A4C1387F")
        self.assertEqual(extract_device_id("other/topic", SAMPLE), "OSL-DL-A4C1387F")

    def test_sample_maps_to_columns_with_si_units(self):
        points = mnre_to_internal(SAMPLE)
        self.assertEqual(len(points), 1)
        n = _normalized(points[0])
        self.assertEqual(n.inverter_id, 1)
        self.assertEqual(n.power, Decimal("6500.00"))           # kW -> W
        self.assertEqual(n.apparent_power, Decimal("6512.00"))
        self.assertEqual(n.reactive_power, Decimal("400.00"))
        self.assertEqual((n.voltage_a, n.voltage_b, n.voltage_c),
                         (Decimal("230.00"), Decimal("231.00"), Decimal("229.00")))
        self.assertEqual(n.current, Decimal("11.00"))           # mean of 10/11/12
        self.assertEqual(n.grid_frequency, Decimal("50.00"))
        self.assertEqual(n.power_factor, Decimal("0.9980"))
        self.assertEqual(n.internal_temperature, 45.0)
        self.assertEqual(n.total_energy_kwh, Decimal("12345.600"))
        self.assertIsNone(n.today_energy_kwh)                   # null stays null
        self.assertEqual(n.total_dc_power, Decimal("6500.00"))
        self.assertEqual([s["power"] for s in n.pv_strings], [3200.0, 3300.0])
        self.assertEqual(n.pv_strings[0]["voltage"], 400.0)
        self.assertFalse(n.hw_fault)
        self.assertEqual(n.active_faults, [])
        self.assertFalse(n.queued_offline)
        self.assertEqual(n.timestamp, datetime(2026, 12, 1, 5, 0, tzinfo=ZoneInfo("UTC")))
        self.assertEqual(n.metrics["mnre_asn_32"], "FRONIUS123")
        self.assertEqual(n.metrics["IMEI"], "123456789012345")

    def test_multiple_inverters_faults_and_backlog(self):
        doc = dict(SAMPLE, backlog=True)
        doc.update({"IG-2-0---POW": 1.0, "IG-2-0---FT3": 17})
        points = mnre_to_internal(doc)
        self.assertEqual([p["inverter_id"] for p in points], [1, 2])
        second = _normalized(points[1])
        self.assertTrue(second.hw_fault)
        self.assertEqual(second.active_faults, ["FT3=17"])
        self.assertTrue(second.queued_offline)
        self.assertEqual(second.power, Decimal("1000.00"))


@override_settings(CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}})
class MnreQueueIngestTests(TestCase):
    def test_batch_writes_reading_for_gateway(self):
        get_user_model().objects.create_superuser(email="admin@example.com", password="x")
        cmd = Command()
        cmd.channel_layer = None
        with mock.patch("devices.management.commands.consume_device_queue.ack") as ack:
            cmd._process_batch([("1-0", {"topic": TOPIC, "payload": json.dumps(SAMPLE)})])
        ack.assert_called_once()
        device = Device.objects.get(serial_number="OSL-DL-A4C1387F")
        reading = DeviceReading.objects.get(device=device)
        self.assertEqual(reading.inverter_id, 1)
        self.assertEqual(reading.power, Decimal("6500.00"))
