from django.contrib import admin

from .models import Activation, Device, DeviceAggregate, DeviceReading, Manufacturer


@admin.register(Manufacturer)
class ManufacturerAdmin(admin.ModelAdmin):
    list_display = ["company_name", "country", "email", "phone"]
    search_fields = ["company_name", "country", "gst_number"]
    list_filter = ["country"]


@admin.register(Device)
class DeviceAdmin(admin.ModelAdmin):
    list_display = [
        "id", "name", "serial_number", "device_type", "manufacturer",
        "user", "is_hidden", "last_ingest_at",
    ]
    list_filter = ["device_type", "manufacturer", "is_hidden", "installation_date"]
    search_fields = ["name", "serial_number", "address", "city"]
    readonly_fields = ["last_ingest_at", "last_ingest_was_backlog", "last_ingest_was_quarantined"]


@admin.register(DeviceReading)
class DeviceReadingAdmin(admin.ModelAdmin):
    list_display = [
        "device", "inverter_id", "timestamp", "voltage", "current", "power",
        "temperature", "grid_connected", "hw_fault", "queued_offline",
    ]
    list_filter = ["timestamp", "inverter_id", "grid_connected", "hw_fault", "queued_offline"]
    search_fields = ["device__name", "device__serial_number"]
    date_hierarchy = "timestamp"


@admin.register(DeviceAggregate)
class DeviceAggregateAdmin(admin.ModelAdmin):
    list_display = ["device", "measurement_time", "energy_generated", "avg_power", "data_points_count"]
    list_filter = ["measurement_time"]
    search_fields = ["device__name", "device__serial_number"]
    date_hierarchy = "measurement_time"


@admin.register(Activation)
class ActivationAdmin(admin.ModelAdmin):
    list_display = ["device", "user", "activation_time"]
    list_filter = ["activation_time", "user"]
    search_fields = ["device__name", "device__serial_number"]
    date_hierarchy = "activation_time"


from .models import InverterCommand  # noqa: E402


@admin.register(InverterCommand)
class InverterCommandAdmin(admin.ModelAdmin):
    """Audit log: viewable, never editable or deletable from the admin."""

    list_display = ["created_at", "device", "unit_id", "cmd", "status", "msgid", "requested_by"]
    list_filter = ["cmd", "status"]
    search_fields = ["msgid", "device__serial_number"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


from .models import MeterReading  # noqa: E402


@admin.register(MeterReading)
class MeterReadingAdmin(admin.ModelAdmin):
    """Read-only: telemetry is never edited or deleted by hand."""

    list_display = ["timestamp", "device", "meter_id", "meter_serial", "power", "energy_import_kwh",
                    "energy_export_kwh"]
    list_filter = ["meter_id"]
    search_fields = ["device__serial_number", "meter_serial"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
