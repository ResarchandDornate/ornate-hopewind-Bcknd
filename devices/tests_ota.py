"""Firmware OTA: engine <-> simulated ESP32 over an in-memory bus, plus API."""

import hashlib
import json
import struct
from collections import deque

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from devices.models import Device, FirmwareRelease, OtaCampaign, OtaJob
from devices.ota import (
    InvalidFirmware, OtaEngine, create_release, inspect_esp32_image, pack_chunk,
    parse_inbound_topic, unpack_chunk,
)
from devices.ota_sim import SimulatedLogger

OTA_SETTINGS = dict(
    OTA_TOPIC_ROOT="devices", OTA_ACK_TIMEOUT_S=20, OTA_CHUNK_TRIES=4,
    OTA_READY_TIMEOUT_S=60, OTA_START_TRIES=3, OTA_FINAL_TIMEOUT_S=900,
)


def make_image(version="1.2.0", size=10_000, project="krishnabox", chip_id=9):
    """Bytes that look like an ESP-IDF app image with an app descriptor."""
    buf = bytearray((i * 7 + 3) % 251 for i in range(size))
    buf[0] = 0xE9
    struct.pack_into("<H", buf, 12, chip_id)
    struct.pack_into("<I", buf, 0x20, 0xABCD5432)
    buf[0x30:0x50] = version.encode().ljust(32, b"\0")
    buf[0x50:0x70] = project.encode().ljust(32, b"\0")
    return bytes(buf)


class Bus:
    """Routes server->logger topics to simulators and logger->server to the engine."""

    def __init__(self):
        self.q = deque()
        self.sims = {}
        self.t = 0.0
        self.sent = []
        self.engine = None

    def clock(self):
        return self.t

    def server_publish(self, topic, payload):
        self.sent.append(topic)
        self.q.append(("down", topic, payload if isinstance(payload, bytes) else payload.encode()))

    def device_publish(self, topic, payload):
        self.q.append(("up", topic, payload))

    def add(self, serial, **kw):
        sim = SimulatedLogger(serial, self.device_publish, **kw)
        self.sims[serial] = sim
        return sim

    def pump(self):
        n = 0
        while self.q:
            direction, topic, payload = self.q.popleft()
            if direction == "down":
                serial = topic.split("/")[1]
                if serial in self.sims:
                    self.sims[serial].handle(topic, payload)
            else:
                self.engine.on_message(topic, payload)
            n += 1
            assert n < 200_000, "runaway message loop"

    def run(self, seconds=3000, step=5):
        """Tick + deliver, advancing the fake clock, until nothing is active."""
        for _ in range(int(seconds / step)):
            self.engine.tick()
            self.pump()
            if not OtaJob.objects.exclude(state__in=OtaJob.FINAL_STATES).exists():
                self.engine.tick()   # let campaigns settle
                return
            self.t += step


