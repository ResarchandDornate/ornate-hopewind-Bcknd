"""Firmware OTA worker: one persistent connection to the loggers' broker.

  python manage.py run_ota

Publishes OTA command/metadata/data and consumes ack/request/status (see
devices/ota.py). Separate from start_mqtt on purpose: OTA traffic goes
straight to HiveMQ in both directions (the local bridge only imports
ornate/#), and a stop-and-wait transfer must not queue behind telemetry.
"""

import logging
import queue
import signal
import ssl
import uuid

import paho.mqtt.client as mqtt
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from devices.ota import OtaEngine, inbound_subscriptions, loop_once

logger = logging.getLogger("devices.ota")


class Command(BaseCommand):
    help = "Run the firmware OTA worker (MQTT stop-and-wait transfers)."

    def handle(self, *args, **opts):
        if not settings.CMD_MQTT_HOST:
            raise CommandError("CMD_MQTT_HOST is not configured; OTA needs the loggers' broker.")
        inbox: "queue.Queue[tuple[str, bytes]]" = queue.Queue()
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"hopewind-ota-{uuid.uuid4().hex[:10]}",
            clean_session=True,
        )
        if settings.CMD_MQTT_USERNAME:
            client.username_pw_set(settings.CMD_MQTT_USERNAME, settings.CMD_MQTT_PASSWORD)
        if settings.CMD_MQTT_PORT == 8883:
            client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
        client.reconnect_delay_set(min_delay=1, max_delay=30)
        client.max_queued_messages_set(0)

        def on_connect(c, userdata, flags, rc, props=None):
            if rc == 0:
                c.subscribe([(t, 1) for t in inbound_subscriptions()])
                logger.info("OTA worker connected to %s, subscribed %s",
                            settings.CMD_MQTT_HOST, inbound_subscriptions())
            else:
                logger.error("OTA worker connect refused: %s", rc)

        def on_disconnect(c, userdata, flags, rc, props=None):
            logger.warning("OTA worker disconnected (%s); paho will reconnect", rc)

        def on_message(c, userdata, msg):
            inbox.put((msg.topic, msg.payload))   # nothing else on this thread

        def on_subscribe(c, userdata, mid, reason_codes, props=None):
            bad = [str(rc) for rc in reason_codes if getattr(rc, "is_failure", False)]
            if bad:
                logger.error("OTA subscribe REFUSED by broker (ACL?): %s", bad)
            else:
                logger.info("OTA subscriptions granted: %s", [str(rc) for rc in reason_codes])

        client.on_connect = on_connect
        client.on_subscribe = on_subscribe
        client.on_disconnect = on_disconnect
        client.on_message = on_message

        def publish(topic, payload):
            info = client.publish(topic, payload, qos=1, retain=False)
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                # Not fatal: the ACK timeout resends once the link is back.
                logger.warning("OTA publish rc=%s topic=%s", info.rc, topic)

        engine = OtaEngine(publish)
        stop = {"flag": False}
        signal.signal(signal.SIGTERM, lambda *a: stop.update(flag=True))
        signal.signal(signal.SIGINT, lambda *a: stop.update(flag=True))

        client.connect_async(settings.CMD_MQTT_HOST, settings.CMD_MQTT_PORT, keepalive=30)
        client.loop_start()
        self.stdout.write(f"OTA worker started (topic root '{settings.OTA_TOPIC_ROOT}')")
        try:
            while not stop["flag"]:
                try:
                    loop_once(engine, inbox)
                except Exception:  # noqa: BLE001 — keep the worker alive, log loudly
                    logger.exception("OTA loop error")
        finally:
            client.disconnect()
            client.loop_stop()
