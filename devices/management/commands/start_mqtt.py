import signal
import sys

from django.core.management.base import BaseCommand

from devices.mqtt_client import start_mqtt_client, stop_mqtt_client
from devices.recovery import start_gap_report


class Command(BaseCommand):
    help = "Run the MQTT ingestion worker (subscribes and enqueues to Redis)."

    def handle(self, *args, **options):
        self.stdout.write(self.style.SUCCESS("Starting MQTT client worker..."))

        def shutdown(signum, frame):
            self.stdout.write(self.style.WARNING("Stopping MQTT client..."))
            stop_mqtt_client()
            self.stdout.write(self.style.SUCCESS("MQTT client stopped"))
            sys.exit(0)

        signal.signal(signal.SIGINT, shutdown)
        signal.signal(signal.SIGTERM, shutdown)

        # Log what was missed while the server was off, and later whether the
        # broker's replay filled it. Background thread: never delays connect.
        start_gap_report()

        # Blocks in paho's network loop and reconnects on its own, so a broker
        # restart does not need this process restarted.
        start_mqtt_client()
