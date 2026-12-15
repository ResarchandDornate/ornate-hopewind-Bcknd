from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from devices.models import Device, DeviceReading, InverterUnit


@override_settings(ALLOWED_HOSTS=["testserver"])
class InverterRenameTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(email="nm@example.com", password="x" * 12)
        self.device = Device.objects.create(user=user, serial_number="GW-NAME")
        InverterUnit.objects.create(device=self.device, unit_id=1, serial_number="S1")
        DeviceReading.objects.create(device=self.device, inverter_id=2,
                                     timestamp=timezone.now() - timedelta(minutes=1), power=10)
        self.client = APIClient()
        self.client.force_authenticate(user=user)

    def url(self, unit):
        return f"/api/devices/devices/{self.device.id}/units/{unit}/rename/"

    def names(self):
        r = self.client.get(f"/api/devices/devices/{self.device.id}/units/")
        return {u["unit_id"]: u["name"] for u in r.json()["units"]}

    def test_rename_and_reset(self):
        r = self.client.patch(self.url(1), {"name": "  Fronius Roof  "}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.names()[1], "Fronius Roof")
        self.client.patch(self.url(1), {"name": ""}, format="json")
        self.assertIsNone(self.names()[1])

    def test_reporting_only_unit_gets_a_row(self):
        r = self.client.patch(self.url(2), {"name": "SolarEdge"}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(InverterUnit.objects.get(device=self.device, unit_id=2).name, "SolarEdge")

    def test_unknown_unit_and_long_name(self):
        self.assertEqual(self.client.patch(self.url(9), {"name": "x"}, format="json").status_code, 404)
        self.assertEqual(self.client.patch(self.url(1), {"name": "x" * 81}, format="json").status_code, 400)

    def test_other_users_device_is_hidden(self):
        other = get_user_model().objects.create_user(email="o@example.com", password="x" * 12)
        c = APIClient()
        c.force_authenticate(user=other)
        self.assertEqual(c.patch(self.url(1), {"name": "x"}, format="json").status_code, 404)
