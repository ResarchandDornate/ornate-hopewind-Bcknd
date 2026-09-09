import random

from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.db import models
from django.utils import timezone


class CustomUserManager(BaseUserManager):
    """Email-as-username manager — this project has no usable `username`."""

    def create_user(self, email, password=None, **extra_fields):
        if not email:
            raise ValueError("The Email field must be set")
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)

        if extra_fields.get("is_staff") is not True:
            raise ValueError("Superuser must have is_staff=True.")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("Superuser must have is_superuser=True.")

        extra_fields.setdefault("role", User.ADMIN)
        extra_fields.setdefault("is_verified", True)

        return self.create_user(email, password, **extra_fields)


class User(AbstractUser):
    """Portal user. Logs in with `email`; `username` is kept only because
    AbstractUser declares it, and is neither unique nor required."""

    email = models.EmailField(unique=True)
    username = models.CharField(max_length=150, unique=False, blank=True, null=True)
    department = models.CharField(max_length=100, default="", blank=True)
    contact_number = models.CharField(max_length=15, default="", blank=True)
    is_verified = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    ADMIN = "Admin"
    MANAGER = "Manager"
    TECHNICIAN = "Technician"
    VIEWER = "Viewer"

    ROLE_CHOICES = [
        (ADMIN, "Admin"),
        (MANAGER, "Manager"),
        (TECHNICIAN, "Technician"),
        (VIEWER, "Viewer"),
    ]

    # Roles a user may self-register with. Anything else has to be created by
    # an admin — a signup request asking for one is rejected.
    SELF_SIGNUP_ROLES = {VIEWER}

    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default=VIEWER)

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    objects = CustomUserManager()

    def __str__(self):
        return self.email

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip()


class OTP(models.Model):
    """Single-use, 5-minute email verification code. One row per email —
    requesting a new code replaces the old one (see accounts.utils)."""

    email = models.EmailField(unique=True)
    otp = models.CharField(max_length=6)
    expiry_time = models.DateTimeField()

    @classmethod
    def create(cls, email):
        otp_instance = cls()
        otp_instance.email = email
        otp_instance.otp = str(random.randint(100000, 999999))
        otp_instance.expiry_time = timezone.now() + timezone.timedelta(minutes=5)
        return otp_instance

    def is_valid(self, user_otp):
        return self.otp == str(user_otp) and timezone.now() <= self.expiry_time

    def __str__(self):
        return f"OTP for {self.email} (expires {self.expiry_time:%Y-%m-%d %H:%M})"
