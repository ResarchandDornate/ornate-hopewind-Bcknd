from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from .models import User


class SignUpSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = [
            "email",
            "first_name",
            "last_name",
            "password",
            "role",
            "is_verified",
            "department",
            "contact_number",
        ]
        extra_kwargs = {
            "password": {"write_only": True},
            "first_name": {"required": True},
            "last_name": {"required": True},
        }

    def validate_email(self, value):
        value = value.strip().lower()
        # Domain allow-list lives in settings so a new deployment can widen or
        # narrow it without a code change.
        allowed = getattr(settings, "ALLOWED_EMAIL_DOMAINS", [])
        if allowed:
            domain = value.rsplit("@", 1)[-1]
            if domain not in allowed:
                raise serializers.ValidationError(
                    "Only these email domains are allowed: " + ", ".join(allowed)
                )
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("A user with this email already exists.")
        return value

    def validate_password(self, value):
        try:
            validate_password(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(list(exc.messages))
        return value

    def create(self, validated_data):
        password = validated_data.pop("password")
        validated_data["email"] = validated_data["email"].lower()
        # set_password() hashes — never store the raw value.
        user = User(**validated_data)
        user.set_password(password)
        user.save()
        return user


class UserSerializer(serializers.ModelSerializer):
    name = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ["id", "email", "name", "role", "department", "contact_number", "is_staff"]
        # is_staff gates the inverter start/stop controls in the UI. Read-only:
        # the API enforces it server-side regardless of what the client shows.
        read_only_fields = ["is_staff"]

    def get_name(self, obj):
        return f"{obj.first_name.capitalize()} {obj.last_name.capitalize()}".strip()