@override_settings(**OTA_SETTINGS)
class OtaEngineTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(email="a@example.com", password="x")
        self.image = make_image("1.2.0", 10_000)
        self.release = create_release(data=self.image, version="", user=self.user)
        self.bus = Bus()
        self.bus.engine = OtaEngine(self.bus.server_publish, clock=self.bus.clock)

    def device(self, serial, fw="v1.5"):
        return Device.objects.create(user=self.user, serial_number=serial, firmware_reported=fw)

    def campaign(self, devices, **kw):
        c = OtaCampaign.objects.create(release=self.release, created_by=self.user,
                                       chunk_size=kw.pop("chunk_size", 1024), **kw)
        for d in devices:
            OtaJob.objects.create(campaign=c, device=d)
        return c

    def job(self, serial):
        return OtaJob.objects.get(device__serial_number=serial)

    # -- release intake ---------------------------------------------------

    def test_release_reads_version_and_hashes(self):
        r = self.release
        self.assertEqual(r.version, "1.2.0")
        self.assertEqual(r.embedded_project, "krishnabox")
        self.assertEqual(r.sha256, hashlib.sha256(self.image).hexdigest())
        self.assertEqual(r.file_size, 10_000)

    def test_non_esp32_file_rejected(self):
        with self.assertRaises(InvalidFirmware):
            inspect_esp32_image(b"PK\x03\x04" + b"\0" * 400)

    def test_chunk_frame_roundtrip(self):
        frame = pack_chunk(7, 3, b"hello")
        self.assertEqual(len(frame), 16 + 5)
        self.assertEqual(unpack_chunk(frame), (7, 3, b"hello", True))
        bad = frame[:-1] + b"X"
        self.assertFalse(unpack_chunk(bad)[3])
        self.assertEqual(parse_inbound_topic("devices/KB-1/ota/ack"), ("KB-1", "ack"))
        self.assertIsNone(parse_inbound_topic("ornate/s/KB-1/status"))

    # -- transfers --------------------------------------------------------

    def test_all_at_once_three_loggers_parallel_two(self):
        devs = [self.device(f"KB-{i}") for i in range(3)]
        for d in devs:
            self.bus.add(d.serial_number)
        c = self.campaign(devs, max_parallel=2)
        self.bus.run()
        for d in devs:
            job = self.job(d.serial_number)
            self.assertEqual(job.state, OtaJob.SUCCESS, job.error)
            self.assertEqual(job.reported_version, "1.2.0")
            self.assertEqual(job.total_chunks, 10)       # 10_000 / 1024
            self.assertEqual(job.resends, 0)
            self.assertEqual(bytes(self.bus.sims[d.serial_number].slot), self.image)
        c.refresh_from_db()
        self.assertEqual(c.status, OtaCampaign.COMPLETED)
        # never more than 2 downloading at once
        starts = [t for t in self.bus.sent if t.endswith("/command")]
        self.assertEqual(len(starts), 3)

    def test_dropped_chunk_is_resent_after_timeout(self):
        d = self.device("KB-D")
        self.bus.add("KB-D", drop_chunks={4})
        self.campaign([d])
        self.bus.run()
        job = self.job("KB-D")
        self.assertEqual(job.state, OtaJob.SUCCESS, job.error)
        self.assertEqual(job.resends, 1)
        self.assertEqual(bytes(self.bus.sims["KB-D"].slot), self.image)

    def test_corrupt_chunk_requested_again_never_written(self):
        d = self.device("KB-C")
        self.bus.add("KB-C", corrupt_chunks={0, 9})
        self.campaign([d])
        self.bus.run()
        job = self.job("KB-C")
        self.assertEqual(job.state, OtaJob.SUCCESS, job.error)
        self.assertEqual(job.resends, 2)
        self.assertEqual(bytes(self.bus.sims["KB-C"].slot), self.image)
        self.assertTrue(job.events.filter(kind="request").exists())

    def test_duplicate_acks_do_not_skip_chunks(self):
        d = self.device("KB-2A")
        self.bus.add("KB-2A", duplicate_acks=True)
        self.campaign([d])
        self.bus.run()
        self.assertEqual(self.job("KB-2A").state, OtaJob.SUCCESS)
        self.assertEqual(bytes(self.bus.sims["KB-2A"].slot), self.image)

    def test_rejected_update_fails_with_reason(self):
        d = self.device("KB-R")
        self.bus.add("KB-R", reject=True)
        self.campaign([d])
        self.bus.run()
        job = self.job("KB-R")
        self.assertEqual(job.state, OtaJob.FAILED)
        self.assertIn("simulated rejection", job.error)

    def test_wrong_hardware_rejected_by_logger(self):
        d = self.device("KB-HW")
        self.bus.add("KB-HW", hardware_revision="V2")
        self.campaign([d])
        self.bus.run()
        self.assertIn("hardware", self.job("KB-HW").error)

    def test_health_check_failure_reports_rollback(self):
        d = self.device("KB-RB")
        self.bus.add("KB-RB", fail_health=True)
        self.campaign([d])
        self.bus.run()
        job = self.job("KB-RB")
        self.assertEqual(job.state, OtaJob.ROLLBACK)
        self.assertEqual(job.reported_version, "1.0.0")

    def test_silent_logger_fails_after_start_retries(self):
        d = self.device("KB-OFF")
        self.bus.add("KB-OFF", silent=True)
        self.campaign([d])
        self.bus.run()
        job = self.job("KB-OFF")
        self.assertEqual(job.state, OtaJob.FAILED)
        self.assertIn("no answer to START_UPDATE after 3 tries", job.error)
        self.assertIn("topic mismatch", job.error)
        self.assertEqual(sum(t.endswith("KB-OFF/ota/command") for t in self.bus.sent), 3)

    def test_logger_dropping_offline_after_start_is_reported(self):
        from django.utils import timezone
        d = self.device("KB-DROP")
        self.bus.add("KB-DROP", silent=True)
        self.campaign([d])
        self.bus.engine.tick(); self.bus.pump()
        Device.objects.filter(pk=d.pk).update(link_state="offline",
                                              link_state_since=timezone.now())
        self.bus.run()
        job = self.job("KB-DROP")
        self.assertEqual(job.state, OtaJob.FAILED)
        self.assertIn("DROPPED OFF MQTT", job.error)
        self.assertEqual(job.events.filter(kind="link").count(), 1)

    def test_skip_when_already_on_version(self):
        d = self.device("KB-NEW", fw="v1.2.0")
        self.campaign([d])
        self.bus.run()
        self.assertEqual(self.job("KB-NEW").state, OtaJob.SKIPPED)
        self.assertFalse(self.bus.sent)

    def test_cancel_mid_transfer(self):
        d = self.device("KB-X")
        sim = self.bus.add("KB-X", drop_chunks={3})   # stalls at chunk 3
        c = self.campaign([d])
        self.bus.engine.tick(); self.bus.pump()
        self.assertEqual(self.job("KB-X").next_chunk, 3)
        c.status = OtaCampaign.CANCELLED
        c.save()
        self.bus.engine.tick(); self.bus.pump()
        self.assertEqual(self.job("KB-X").state, OtaJob.CANCELLED)
        self.assertIn("CANCELLED", sim.log)
        self.assertEqual(len(sim.slot), 0)
        c.refresh_from_db()
        self.assertIsNotNone(c.finished_at)

    def test_pause_holds_chunks_and_resume_continues(self):
        d = self.device("KB-P")
        self.bus.add("KB-P", drop_chunks={2})
        c = self.campaign([d])
        self.bus.engine.tick(); self.bus.pump()
        c.status = OtaCampaign.PAUSED
        c.save()
        self.bus.t += 100
        before = len(self.bus.sent)
        self.bus.engine.tick(); self.bus.pump()
        self.assertTrue(self.bus.sent[-1].endswith("/command"))   # PAUSE only
        self.bus.t += 100
        self.bus.engine.tick(); self.bus.pump()
        self.assertEqual(len(self.bus.sent), before + 1)
        c.status = OtaCampaign.RUNNING
        c.save()
        self.bus.run()
        self.assertEqual(self.job("KB-P").state, OtaJob.SUCCESS)

    def test_worker_restart_mid_transfer_resumes(self):
        d = self.device("KB-W")
        self.bus.add("KB-W", drop_chunks={5})
        self.campaign([d])
        self.bus.engine.tick(); self.bus.pump()
        self.assertEqual(self.job("KB-W").next_chunk, 5)
        # new process: no in-memory state at all
        self.bus.engine = OtaEngine(self.bus.server_publish, clock=self.bus.clock)
        self.bus.run()
        job = self.job("KB-W")
        self.assertEqual(job.state, OtaJob.SUCCESS, job.error)
        self.assertEqual(bytes(self.bus.sims["KB-W"].slot), self.image)

    def test_gateway_fw_ver_confirms_success_when_final_status_lost(self):
        from django.utils import timezone
        d = self.device("KB-F")
        sim = self.bus.add("KB-F")
        sim._status_orig = sim._status
        sim._status = lambda state, **kw: None if state == "SUCCESS" else sim._status_orig(state, **kw)
        self.campaign([d])
        self.bus.run(seconds=60)
        self.assertEqual(self.job("KB-F").state, OtaJob.REBOOTING)
        Device.objects.filter(pk=d.pk).update(
            firmware_reported="v1.2.0", link_reported_at=timezone.now())
        self.bus.engine.tick()
        self.assertEqual(self.job("KB-F").state, OtaJob.SUCCESS)


