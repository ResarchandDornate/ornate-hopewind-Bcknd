"""Poll Hopewind inverters over Modbus-RTU (RS485) and publish to MQTT.

This is the piece the portal was missing. The inverter is a Modbus SLAVE on a
serial line: it never initiates anything and has no notion of MQTT. Something
must sit next to it, poll the registers, and forward them. That is this command
— it runs on a gateway (an industrial PC or SBC with an RS485 adapter) at the
plant, not on the portal server.

    inverter --RS485--> poll_modbus --MQTT--> broker --> start_mqtt --> queue
                                                                        worker

Decoding lives in devices/protocols/hopewind.py, shared with the tests, so the
wire format is defined once.

Requires pyserial and pymodbus, which are optional extras — the portal itself
does not need them, only a gateway does.
"""

import json
import time

from django.conf import settings
from django.core.management.base import BaseCommand

from devices.protocols import hopewind as hw


class Command(BaseCommand):
    help = "Poll Hopewind inverters over Modbus-RTU and publish readings to MQTT."

    def add_arguments(self, parser):
        parser.add_argument("--port", required=True, help="Serial port, e.g. COM3 or /dev/ttyUSB0.")
        parser.add_argument("--baudrate", type=int, default=9600, help="Default 9600 (protocol default).")
        parser.add_argument(
            "--unit",
            type=int,
            action="append",
            help="Modbus slave address (1-247). Repeat for several inverters on one bus.",
        )
        parser.add_argument(
            "--rated-power",
            type=float,
            default=None,
            help=(
                "Rated power in kW. Sets the model-dependent power gain "
                "(250 kW -> 100, 350 kW -> 10). Read from register 40646 when omitted."
            ),
        )
        parser.add_argument("--interval", type=float, default=60.0, help="Seconds between poll cycles.")
        parser.add_argument("--timeout", type=float, default=3.0, help="Serial read timeout.")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print decoded readings instead of publishing them.",
        )
        parser.add_argument("--once", action="store_true", help="Poll a single cycle and exit.")

    def handle(self, *args, **options):
        try:
            from pymodbus.client import ModbusSerialClient
        except ImportError:
            self.stderr.write(
                self.style.ERROR(
                    "pymodbus is not installed. On the gateway machine run:\n"
                    "    pip install -r requirements-gateway.txt"
                )
            )
            return

        units = options["unit"] or [1]

        client = ModbusSerialClient(
            port=options["port"],
            baudrate=options["baudrate"],
            # Protocol section 2: 8 data bits, no parity, 1 stop bit.
            bytesize=8,
            parity="N",
            stopbits=1,
            timeout=options["timeout"],
        )

        if not client.connect():
            self.stderr.write(self.style.ERROR(f"Could not open serial port {options['port']}."))
            return

        self.stdout.write(
            self.style.SUCCESS(
                f"Polling {options['port']} @ {options['baudrate']} 8N1, "
                f"units {units}, every {options['interval']}s"
            )
        )

        publisher = None
        if not options["dry_run"]:
            publisher = self._mqtt_publisher()

        try:
            while True:
                for unit in units:
                    try:
                        self._poll_unit(client, unit, options, publisher)
                    except Exception as exc:
                        # One unresponsive inverter must not stop the others on
                        # the same bus.
                        self.stderr.write(self.style.WARNING(f"unit {unit}: {exc}"))
                if options["once"]:
                    break
                time.sleep(options["interval"])
        except KeyboardInterrupt:
            self.stdout.write(self.style.WARNING("\nStopped."))
        finally:
            client.close()
            if publisher:
                publisher.loop_stop()
                publisher.disconnect()

    # ------------------------------------------------------------------
    def _read_block(self, client, unit, start, count):
        """Read one contiguous block, respecting the 100-register cap."""
        registers = {}
        remaining = count
        address = start
        while remaining > 0:
            chunk = min(remaining, 100)
            result = client.read_holding_registers(address=address, count=chunk, slave=unit)
            if result.isError():
                raise RuntimeError(f"read {address}+{chunk} failed: {result}")
            for offset, word in enumerate(result.registers):
                registers[address + offset] = word
            address += chunk
            remaining -= chunk
        return registers

    def _poll_unit(self, client, unit, options, publisher):
        registers = {}
        for block in hw.READ_BLOCKS:
            registers.update(self._read_block(client, unit, block.start, block.count))

        info = hw.decode_device_info(registers)
        # Rated power decides the power-register gain. Prefer the device's own
        # value over the flag, because getting it wrong scales every power
        # figure by ten.
        rated = options["rated_power"] or info.get("rated_power")
        telemetry = hw.decode_telemetry(registers, rated_power_kw=rated)

        serial = info.get("serial_number") or f"HW-UNIT-{unit}"
        payload = hw.to_portal_payload(telemetry, serial, inverter_id=unit)
        payload["timestamp"] = time.strftime("%Y-%m-%d %H:%M:%S")
        if info.get("sw_version_dc_ac"):
            payload["firmware"] = info["sw_version_dc_ac"]

        if telemetry.get("rated_power_kw_assumed"):
            self.stderr.write(
                self.style.WARNING(
                    f"unit {unit}: rated power unknown (register 40646 unreadable) — "
                    "assuming the 350 kW gain. Pass --rated-power if this is a 250 kW unit, "
                    "or every power reading will be out by 10x."
                )
            )

        topic = f"device/{serial}/data"
        if options["dry_run"]:
            self.stdout.write(f"\n--- unit {unit} -> {topic} ---")
            self.stdout.write(json.dumps(payload, indent=2, default=str))
        else:
            publisher.publish(topic, json.dumps(payload, default=str), qos=1)
            self.stdout.write(
                f"{payload['timestamp']} unit {unit} {serial}: "
                f"{payload.get('power', 0) / 1000:.1f} kW, "
                f"faults={len(payload.get('active_faults', []))}"
            )

    def _mqtt_publisher(self):
        import ssl

        from devices.mqtt_client import new_client

        client = new_client(f"{settings.MQTT_CLIENT_ID}_modbus_gateway")
        if settings.MQTT_USERNAME:
            client.username_pw_set(settings.MQTT_USERNAME, settings.MQTT_PASSWORD)

        use_tls = getattr(settings, "MQTT_USE_TLS", None)
        if use_tls is None:
            use_tls = int(settings.MQTT_BROKER_PORT) == 8883
        if use_tls:
            client.tls_set_context(ssl.create_default_context())

        client.connect(settings.MQTT_BROKER_HOST, int(settings.MQTT_BROKER_PORT), keepalive=60)
        client.loop_start()
        return client
