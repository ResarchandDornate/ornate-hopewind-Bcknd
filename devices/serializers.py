from rest_framework import serializers

from .solar import is_night_fault, strip_fault_fields

from .models import Activation, Device, DeviceAggregate, DeviceReading, Manufacturer


class ManufacturerSerializer(serializers.ModelSerializer):
    class Meta:
        model = Manufacturer
        fields = [
            "id", "company_name", "company_alias", "company_address", "phone",
            "email", "country", "website", "gst_number", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_gst_number(self, value):
        if value and len(value) != 15:
            raise serializers.ValidationError("GST number must be 15 characters long.")
        return value


class DeviceSerializer(serializers.ModelSerializer):
    manufacturer = ManufacturerSerializer(read_only=True)
    manufacturer_id = serializers.PrimaryKeyRelatedField(
        queryset=Manufacturer.objects.all(),
        source="manufacturer",
        write_only=True,
        required=False,
        allow_null=True,
    )
    user = serializers.PrimaryKeyRelatedField(read_only=True)
    status = serializers.CharField(source="live_status", read_only=True)
    is_online = serializers.BooleanField(read_only=True)
    last_seen = serializers.DateTimeField(source="last_seen_at", read_only=True)
    # When we last HEARD from the device, as opposed to the timestamp the
    # device wrote into the payload. The two differ whenever a logger's clock
    # is unsynced, and the first is what "online" actually means.
    last_heard_at = serializers.DateTimeField(source="last_ingest_at", read_only=True)

    class Meta:
        model = Device
        fields = [
            "id", "user", "manufacturer", "manufacturer_id", "name", "device_type",
            "model", "description", "serial_number", "firmware_version", "firmware_reported", "capacity",
            "installation_date", "address", "city", "state", "country", "latitude",
            "longitude", "is_hidden", "status", "is_online", "last_seen",
            "last_heard_at", "link_state", "link_state_since", "link_path",
            "poll_interval_s", "units_configured", "units_answering",
            "created_at", "updated_at",
        ]
        read_only_fields = ["id", "user", "firmware_reported", "created_at", "updated_at"]

    def validate_serial_number(self, value):
        # Exclude self on update, or every PATCH that echoes the serial back
        # would fail its own uniqueness check.
        qs = Device.objects.filter(serial_number=value)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A device with this serial number already exists.")
        return value

    def validate_capacity(self, value):
        if value < 0:
            raise serializers.ValidationError("Capacity cannot be negative.")
        return value

    def validate_latitude(self, value):
        if value is not None and not (-90 <= value <= 90):
            raise serializers.ValidationError("Latitude must be between -90 and 90.")
        return value

    def validate_longitude(self, value):
        if value is not None and not (-180 <= value <= 180):
            raise serializers.ValidationError("Longitude must be between -180 and 180.")
        return value


class ActivationSerializer(serializers.ModelSerializer):
    device = serializers.PrimaryKeyRelatedField(queryset=Device.objects.all())
    user = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = Activation
        fields = ["id", "device", "user", "activation_time", "created_at", "updated_at"]
        read_only_fields = ["id", "user", "activation_time", "created_at", "updated_at"]

    def validate_device(self, value):
        if value.user != self.context["request"].user:
            raise serializers.ValidationError("You do not have permission to access this device.")
        return value


class DeviceReadingSerializer(serializers.ModelSerializer):
    device = serializers.PrimaryKeyRelatedField(queryset=Device.objects.all())
    serial_number = serializers.CharField(source="device.serial_number", read_only=True)
    # Derived, not stored: dc_power is the DC-side input (V x I) and delta the
    # conversion loss/gain against the reported AC power. Computed from columns
    # already on the row, so no migration is involved.
    dc_power = serializers.SerializerMethodField()
    delta = serializers.SerializerMethodField()

    class Meta:
        model = DeviceReading
        fields = [
            "id", "device", "serial_number", "timestamp",
            # AC summary
            "voltage", "current", "power", "power_factor", "grid_connected",
            # AC line-to-line (utility three-phase) and per phase
            "voltage_ab", "voltage_bc", "voltage_ca",
            "voltage_a", "voltage_b", "voltage_c",
            "current_a", "current_b", "current_c",
            "grid_frequency", "reactive_power", "apparent_power",
            # DC side
            "dc_voltage", "dc_current", "dc_power", "total_dc_power",
            "pv_strings", "mppt_inputs", "delta",
            # Counters
            "today_energy_kwh", "total_energy_kwh",
            "today_runtime_hours", "total_runtime_hours",
            # Health
            "temperature", "humidity", "internal_temperature", "heatsink_temperature",
            "insulation_resistance", "leakage_current", "efficiency",
            # Status
            "device_status", "inverter_id", "fault_bitmask", "hw_fault",
            "active_faults", "active_alarms", "fault_words",
            "metrics", "queued_offline", "timestamp_is_estimated", "created_at",
        ]
        read_only_fields = ["id", "created_at"]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Night-time zero-generation faults are hidden from every screen; the
        # stored reading is untouched (see solar.is_night_fault).
        if is_night_fault(instance):
            strip_fault_fields(data)
        return data

    def get_dc_power(self, obj):
        # Prefer the device's reported DC total (it covers every string); fall
        # back to V x I, which only describes a single-string device.
        if obj.total_dc_power is not None:
            return obj.total_dc_power
        if obj.dc_voltage is None or obj.dc_current is None:
            return None
        return obj.dc_voltage * obj.dc_current

    def get_delta(self, obj):
        dc_power = self.get_dc_power(obj)
        if dc_power is None or obj.power is None:
            return None
        return obj.power - dc_power

    def validate_device(self, value):
        if value.user != self.context["request"].user:
            raise serializers.ValidationError("You do not have permission to access this device.")
        return value


class DeviceAggregateSerializer(serializers.ModelSerializer):
    device = serializers.PrimaryKeyRelatedField(queryset=Device.objects.all())
    serial_number = serializers.CharField(source="device.serial_number", read_only=True)

    class Meta:
        model = DeviceAggregate
        fields = [
            "id", "device", "serial_number", "inverter_id", "measurement_time",
            "energy_generated", "avg_power", "data_points_count",
            "created_at", "updated_at",
        ]
        read_only_fields = ["id", "avg_power", "data_points_count", "created_at", "updated_at"]

    def validate_energy_generated(self, value):
        if value < 0:
            raise serializers.ValidationError("Energy generated cannot be negative.")
        return value

    def validate_device(self, value):
        if value.user != self.context["request"].user:
            raise serializers.ValidationError("You do not have permission to access this device.")
        return value
