"""Pretend to be an OTA-capable logger on a real broker — for testing a
campaign end to end without flashing hardware.

  python manage.py simulate_ota_device SIM-OTA-01 [--version 1.0.0] [--drop 4]
      [--corrupt 7] [--reject] [--fail-health] [--host H --port P]

Connects with the CMD_MQTT_* credentials by default. It only talks on
<OTA_TOPIC_ROOT>/<serial>/ota/*, never on ornate/#, so it cannot create or
alter a device's telemetry. Point a campaign at a Device row with this serial.
"""

import json
import ssl
import time
import uuid

import paho.mqtt.client as mqtt
from django.conf import settings
from django.core.management.base import BaseCommand

from devices.ota import ota_topic
from devices.ota_sim import SimulatedLogger


class Command(BaseCommand):
    help = "Simulate an ESP32 logger's OTA side on the broker."

    def add_arguments(self, p):
        p.add_argument("serial")
        p.add_argument("--version", default="1.0.0")
        p.add_argument("--hardware-revision", default="V1")
        p.add_argument("--drop", type=int, action="append", default=[])
        p.add_argument("--corrupt", type=int, action="append", default=[])
        p.add_argument("--reject", action="store_true")
        p.add_argument("--fail-health", action="store_true")
        p.add_argument("--host", default=None)
        p.add_argument("--port", type=int, default=None)
        p.add_argument("--username", default=None)
        p.add_argument("--password", default=None)

    def handle(self, *a, **o):
        host = o["host"] or settings.CMD_MQTT_HOST
        port = o["port"] or settings.CMD_MQTT_PORT
        user = o["username"] if o["username"] is not None else settings.CMD_MQTT_USERNAME
        pw = o["password"] if o["password"] is not None else settings.CMD_MQTT_PASSWORD
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                             client_id=f"ota-sim-{uuid.uuid4().hex[:8]}", clean_session=True)
        if user:
            client.username_pw_set(user, pw)
        if port == 8883:
            client.tls_set(cert_reqs=ssl.CERT_REQUIRED)

        def pub(topic, payload):
            client.publish(topic, payload, qos=1)
            if topic.endswith("/status"):
                self.stdout.write(f"-> {json.loads(payload)}")

        sim = SimulatedLogger(
            o["serial"], pub, version=o["version"], hardware_revision=o["hardware_revision"],
            drop_chunks=set(o["drop"]), corrupt_chunks=set(o["corrupt"]),
            reject=o["reject"], fail_health=o["fail_health"],
        )
        client.on_connect = lambda c, *_: c.subscribe(
            [(ota_topic(o["serial"], leaf), 1) for leaf in ("command", "metadata", "data")])
        client.on_message = lambda c, u, m: sim.handle(m.topic, m.payload)
        client.connect(host, port, keepalive=30)
        self.stdout.write(f"Simulating {o['serial']} v{o['version']} on {host}:{port} — Ctrl-C to stop")
        client.loop_start()
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            client.loop_stop()
