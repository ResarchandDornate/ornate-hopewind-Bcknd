from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from .models import OTP

User = get_user_model()


class SignupFlowTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def test_signup_creates_unverified_user_and_otp(self):
        response = self.client.post(
            reverse("signup"),
            {
                "email": "new.user@gmail.com",
                "first_name": "New",
                "last_name": "User",
                "password": "a-strong-passphrase-42",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)

        user = User.objects.get(email="new.user@gmail.com")
        self.assertFalse(user.is_verified)
        self.assertEqual(user.role, User.VIEWER)
        self.assertTrue(OTP.objects.filter(email="new.user@gmail.com").exists())

    def test_privileged_role_cannot_be_self_assigned(self):
        response = self.client.post(
            reverse("signup"),
            {
                "email": "sneaky@gmail.com",
                "first_name": "S",
                "last_name": "N",
                "password": "a-strong-passphrase-42",
                "role": User.ADMIN,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(User.objects.filter(email="sneaky@gmail.com").exists())

    def test_disallowed_email_domain_is_rejected(self):
        response = self.client.post(
            reverse("signup"),
            {
                "email": "someone@not-allowed.example",
                "first_name": "A",
                "last_name": "B",
                "password": "a-strong-passphrase-42",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_otp_verification_marks_user_verified_and_returns_tokens(self):
        self.client.post(
            reverse("signup"),
            {
                "email": "verify.me@gmail.com",
                "first_name": "V",
                "last_name": "M",
                "password": "a-strong-passphrase-42",
            },
            format="json",
        )
        otp = OTP.objects.get(email="verify.me@gmail.com")

        response = self.client.post(
            reverse("verify-otp"),
            {"email": "verify.me@gmail.com", "otp": otp.otp},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("access", response.data["data"]["tokens"])
        self.assertTrue(User.objects.get(email="verify.me@gmail.com").is_verified)
        self.assertFalse(OTP.objects.filter(email="verify.me@gmail.com").exists())


class SigninTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="signin@gmail.com", password="a-strong-passphrase-42", is_verified=True
        )

    def test_valid_credentials_return_tokens(self):
        response = self.client.post(
            reverse("signin"),
            {"email": "signin@gmail.com", "password": "a-strong-passphrase-42"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("access", response.data["data"]["tokens"])

    def test_wrong_password_is_401(self):
        response = self.client.post(
            reverse("signin"),
            {"email": "signin@gmail.com", "password": "wrong-password"},
            format="json",
        )
        self.assertEqual(response.status_code, 401)

    def test_unknown_and_wrong_password_are_indistinguishable(self):
        # Identical responses — otherwise this endpoint enumerates accounts.
        unknown = self.client.post(
            reverse("signin"),
            {"email": "nobody@gmail.com", "password": "a-strong-passphrase-42"},
            format="json",
        )
        wrong = self.client.post(
            reverse("signin"),
            {"email": "signin@gmail.com", "password": "wrong-password"},
            format="json",
        )
        self.assertEqual(unknown.status_code, wrong.status_code)
        self.assertEqual(unknown.data["message"], wrong.data["message"])

    def test_unverified_user_cannot_sign_in(self):
        User.objects.create_user(
            email="unverified@gmail.com", password="a-strong-passphrase-42", is_verified=False
        )
        response = self.client.post(
            reverse("signin"),
            {"email": "unverified@gmail.com", "password": "a-strong-passphrase-42"},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(response.data["is_verified"])