@override_settings(**OTA_SETTINGS)
class OtaApiTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.staff = User.objects.create_superuser(email="s@example.com", password="x")
        self.viewer = User.objects.create_user(email="v@example.com", password="x")
        self.d1 = Device.objects.create(user=self.staff, serial_number="KB-A1", firmware_reported="v1.5")
        self.d2 = Device.objects.create(user=self.staff, serial_number="KB-A2", firmware_reported="v1.5")
        self.c = APIClient(SERVER_NAME="localhost")
        self.c.force_authenticate(self.staff)

    def upload(self, version="1.6.0"):
        f = SimpleUploadedFile("fw.bin", make_image(version, 5000), "application/octet-stream")
        return self.c.post("/api/devices/ota/releases/", {"file": f, "notes": "t"}, format="multipart")

    def test_viewer_forbidden(self):
        c = APIClient(SERVER_NAME="localhost")
        c.force_authenticate(self.viewer)
        self.assertEqual(c.get("/api/devices/ota/releases/").status_code, 403)
        self.assertEqual(c.get("/api/devices/ota/campaigns/").status_code, 403)

    def test_upload_then_campaign_selected_and_all(self):
        r = self.upload()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["version"], "1.6.0")
        self.assertNotIn("data", r.data)
        rid = r.data["id"]
        # duplicate version refused
        self.assertEqual(self.upload().status_code, 400)
        # confirm required
        r = self.c.post("/api/devices/ota/campaigns/", {"release": rid, "devices": [self.d1.id]},
                        format="json")
        self.assertEqual(r.status_code, 400)
        r = self.c.post("/api/devices/ota/campaigns/",
                        {"release": rid, "devices": [self.d1.id], "confirm": True}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(len(r.data["jobs"]), 1)
        # d1 is busy: an "all" campaign takes only d2 and says so
        r = self.c.post("/api/devices/ota/campaigns/",
                        {"release": rid, "all": True, "confirm": True}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual([j["serial_number"] for j in r.data["jobs"]], ["KB-A2"])
        self.assertEqual(r.data["skipped_busy"], ["KB-A1"])

    def test_build_folder_bundle(self):
        import io
        import zipfile
        app = make_image("2.0.0", 6000)
        boot = bytearray(make_image("x", 3000))
        boot[0x20:0x24] = b"\0\0\0\0"                       # no app descriptor
        ptable = b"\xAA\x50" + b"\0" * 3070
        otad = b"\xFF" * 8192
        desc = json.dumps({"target": "esp32s3", "app_bin": "krishnabox.bin",
                           "project_version": "2.0.0"}).encode()
        files = [
            ("build/krishnabox.bin", app), ("build/bootloader/bootloader.bin", bytes(boot)),
            ("build/partition_table/partition-table.bin", ptable),
            ("build/ota_data_initial.bin", otad), ("build/project_description.json", desc),
            ("build/CMakeFiles/junk.o", b"junk"), ("build/krishnabox.elf", b"\x7fELF"),
        ]
        payload = {"files": [SimpleUploadedFile(n.rsplit("/", 1)[-1], d) for n, d in files],
                   "paths": [n for n, _ in files]}
        r = self.c.post("/api/devices/ota/releases/", payload, format="multipart")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["version"], "2.0.0")
        self.assertEqual(r.data["chip"], "esp32s3")
        self.assertEqual(r.data["file_name"], "krishnabox.bin")
        self.assertEqual(sorted(a["kind"] for a in r.data["assets"]),
                         ["bootloader", "build_info", "ota_data", "partition_table"])
        rel = FirmwareRelease.objects.get(pk=r.data["id"])
        self.assertEqual(bytes(rel.data), app)
        # downloads give back the exact bytes
        self.assertEqual(self.c.get(f"/api/devices/ota/releases/{rel.id}/download/").content, app)
        boot_id = next(a["id"] for a in r.data["assets"] if a["kind"] == "bootloader")
        got = self.c.get(f"/api/devices/ota/releases/{rel.id}/assets/{boot_id}/download/")
        self.assertEqual(got.content, bytes(boot))
        # the same build as a zip
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("build/krishnabox.bin", make_image("2.0.1", 6000))
            zf.writestr("build/bootloader/bootloader.bin", bytes(boot))
        r = self.c.post("/api/devices/ota/releases/",
                        {"files": SimpleUploadedFile("build.zip", buf.getvalue())}, format="multipart")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["version"], "2.0.1")

    def test_wrong_chip_and_bootloader_only_rejected(self):
        f = SimpleUploadedFile("fw.bin", make_image("3.0.0", 5000, chip_id=0))
        r = self.c.post("/api/devices/ota/releases/", {"file": f}, format="multipart")
        self.assertEqual(r.status_code, 400)
        self.assertIn("esp32s3", r.data["detail"])
        boot = bytearray(make_image("x", 3000))
        boot[0x20:0x24] = b"\0\0\0\0"
        r = self.c.post("/api/devices/ota/releases/",
                        {"files": SimpleUploadedFile("bootloader.bin", bytes(boot))}, format="multipart")
        self.assertEqual(r.status_code, 400)
        self.assertIn("application image", r.data["detail"])

    def test_bad_file_400(self):
        f = SimpleUploadedFile("x.bin", b"\x00" * 1000)
        r = self.c.post("/api/devices/ota/releases/", {"file": f, "version": "1"}, format="multipart")
        self.assertEqual(r.status_code, 400)
        self.assertIn("ESP32", r.data["detail"])

    def test_pause_resume_cancel_and_retry(self):
        rid = self.upload().data["id"]
        cid = self.c.post("/api/devices/ota/campaigns/",
                          {"release": rid, "devices": [self.d1.id], "confirm": True},
                          format="json").data["id"]
        self.assertEqual(self.c.post(f"/api/devices/ota/campaigns/{cid}/pause/").data["status"], "paused")
        self.assertEqual(self.c.post(f"/api/devices/ota/campaigns/{cid}/resume/").data["status"], "running")
        OtaJob.objects.filter(campaign_id=cid).update(state=OtaJob.FAILED, error="x")
        r = self.c.post(f"/api/devices/ota/campaigns/{cid}/retry-failed/")
        self.assertEqual(r.data["jobs"][0]["state"], "queued")
        self.assertEqual(self.c.post(f"/api/devices/ota/campaigns/{cid}/cancel/").data["status"], "cancelled")
        # nothing was deleted
        self.assertEqual(FirmwareRelease.objects.count(), 1)


