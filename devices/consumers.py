"""Channels consumer streaming device telemetry over WebSockets.

Connect to ws://<host>/ws/devices/data/. The consumer joins the
`device_updates` group, which the queue worker broadcasts into after each
batch, and also answers explicit client requests for latest/historical data.
"""

import json
from datetime import timedelta

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.db.models import Avg, Max, Min
from django.utils import timezone

from .solar import is_night_fault

GROUP_NAME = "device_updates"


class DeviceConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        # Anonymous sockets are rejected — telemetry is per-owner data, and the
        # group broadcast would otherwise leak it to any connecting client.
        user = self.scope.get("user")
        if user is None or not user.is_authenticated:
            await self.close(code=4401)
            return

        self.user = user
        await self.channel_layer.group_add(GROUP_NAME, self.channel_name)
        await self.accept()
        await self.send_latest_data()

    async def disconnect(self, close_code):
        await self.channel_layer.group_discard(GROUP_NAME, self.channel_name)

    async def receive(self, text_data):
        try:
            payload = json.loads(text_data)
            message_type = payload.get("type")

            if message_type == "get_latest_data":
                await self.send_latest_data()
            elif message_type == "get_historical_data":
                await self.send_historical_data(int(payload.get("hours", 24)))
            elif message_type == "ping":
                await self.send(
                    text_data=json.dumps(
                        {"type": "pong", "timestamp": timezone.now().isoformat()}
                    )
                )
        except Exception as exc:
            await self.send(text_data=json.dumps({"type": "error", "message": str(exc)}))

    async def send_latest_data(self):
        try:
            data = await self.get_latest_data()
            await self.send(
                text_data=json.dumps(
                    {
                        "type": "latest_data",
                        "data": data,
                        "timestamp": timezone.now().isoformat(),
                    }
                )
            )
        except Exception as exc:
            await self.send(
                text_data=json.dumps(
                    {"type": "error", "message": f"Failed to get latest data: {exc}"}
                )
            )

    async def send_historical_data(self, hours=24):
        try:
            data = await self.get_historical_data(hours)
            await self.send(
                text_data=json.dumps(
                    {
                        "type": "historical_data",
                        "data": data,
                        "hours": hours,
                        "timestamp": timezone.now().isoformat(),
                    }
                )
            )
        except Exception as exc:
            await self.send(
                text_data=json.dumps(
                    {"type": "error", "message": f"Failed to get historical data: {exc}"}
                )
            )

    async def device_message(self, event):
        """Group handler — the queue worker broadcasts here after a batch lands.

        The broadcast is only a nudge that something arrived; the payload sent
        to this socket is re-read per connection so each viewer sees their own
        devices and nobody else's.
        """
        try:
            data = await self.get_latest_data()
        except Exception as exc:
            await self.send(
                text_data=json.dumps(
                    {
                        "type": "real_time_update",
                        "error": f"Database query failed: {exc}",
                        "timestamp": timezone.now().isoformat(),
                    }
                )
            )
            return

        await self.send(
            text_data=json.dumps(
                {
                    "type": "real_time_update",
                    "data": data,
                    "timestamp": timezone.now().isoformat(),
                }
            )
        )

    @database_sync_to_async
    def get_latest_data(self):
        """Newest live reading per device owned by this socket's user."""
        from .models import Device, DeviceReading

        devices = Device.objects.select_related("manufacturer").filter(
            user=self.user, is_hidden=False
        )

        rows = []
        for device in devices:
            latest = (
                DeviceReading.objects.filter(device=device, queued_offline=False)
                .order_by("-timestamp")
                .first()
            )
            if not latest:
                continue

            capacity = float(device.capacity or 0)
            power = float(latest.power)
            rows.append(
                {
                    "device_id": device.id,
                    "serial_number": device.serial_number,
                    "name": device.name,
                    "model": device.model,
                    "manufacturer": device.manufacturer.company_name if device.manufacturer else None,
                    "voltage": float(latest.voltage),
                    "current": float(latest.current),
                    "power": power,
                    "temperature": latest.temperature,
                    "humidity": latest.humidity,
                    "grid_connected": latest.grid_connected,
                    "hw_fault": bool(latest.hw_fault) and not is_night_fault(latest, device),
                    "status": device.live_status,
                    "timestamp": latest.timestamp.isoformat(),
                    "capacity": capacity,
                    "efficiency": round(power / capacity * 100, 2) if capacity > 0 else 0,
                }
            )
        return rows

    @database_sync_to_async
    def get_historical_data(self, hours=24):
        """Per-device series plus summary statistics for the last `hours`."""
        from .models import Device, DeviceReading

        end_time = timezone.now()
        start_time = end_time - timedelta(hours=hours)

        history = {}
        devices = Device.objects.select_related("manufacturer").filter(
            user=self.user, is_hidden=False
        )

        for device in devices:
            readings = DeviceReading.objects.filter(
                device=device, timestamp__gte=start_time, timestamp__lte=end_time
            ).order_by("timestamp")

            points = [
                {
                    "timestamp": reading.timestamp.isoformat(),
                    "voltage": float(reading.voltage),
                    "current": float(reading.current),
                    "power": float(reading.power),
                    "temperature": reading.temperature,
                    "humidity": reading.humidity,
                    "grid_connected": reading.grid_connected,
                }
                for reading in readings
            ]

            stats = readings.aggregate(
                avg_power=Avg("power"),
                max_power=Max("power"),
                min_power=Min("power"),
                avg_voltage=Avg("voltage"),
                avg_current=Avg("current"),
                avg_temperature=Avg("temperature"),
            )

            history[device.serial_number] = {
                "device_info": {
                    "id": device.id,
                    "serial_number": device.serial_number,
                    "name": device.name,
                    "model": device.model,
                    "manufacturer": device.manufacturer.company_name if device.manufacturer else None,
                    "capacity": float(device.capacity or 0),
                },
                "data_points": points,
                "statistics": {
                    key: float(value) if value is not None else 0
                    for key, value in stats.items()
                }
                | {"total_points": len(points)},
            }

        return history
