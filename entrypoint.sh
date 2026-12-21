#!/bin/sh
set -e

# The three roles share one image; ROLE picks which process this container runs.
ROLE="${ROLE:-web}"

if [ "$ROLE" = "web" ]; then
    echo "Running migrations..."
    python manage.py migrate --noinput

    echo "Collecting static files..."
    python manage.py collectstatic --noinput || true

    # Daphne, not Gunicorn: this app serves WebSockets as well as HTTP, and a
    # WSGI worker cannot carry the ASGI websocket routes.
    echo "Starting Daphne..."
    exec daphne -b 0.0.0.0 -p 8000 krishna_box_backend.asgi:application

elif [ "$ROLE" = "mqtt" ]; then
    echo "Starting MQTT ingestion worker..."
    exec python manage.py start_mqtt

elif [ "$ROLE" = "queue" ]; then
    echo "Starting queue batch worker..."
    exec python manage.py consume_device_queue

elif [ "$ROLE" = "ota" ]; then
    echo "Starting firmware OTA worker..."
    exec python manage.py run_ota

else
    echo "Unknown ROLE '$ROLE' (expected web, mqtt, queue or ota)" >&2
    exit 1
fi
