"""Restart recovery: persistent session and the startup gap report."""

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from devices import recovery
from devices.models import Device, DeviceReading
from devices.mqtt_client import build_client


class PersistentSessionTests(TestCase):
    def test_ingestion_client_keeps_its_session(self):
        # clean_session=True made the broker drop everything that arrived
        # while the worker was down - the whole point of the replay.
        client = build_client()
        self.assertFalse(client._clean_session)


class GapReportTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(email="gap@example.com", password="x" * 12)
        self.now = timezone.now()
        self.stale = Device.objects.create(
            user=user, serial_number="GW-STALE", last_ingest_at=self.now - timedelta(hours=2)
        )
        Device.objects.create(
            user=user, serial_number="GW-FRESH", last_ingest_at=self.now - timedelta(minutes=5)
        )

    def test_only_devices_past_the_threshold_are_reported(self):
        gaps = recovery.snapshot_gaps(self.now)
        self.assertEqual(["GW-STALE"], [serial for _, serial, _ in gaps])

    def test_recovery_counts_readings_replayed_for_the_gap(self):
        gaps = recovery.snapshot_gaps(self.now)
        DeviceReading.objects.create(
            device=self.stale, inverter_id=1, power=1000, queued_offline=False,
            timestamp=self.now - timedelta(hours=1),  # inside the gap, arriving now
        )
        with self.assertLogs("devices.recovery", level="INFO") as logs:
            recovery.report_recovery(gaps, self.now - timedelta(seconds=1))
        self.assertIn("received 1 inverter / 0 meter", logs.output[0])

    def test_nothing_replayed_is_a_warning(self):
        gaps = recovery.snapshot_gaps(self.now)
        with self.assertLogs("devices.recovery", level="WARNING") as logs:
            recovery.report_recovery(gaps, self.now)
        self.assertIn("nothing replayed", logs.output[0])
