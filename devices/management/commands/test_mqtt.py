"""Verify MQTT broker credentials without running the whole ingestion stack.

Connects with the settings in .env, reports exactly which stage failed, and can
round-trip a test message. Run this first when pointing the portal at a new
broker - it separates "wrong password" from "device not publishing", which the
ingestion worker's logs alone make hard to tell apart.
"""

import json
import ssl
import time

from django.conf import settings
from django.core.management.base import BaseCommand

from devices.mqtt_client import new_client

# HiveMQ Cloud's own failure codes, spelled out - "rc=5" on its own sends people
# hunting through firewall rules when the real problem is a typo in a password.
CONNECT_ERRORS = {
    1: "Connection refused - unacceptable protocol version",
    2: "Connection refused - client id rejected",
    3: "Connection refused - broker unavailable",
    4: "Connection refused - BAD USERNAME OR PASSWORD (check MQTT_USERNAME / MQTT_PASSWORD)",
    5: "Connection refused - NOT AUTHORISED (credentials valid but lack permission for this topic)",
}


class Command(BaseCommand):
    help = "Test the MQTT broker connection using the current .env settings."

    def add_arguments(self, parser):
        parser.add_argument(
            "--publish",
            action="store_true",
            help="Publish one test reading and confirm it arrives back on the subscription.",
        )
        parser.add_argument(
            "--serial",
            default="TEST-DEVICE",
            help="Serial to use in the test topic (default: TEST-DEVICE).",
        )
        parser.add_argument("--timeout", type=float, default=15.0, help="Seconds to wait.")

    def handle(self, *args, **options):
        host = settings.MQTT_BROKER_HOST
        port = int(settings.MQTT_BROKER_PORT)
        use_tls = getattr(settings, "MQTT_USE_TLS", None)
        if use_tls is None:
            use_tls = port == 8883

        self.stdout.write("MQTT configuration")
        self.stdout.write(f"  host      : {host}")
        self.stdout.write(f"  port      : {port}")
        self.stdout.write(f"  TLS       : {'yes' if use_tls else 'no'}")
        self.stdout.write(f"  username  : {settings.MQTT_USERNAME or '(none)'}")
        # Never echo the password - only whether one is configured, which is the
        # part that actually helps when debugging.
        self.stdout.write(
            f"  password  : {'set (' + str(len(settings.MQTT_PASSWORD)) + ' chars)' if settings.MQTT_PASSWORD else '(none)'}"
        )
        self.stdout.write(f"  topics    : {', '.join(settings.MQTT_TOPICS)}")
        self.stdout.write("")

        if host in ("localhost", "127.0.0.1") and not settings.MQTT_USERNAME:
            self.stdout.write(
                self.style.WARNING(
                    "Broker is still set to localhost with no credentials - this is the "
                    "local Mosquitto default, not a hosted broker.\n"
                )
            )

        state = {"connected": False, "rc": None, "subscribed": False, "received": []}

        def _rc_to_int(reason_code):
            """paho 2.x hands the callback a ReasonCode object, and int() on it
            raises TypeError; 1.x passes a plain int. `.value` is the numeric
            code on the 2.x object."""
            if reason_code is None:
                return 0
            return int(getattr(reason_code, "value", reason_code))

        def on_connect(client, userdata, flags, reason_code, properties=None):
            code = _rc_to_int(reason_code)
            state["rc"] = code
            if code == 0:
                state["connected"] = True
                for topic in settings.MQTT_TOPICS:
                    client.subscribe(topic, qos=1)
                state["subscribed"] = True

        def on_message(client, userdata, msg):
            state["received"].append((msg.topic, msg.payload.decode("utf-8", "replace")))

        client = new_client(f"{settings.MQTT_CLIENT_ID}_test")
        client.on_connect = on_connect
        client.on_message = on_message

        if settings.MQTT_USERNAME:
            client.username_pw_set(settings.MQTT_USERNAME, settings.MQTT_PASSWORD)
        if use_tls:
            client.tls_set_context(ssl.create_default_context())

        try:
            client.connect(host, port, keepalive=30)
        except Exception as exc:
            self.stderr.write(self.style.ERROR(f"Could not reach the broker: {exc}"))
            self.stderr.write(
                "  Check the hostname and that outbound traffic to this port is allowed."
            )
            return

        client.loop_start()

        deadline = time.time() + options["timeout"]
        while time.time() < deadline and state["rc"] is None:
            time.sleep(0.1)

        if state["rc"] is None:
            client.loop_stop()
            self.stderr.write(self.style.ERROR("Timed out waiting for a CONNACK."))
            return

        if not state["connected"]:
            client.loop_stop()
            message = CONNECT_ERRORS.get(state["rc"], f"Connection refused (rc={state['rc']})")
            self.stderr.write(self.style.ERROR(message))
            return

        self.stdout.write(self.style.SUCCESS("Connected and authenticated."))
        self.stdout.write(self.style.SUCCESS(f"Subscribed to {', '.join(settings.MQTT_TOPICS)}"))

        if options["publish"]:
            topic = f"device/{options['serial']}/data"
            payload = {
                "Ua": 231.4, "Ub": 230.1, "Uc": 232.0,
                "Ia": 4.8, "Ib": 4.7, "Ic": 4.9,
                "F": 50.01, "power": 1110.7, "PF": 0.98,
                "strings": [
                    {"voltage": 620.0, "current": 3.0},
                    {"voltage": 615.0, "current": 2.9},
                ],
                "temp": 34.2, "T_heatsink": 48.0,
                "grid_connected": 1, "fault_bitmask": "0x00000000", "hw_fault": 0,
                "status": "Grid Connected",
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            self.stdout.write(f"\nPublishing a test reading to {topic} ...")
            client.publish(topic, json.dumps(payload), qos=1)

            deadline = time.time() + options["timeout"]
            while time.time() < deadline and not state["received"]:
                time.sleep(0.1)

            if state["received"]:
                got_topic, _ = state["received"][0]
                self.stdout.write(
                    self.style.SUCCESS(f"Round trip OK - received back on {got_topic}")
                )
                self.stdout.write(
                    "\nThe broker link works. With `start_mqtt` and `consume_device_queue` "
                    f"running, a device publishing to this topic is auto-registered as "
                    f"'{options['serial']}'."
                )
            else:
                self.stderr.write(
                    self.style.WARNING(
                        "Published, but nothing came back. The credential may lack "
                        "subscribe permission on this topic."
                    )
                )

        client.loop_stop()
        client.disconnect()
