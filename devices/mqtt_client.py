"""MQTT ingestion client.

on_message's only job is "receive, enqueue" — a raw JSON syntax check and
nothing else. No DB access, no business validation; all of that lives in
`devices/management/commands/consume_device_queue.py`, which reads off the
Redis stream this writes to.

Splitting it this way keeps the MQTT callback thread fast no matter how slow or
backed up DB writes get — one device flooding the broker can never stall
message receipt for every other device the way inline processing could.
"""

from __future__ import annotations

import json
import logging
import ssl
import time
from typing import Optional

import paho.mqtt.client as mqtt
from django.conf import settings

from .queue_client import enqueue_message
from .services import V2_GW_STATUS_TOPIC, should_save_message

logger = logging.getLogger(__name__)

mqtt_client: Optional[mqtt.Client] = None
last_message_timestamp: Optional[float] = None


# -------------------------------------------------------------------
# CALLBACKS
# -------------------------------------------------------------------

def on_connect(client, userdata, flags, reason_code, properties=None):
    # paho 2.x hands us a ReasonCode object; it compares equal to 0 on success.
    if reason_code != 0:
        logger.error("MQTT connection failed rc=%s", reason_code)
        return

    logger.info("Connected to MQTT broker successfully")
    for topic in settings.MQTT_TOPICS:
        result, mid = client.subscribe(topic, qos=1)
        logger.info("SUBSCRIBE %s result=%s mid=%s", topic, result, mid)


def on_disconnect(client, userdata, flags=None, reason_code=None, properties=None):
    if reason_code not in (0, None):
        logger.warning("Unexpected MQTT disconnect rc=%s — paho will retry", reason_code)


def on_message(client, userdata, msg):
    global last_message_timestamp

    topic = msg.topic
    last_message_timestamp = time.time()

    try:
        payload = msg.payload.decode("utf-8")
    except UnicodeDecodeError:
        logger.warning("Non-UTF8 payload dropped | topic=%s", topic)
        return

    # The GSM Last Will is the one payload in schema v2 that is deliberately
    # not JSON: it lives inside an AT command string literal, which cannot
    # contain a double quote, so it arrives flat as
    # "v=2;state=offline;gw=<serial>". The JSON check below would drop it here,
    # which meant the death of a GSM gateway was discarded at the front door
    # and the consumer's handling for it could never run. Let the consumer
    # decide — it knows this shape.
    if V2_GW_STATUS_TOPIC.match(topic) and not payload.lstrip().startswith("{"):
        try:
            enqueue_message(topic, payload)
        except Exception:
            logger.exception("Failed to enqueue gateway last will | topic=%s", topic)
        return

    # Cheap syntax check only — catches obviously-garbage payloads before they
    # reach the queue. Schema validation happens in the consumer.
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        logger.warning("Invalid JSON payload, not enqueued | topic=%s", topic)
        return

    if not should_save_message(data):
        return

    try:
        enqueue_message(topic, payload)
    except Exception:
        # A Redis hiccup must never crash the MQTT loop — that would disconnect
        # every device. Drop this one message and keep the connection up.
        logger.exception("Failed to enqueue MQTT message | topic=%s", topic)


# -------------------------------------------------------------------
# CLIENT CONTROL
# -------------------------------------------------------------------

def new_client(client_id: str, clean_session: bool = True) -> mqtt.Client:
    """Construct a paho client across the 1.x/2.x API split.

    paho 2.x requires an explicit callback API version as the first argument;
    1.x has no such parameter at all. Requirements pin 2.x, but an environment
    that resolves 1.x should not fail at import.
    """
    if hasattr(mqtt, "CallbackAPIVersion"):
        return mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, clean_session=clean_session
        )
    return mqtt.Client(client_id=client_id, clean_session=clean_session)


def build_client() -> mqtt.Client:
    # PERSISTENT SESSION. With clean_session=True the broker forgot this
    # subscriber the moment it disconnected, so every message that arrived
    # while the worker was down or still starting - including the backlog
    # HiveMQ replays through the bridge right after a server restart - was
    # thrown away. With a fixed client id and clean_session=False the broker
    # keeps our QoS 1 subscriptions and queues those messages for us.
    # Duplicates on replay are harmless: readings upsert on
    # (device, inverter, timestamp).
    client = new_client(settings.MQTT_CLIENT_ID, clean_session=False)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message

    if settings.MQTT_USERNAME:
        client.username_pw_set(settings.MQTT_USERNAME, settings.MQTT_PASSWORD)

    # Hosted brokers (HiveMQ Cloud, EMQX Cloud) are TLS-only on 8883. TLS is
    # enabled by MQTT_USE_TLS, defaulting on for that port so an existing
    # port-only config keeps working.
    use_tls = getattr(settings, "MQTT_USE_TLS", None)
    if use_tls is None:
        use_tls = int(settings.MQTT_BROKER_PORT) == 8883

    if use_tls:
        # create_default_context() loads the platform trust store (and verifies
        # hostname), instead of a hardcoded Linux CA bundle path that does not
        # exist on Windows or macOS. Certificate verification stays ON — a
        # hosted broker presents a publicly-trusted certificate, so anything
        # that fails here is a real problem, not something to switch off.
        context = ssl.create_default_context()
        client.tls_set_context(context)

    return client


def start_mqtt_client():
    """Blocking — connects and runs the network loop until the process exits.
    Reconnects on its own so a broker restart does not need a container restart.
    """
    global mqtt_client

    client = build_client()
    mqtt_client = client

    while True:
        try:
            client.connect(
                settings.MQTT_BROKER_HOST,
                int(settings.MQTT_BROKER_PORT),
                keepalive=60,
            )
            client.loop_forever()
        except Exception:
            logger.exception("MQTT loop crashed, retrying in 5 seconds")
            time.sleep(5)


def stop_mqtt_client():
    global mqtt_client
    if mqtt_client:
        mqtt_client.loop_stop()
        mqtt_client.disconnect()
        mqtt_client = None


def get_last_message_timestamp():
    return last_message_timestamp
