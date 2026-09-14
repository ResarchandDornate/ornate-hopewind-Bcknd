"""Online/offline reporting for dataloggers.

Every test here is a way the portal previously told an operator the wrong
thing about a site that was plainly powered on — or, in the last case, would
have told them a dead site was healthy.
"""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from devices.models import Device
from devices.services import apply_gw_status, mark_gateway_offline


def make_device(**kwargs):
    user = get_user_model().objects.create_user(
        email=kwargs.pop("email", "link@example.com"), password="x" * 12
    )
    return Device.objects.create(user=user, serial_number=kwargs.pop("serial", "GW-1"), **kwargs)


class LaggingClockTests(TestCase):
    """The reported symptom: logger on, data arriving, UI says Offline."""

    def test_unsynced_clock_does_not_read_offline(self):
        # Data landed one minute ago, but the logger stamped it with a clock
        # running five and a half hours behind (local time sent as UTC — the
        # classic unsynced-RTC deployment). Arrival is what "online" means.
        now = timezone.now()
        device = make_device()
        device.readings.create(
            timestamp=now - timedelta(hours=5, minutes=30), power=1000, queued_offline=False
        )
        Device.objects.filter(pk=device.pk).update(last_ingest_at=now - timedelta(minutes=1))
        device.refresh_from_db()

        self.assertTrue(device.is_online)

    def test_is_online_agrees_with_live_status(self):
        # These two answered the same question from different clocks, so one
        # device could report status "live" and is_online False at once.
        now = timezone.now()
        device = make_device(serial="GW-AGREE")
        device.readings.create(
            timestamp=now - timedelta(hours=6), power=500, queued_offline=False
        )
        Device.objects.filter(pk=device.pk).update(last_ingest_at=now - timedelta(seconds=30))
        device.refresh_from_db()

        self.assertEqual("live", device.live_status)
        self.assertTrue(device.is_online)


class GatewayStatusTests(TestCase):
    def test_status_topic_marks_device_online_without_telemetry(self):
        # A gateway that just connected and announced itself is online even
        # though its first poll has not landed yet.
        device = make_device(serial="GW-STATUS")
        apply_gw_status(device, {
            "v": 2, "state": "online", "gw": "GW-STATUS", "fw_ver": "v1.4",
            "units": 8, "online": 7, "path": "WiFi", "intv_s": 30,
        })
        device.refresh_from_db()

        self.assertEqual("online", device.link_state)
        self.assertEqual(30, device.poll_interval_s)
        self.assertEqual(8, device.units_configured)
        self.assertEqual(7, device.units_answering)
        self.assertEqual("WiFi", device.link_path)
        self.assertEqual("v1.4", device.firmware_reported)
        self.assertTrue(device.is_online)

    def test_quiet_but_connected_gateway_reads_stale_not_offline(self):
        # Connected and not sending is a different fault from disconnected.
        device = make_device(serial="GW-QUIET")
        apply_gw_status(device, {"v": 2, "state": "online", "intv_s": 30})
        Device.objects.filter(pk=device.pk).update(
            last_ingest_at=timezone.now() - timedelta(minutes=20)
        )
        device.refresh_from_db()

        self.assertEqual("stale", device.live_status)
        self.assertTrue(device.is_online)

    def test_last_will_beats_fresh_telemetry(self):
        # The broker observed the session drop. That is more authoritative
        # than any inference from how recently data arrived.
        device = make_device(serial="GW-WILL")
        Device.objects.filter(pk=device.pk).update(last_ingest_at=timezone.now())
        device.refresh_from_db()
        mark_gateway_offline(device)
        device.refresh_from_db()

        self.assertEqual("offline", device.link_state)
        self.assertFalse(device.is_online)
        self.assertEqual("offline", device.live_status)

    def test_state_since_tracks_transitions_only(self):
        device = make_device(serial="GW-SINCE")
        apply_gw_status(device, {"v": 2, "state": "online"})
        device.refresh_from_db()
        first = device.link_state_since

        apply_gw_status(device, {"v": 2, "state": "online"})
        device.refresh_from_db()
        # Republishing the same state must not reset "online since", but it is
        # still fresh evidence the gateway is alive.
        self.assertEqual(first, device.link_state_since)
        self.assertGreater(device.link_reported_at, first)


class StalenessWindowTests(TestCase):
    def test_window_follows_reported_poll_interval(self):
        device = make_device(serial="GW-SLOW")
        apply_gw_status(device, {"v": 2, "state": "online", "intv_s": 900})
        device.refresh_from_db()
        # 3x the contract's rule, well past the fixed 15-minute default that
        # made slow loggers flap offline between every poll.
        self.assertEqual(2700, device.stale_after_seconds)

    @override_settings(DEVICE_MIN_ONLINE_WINDOW_SECONDS=300)
    def test_fast_poller_is_floored(self):
        # 3 x 30s is 90s: correct for per-unit alerting, far too twitchy for a
        # dashboard badge, which would flap on one dropped publish.
        device = make_device(serial="GW-FAST")
        apply_gw_status(device, {"v": 2, "state": "online", "intv_s": 30})
        device.refresh_from_db()
        self.assertEqual(300, device.stale_after_seconds)