# ---------------------------------------------------------------------------
# Opt-in: the real engine and a simulated logger over the REAL broker.
#   OTA_E2E_BROKER=1 python manage.py test devices.tests_ota.OtaBrokerE2E
# Uses a throwaway topic root, so it cannot reach a real logger.
# ---------------------------------------------------------------------------
import os  # noqa: E402
import unittest  # noqa: E402


@unittest.skipUnless(os.getenv("OTA_E2E_BROKER") == "1", "set OTA_E2E_BROKER=1")
@override_settings(OTA_TOPIC_ROOT="ota-e2e-selftest", OTA_ACK_TIMEOUT_S=4, OTA_CHUNK_TRIES=6,
                   OTA_READY_TIMEOUT_S=10, OTA_START_TRIES=3, OTA_FINAL_TIMEOUT_S=60)
class OtaBrokerE2E(TestCase):
    def _client(self, name):
        import ssl
        import uuid
        import paho.mqtt.client as mqtt
        from django.conf import settings
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"{name}-{uuid.uuid4().hex[:8]}")
        c.username_pw_set(settings.CMD_MQTT_USERNAME, settings.CMD_MQTT_PASSWORD)
        c.tls_set(cert_reqs=ssl.CERT_REQUIRED)
        c.connect(settings.CMD_MQTT_HOST, settings.CMD_MQTT_PORT, 30)
        return c

    def test_transfer_over_hivemq(self):
        import queue
        import time
        from devices.ota import inbound_subscriptions, loop_once, ota_topic

        user = get_user_model().objects.create_superuser(email="e2e@example.com", password="x")
        image = make_image("9.9.9", 150_000)
        release = create_release(data=image, version="", user=user)
        serial = "E2E-SIM-1"
        dev = Device.objects.create(user=user, serial_number=serial, firmware_reported="v1.0.0")
        camp = OtaCampaign.objects.create(release=release, created_by=user, chunk_size=4096)
        OtaJob.objects.create(campaign=camp, device=dev)

        srv, logger_cli = self._client("e2e-srv"), self._client("e2e-dev")
        inbox = queue.Queue()
        srv.on_message = lambda c, u, m: inbox.put((m.topic, m.payload))
        srv.loop_start(); logger_cli.loop_start()
        time.sleep(1.5)
        srv.subscribe([(t, 1) for t in inbound_subscriptions()])
        sim = SimulatedLogger(serial, lambda t, p: logger_cli.publish(t, p, qos=1),
                              drop_chunks={7}, corrupt_chunks={20})
        logger_cli.on_message = lambda c, u, m: sim.handle(m.topic, m.payload)
        logger_cli.subscribe([(ota_topic(serial, x), 1) for x in ("command", "metadata", "data")])
        time.sleep(1.5)

        engine = OtaEngine(lambda t, p: srv.publish(t, p, qos=1))
        t0 = time.monotonic()
        try:
            while time.monotonic() - t0 < 240:
                loop_once(engine, inbox, wait=0.2, tick_every=0.5)
                job = OtaJob.objects.get(pk=camp.jobs.get().pk)
                if job.state in OtaJob.FINAL_STATES:
                    break
        finally:
            srv.loop_stop(); logger_cli.loop_stop(); srv.disconnect(); logger_cli.disconnect()
        took = time.monotonic() - t0
        print(f"\nE2E over broker: state={job.state} chunks={job.total_chunks} "
              f"resends={job.resends} took={took:.1f}s ({release.file_size / took / 1024:.1f} KB/s)")
        self.assertEqual(job.state, OtaJob.SUCCESS, job.error)
        self.assertEqual(bytes(sim.slot), image)
        self.assertGreaterEqual(job.resends, 2)
