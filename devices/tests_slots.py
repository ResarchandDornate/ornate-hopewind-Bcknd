"""The logger's inv/<n>/ slot is not the inverter's identity — the serial is.

Replays 14 Dec 2026: KB-FRON-OR-2026-12 had the Fronius 31561497 on slot 1.
A SolarEdge 7B143664 was added, the logger re-scanned, and from then on it
published the SolarEdge on slot 1 and the Fronius on slot 2. The portal must
keep the Fronius as inverter 1 and give the SolarEdge its own inverter 2.
"""

import json
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from devices.commands import send_command
from devices.management.commands.consume_device_queue import Command
from devices.models import Device, DeviceReading, InverterCommand, InverterUnit
from devices.services import UnitSlotAmbiguous, resolve_unit_id, slot_for_unit

GW = "KB-SLOT-TEST"
BASE = f"ornate/Okhlaornate/{GW}"

FRONIUS = {"v": 2, "state": "online", "proto": "sunspec", "mdl": 113, "sn": "31561497",
           "mn": "Fronius", "md": "FRONIUS Eco 27.0-3-S", "rated_kw": 27, "n_mppt": 2,
           "n_str": 0, "since": 1797234161}
SOLAREDGE = {"v": 2, "state": "online", "proto": "sunspec", "mdl": 103, "sn": "7B143664",
             "mn": "SolarEdge", "md": "SE55K-RW0P0BNU4", "n_mppt": 2, "n_str": 0,
             "since": 1797234161}


def data(slot, p, et, ts):
    return {"v": 2, "id": slot, "p": p, "et": et, "f": 49.96, "gc": 1, "ts": ts,
            "ua": 250.0, "ub": 250.0, "uc": 249.0, "ia": 15.0, "ib": 15.0, "ic": 15.0}