class StaleRetainedClaimTests(TestCase):
    def test_ancient_online_claim_is_not_believed(self):
        # The status topic is retained, so the broker replays the last claim
        # forever. If the Last Will was lost, trusting it unconditionally
        # would show a dead site green indefinitely — failing in the direction
        # that hides an outage.
        device = make_device(serial="GW-GHOST")
        apply_gw_status(device, {"v": 2, "state": "online", "intv_s": 30})
        long_ago = timezone.now() - timedelta(days=3)
        Device.objects.filter(pk=device.pk).update(
            last_ingest_at=long_ago, link_reported_at=long_ago
        )
        device.refresh_from_db()

        self.assertEqual("online", device.link_state)
        self.assertFalse(device.is_online)
        self.assertEqual("offline", device.live_status)


class GsmLastWillEnqueueTests(TestCase):
    """The GSM will is the one v2 payload that is not JSON.

    It was being dropped by the MQTT worker's JSON syntax check, so the
    consumer's careful handling for it was unreachable and a GSM gateway's
    death went unrecorded.
    """

    def test_flat_last_will_is_enqueued(self):
        from unittest.mock import patch

        from devices import mqtt_client

        class Msg:
            topic = "ornate/site-a/GW-GSM/status"
            payload = b"v=2;state=offline;gw=GW-GSM"

        with patch.object(mqtt_client, "enqueue_message") as enqueue:
            mqtt_client.on_message(None, None, Msg())

        enqueue.assert_called_once_with(Msg.topic, "v=2;state=offline;gw=GW-GSM")

    def test_genuine_garbage_is_still_dropped(self):
        from unittest.mock import patch

        from devices import mqtt_client

        class Msg:
            topic = "device/KB-1/data"
            payload = b"not json at all"

        with patch.object(mqtt_client, "enqueue_message") as enqueue:
            mqtt_client.on_message(None, None, Msg())

        enqueue.assert_not_called()


class WillContradictedByDataTests(TestCase):
    """A Last Will must not outlive the evidence against it.

    A gateway whose will fires on a brief network drop, then reconnects and
    resumes publishing without republishing its status topic (the contract does
    not require it to), would otherwise read Offline forever while streaming
    perfectly good data.
    """

    def test_telemetry_after_the_will_wins(self):
        device = make_device(serial="GW-BACK")
        mark_gateway_offline(device)
        device.refresh_from_db()
        self.assertFalse(device.is_online)

        # The device comes back and publishes a reading — and nothing else.
        Device.objects.filter(pk=device.pk).update(last_ingest_at=timezone.now())
        device.refresh_from_db()

        self.assertEqual("offline", device.link_state)
        self.assertTrue(device.is_online)
        self.assertEqual("live", device.live_status)

    def test_will_still_wins_over_older_telemetry(self):
        # The normal case: data stopped, then the session dropped.
        device = make_device(serial="GW-DEAD")
        Device.objects.filter(pk=device.pk).update(
            last_ingest_at=timezone.now() - timedelta(minutes=5)
        )
        device.refresh_from_db()
        mark_gateway_offline(device)
        device.refresh_from_db()

        self.assertFalse(device.is_online)
        self.assertEqual("offline", device.live_status)


class RetainedClearTests(TestCase):
    """An empty body on a retained topic is not a death notice.

    MQTT uses a zero-length retained publish to mean "forget the retained
    value". Treating it as a Last Will meant clearing a stale status marked a
    healthy site down.
    """

    def _consume(self, payload):
        from unittest.mock import patch

        from devices.management.commands.consume_device_queue import Command

        cmd = Command()
        cmd.channel_layer = None
        entries = [("1-0", {
            "topic": "ornate/site-a/GW-CLEAR/status", "payload": payload,
        })]
        with patch("devices.management.commands.consume_device_queue.ack"):
            cmd._process_batch(entries)

    def test_empty_retained_body_does_not_mark_offline(self):
        device = make_device(serial="GW-CLEAR")
        self._consume("")
        device.refresh_from_db()
        self.assertEqual("", device.link_state)

    def test_real_flat_will_still_marks_offline(self):
        device = make_device(serial="GW-CLEAR")
        self._consume("v=2;state=offline;gw=GW-CLEAR")
        device.refresh_from_db()
        self.assertEqual("offline", device.link_state)
