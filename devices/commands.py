"""Remote inverter commands (start / shutdown / reset) over MQTT.

Contract (hardware team's MQTT_SERVER_AND_COMMANDS.md):

  publish   ornate/<site>/<gw>/inv/<unit>/cmd           QoS 1, retain FALSE
            {"cmd": "start"|"shutdown"|"reset", "unit": <n>, "msgid": "<unique>"}
  response  ornate/<site>/<gw>/inv/<unit>/cmd/response  {"msgid", "status", "success", ...}

retain must stay False: a retained start/shutdown would be replayed to the
logger on every reconnect. Every command gets a fresh msgid; the logger drops
IDs it has recently seen.

The response only means the Modbus write was acknowledged. Whether the
inverter actually changed state has to be read from telemetry.
"""

from __future__ import annotations

import json
import logging
import re
import ssl
import uuid
from typing import Any, Dict

import paho.mqtt.client as mqtt
from django.conf import settings
from django.utils import timezone

from .models import InverterCommand

logger = logging.getLogger(__name__)

CMD_TOPIC = re.compile(r"^ornate/([^/]+)/([^/]+)/inv/(\d+)/cmd$")
CMD_RESPONSE_TOPIC = re.compile(r"^ornate/([^/]+)/([^/]+)/inv/(\d+)/cmd/response$")
ALLOWED_COMMANDS = {InverterCommand.START, InverterCommand.SHUTDOWN, InverterCommand.RESET}


class CommandsDisabled(Exception):
    pass


def commands_enabled() -> bool:
    return bool(settings.CMD_MQTT_HOST)


def command_topic(site_id: str, gw_serial: str, unit_id: int) -> str:
    return f"ornate/{site_id}/{gw_serial}/inv/{unit_id}/cmd"


def _publish(topic: str, body: Dict[str, Any]) -> None:
    """One short-lived connection per command: commands are rare, and a fresh
    connection can never be holding a stale session. Raises on any failure."""
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=f"hopewind-cmd-{uuid.uuid4().hex[:12]}",  # never a gateway serial
        clean_session=True,
    )
    if settings.CMD_MQTT_USERNAME:
        client.username_pw_set(settings.CMD_MQTT_USERNAME, settings.CMD_MQTT_PASSWORD)
    if settings.CMD_MQTT_PORT == 8883:
        client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
    timeout = settings.CMD_PUBLISH_TIMEOUT_S
    client.connect(settings.CMD_MQTT_HOST, settings.CMD_MQTT_PORT, keepalive=30)
    client.loop_start()
    try:
        info = client.publish(topic, json.dumps(body), qos=1, retain=False)
        info.wait_for_publish(timeout=timeout)
        if not info.is_published():
            raise TimeoutError(f"broker did not acknowledge within {timeout}s (rc={info.rc})")
    finally:
        client.disconnect()
        client.loop_stop()


def send_command(device, unit_id: int, cmd: str, user, site_id: str = "default") -> InverterCommand:
    """Log, then publish. The row exists before the publish so a crash
    mid-send still leaves an audit trail."""
    if cmd not in ALLOWED_COMMANDS:
        raise ValueError(f"unsupported command {cmd!r}")
    if not commands_enabled():
        raise CommandsDisabled("CMD_MQTT_HOST is not configured")

    # unit_id is the portal's inverter number (follows the serial). The logger
    # addresses by its own scan slot, which can differ once inverters are added;
    # an unresolvable slot raises before anything is logged or published.
    from .services import slot_for_unit
    slot = slot_for_unit(device, unit_id)

    msgid = f"HW-{timezone.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:8]}"
    topic = command_topic(site_id, device.serial_number, slot)
    command = InverterCommand.objects.create(
        device=device, unit_id=unit_id, site_id=site_id, cmd=cmd,
        msgid=msgid, topic=topic, requested_by=user,
    )
    logger.warning(
        "INVERTER COMMAND | %s unit=%s slot=%s cmd=%s msgid=%s by=%s",
        device.serial_number, unit_id, slot, cmd, msgid, getattr(user, "email", user),
    )
    try:
        _publish(topic, {"cmd": cmd, "unit": slot, "msgid": msgid})
    except Exception as exc:  # noqa: BLE001 — any failure is recorded, not raised
        command.status = InverterCommand.PUBLISH_FAILED
        command.publish_error = f"{type(exc).__name__}: {exc}"[:2000]
        command.save(update_fields=["status", "publish_error"])
        logger.error("Command publish failed | msgid=%s err=%s", msgid, command.publish_error)
        return command

    command.status = InverterCommand.SENT
    command.save(update_fields=["status"])
    return command


def apply_command_response(gw_serial: str, unit_id: int, doc: Dict[str, Any]) -> bool:
    """Attach a logger's cmd/response to its command row. False if unmatched."""
    msgid = str(doc.get("msgid") or doc.get("MSGID") or "")
    if not msgid:
        logger.warning("Command response without msgid | gw=%s unit=%s", gw_serial, unit_id)
        return False
    command = (
        InverterCommand.objects.filter(msgid=msgid, device__serial_number=gw_serial)
        .select_related("device").first()
    )
    if command is None:
        logger.warning("Command response for unknown msgid | gw=%s msgid=%s", gw_serial, msgid)
        return False
    ok = doc.get("success") is True or str(doc.get("status", "")).lower() == "success"
    command.status = InverterCommand.SUCCESS if ok else InverterCommand.FAILED
    command.response = doc
    command.responded_at = timezone.now()
    command.save(update_fields=["status", "response", "responded_at"])
    logger.info("Command response | gw=%s unit=%s msgid=%s ok=%s", gw_serial, unit_id, msgid, ok)
    return True