@override_settings(CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}})
class SlotFollowsSerialTests(TestCase):
    def setUp(self):
        get_user_model().objects.create_superuser(email="admin@example.com", password="x")
        self.n = 0

    def feed(self, *msgs):
        entries = []
        for topic, body in msgs:
            self.n += 1
            entries.append((f"{self.n}-0", {"topic": f"{BASE}/{topic}", "payload": json.dumps(body)}))
        cmd = Command()
        cmd.channel_layer = None
        with mock.patch("devices.management.commands.consume_device_queue.ack"):
            cmd._process_batch(entries)

    def device(self):
        return Device.objects.get(serial_number=GW)

    def before_swap(self):
        self.feed(("inv/1/status", {**FRONIUS, "id": 1}),
                  ("inv/1/data", data(1, 11510.0, 161183.1, 1797232751)))

    def after_swap(self, ts=1797234161):
        # Order exactly as the logger sent it at 13:12:41.
        self.feed(("inv/1/status", {**SOLAREDGE, "id": 1}),
                  ("inv/1/data", data(1, 18485.0, 117665.91, ts)),
                  ("inv/2/status", {**FRONIUS, "id": 2}),
                  ("inv/2/data", data(2, 11323.0, 161187.41, ts)))

    def test_fronius_stays_inverter_1_after_logger_reorders(self):
        self.before_swap()
        self.after_swap()
        dev = self.device()
        fronius = DeviceReading.objects.filter(device=dev, inverter_id=1).order_by("timestamp")
        self.assertEqual([r.total_energy_kwh for r in fronius],
                         [Decimal("161183.100"), Decimal("161187.410")])
        solaredge = DeviceReading.objects.get(device=dev, inverter_id=2)
        self.assertEqual(solaredge.total_energy_kwh, Decimal("117665.910"))
        self.assertEqual(solaredge.power, Decimal("18485.00"))

    def test_units_keep_serials_and_record_slots(self):
        self.before_swap()
        self.after_swap()
        units = {u.unit_id: u for u in InverterUnit.objects.filter(device=self.device())}
        self.assertEqual((units[1].serial_number, units[1].bus_id, units[1].rated_kw),
                         ("31561497", 2, 27))
        # A new inverter never inherits the previous slot occupant's nameplate.
        self.assertEqual((units[2].serial_number, units[2].bus_id, units[2].rated_kw),
                         ("7B143664", 1, None))

    def test_later_sweeps_keep_the_mapping(self):
        self.before_swap()
        self.after_swap()
        self.after_swap(ts=1797235061)
        dev = self.device()
        self.assertEqual(DeviceReading.objects.filter(device=dev, inverter_id=1).count(), 3)
        self.assertEqual(DeviceReading.objects.filter(device=dev, inverter_id=2).count(), 2)
        self.assertFalse(DeviceReading.objects.filter(device=dev, inverter_id__gt=2).exists())

    def test_commands_go_to_the_current_slot(self):
        self.before_swap()
        self.after_swap()
        dev = self.device()
        self.assertEqual(slot_for_unit(dev, 1), 2)     # Fronius now on slot 2
        self.assertEqual(slot_for_unit(dev, 2), 1)     # SolarEdge on slot 1
        user = get_user_model().objects.get(email="admin@example.com")
        with override_settings(CMD_MQTT_HOST="broker.test"), \
                mock.patch("devices.commands._publish") as publish:
            command = send_command(dev, 1, InverterCommand.START, user, site_id="Okhlaornate")
        topic, body = publish.call_args.args
        self.assertEqual(topic, f"{BASE}/inv/2/cmd")
        self.assertEqual(body["unit"], 2)
        self.assertEqual(command.unit_id, 1)

    def test_unmapped_slot_is_refused_not_guessed(self):
        self.before_swap()
        # Only the SolarEdge status has arrived: slot 2 is unknown, and slot 2's
        # identity number now belongs to the SolarEdge on slot 1.
        self.feed(("inv/1/status", {**SOLAREDGE, "id": 1}))
        dev = self.device()
        with self.assertRaises(UnitSlotAmbiguous):
            resolve_unit_id(dev, 2)
        self.feed(("inv/2/data", data(2, 11323.0, 161187.41, 1797234161)))
        self.assertFalse(DeviceReading.objects.filter(device=dev, timestamp__gt="2026-12-14 07:40Z")
                         .exclude(inverter_id=1).exists())
        # The Fronius has no known slot yet, so a command to it is refused.
        with self.assertRaises(UnitSlotAmbiguous):
            slot_for_unit(dev, 1)

    def test_single_inverter_logger_unchanged(self):
        self.before_swap()
        self.feed(("inv/1/data", data(1, 11000.0, 161184.0, 1797233651)))
        dev = self.device()
        self.assertEqual(DeviceReading.objects.filter(device=dev, inverter_id=1).count(), 2)
        self.assertEqual(slot_for_unit(dev, 1), 1)

    def test_stale_retained_status_does_not_move_back(self):
        # 13:29:40 on 14 Dec: hopewind-mqtt reconnected and the local broker
        # replayed its retained 09:34 "Fronius on slot 1" status.
        self.before_swap()
        self.after_swap()
        self.feed(("inv/1/status", {**FRONIUS, "id": 1, "since": 1797221051}))
        dev = self.device()
        self.assertEqual(slot_for_unit(dev, 1), 2)
        self.assertEqual(slot_for_unit(dev, 2), 1)
        self.feed(("inv/1/data", data(1, 17458.0, 117670.62, 1797235061)))
        self.assertEqual(DeviceReading.objects.get(device=dev, timestamp__gte="2026-12-14 07:57Z").inverter_id, 2)

    def test_status_without_serial_updates_the_slot_holder(self):
        self.before_swap()
        self.after_swap()
        self.feed(("inv/2/status", {"v": 2, "state": "offline", "id": 2}))
        units = {u.unit_id: u for u in InverterUnit.objects.filter(device=self.device())}
        self.assertEqual(units[1].state, "offline")    # Fronius, on slot 2
        self.assertEqual(units[2].state, "online")
