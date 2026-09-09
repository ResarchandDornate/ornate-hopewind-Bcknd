"""Authentication API: signup (with OTP verification), signin, password reset.

Response envelope matches the rest of the portal family — every response
carries `success`, `status` and either `data` or `message` — so an existing
frontend can talk to this backend without a client rewrite.
"""

import logging

from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken

from .models import OTP, User
from .serializer import SignUpSerializer, UserSerializer
from .utils import generate_otp, send_email_async

logger = logging.getLogger(__name__)


def get_auth_for_user(user):
    tokens = RefreshToken.for_user(user)
    return {
        "user": UserSerializer(user).data,
        "tokens": {
            "access": str(tokens.access_token),
            "refresh": str(tokens),
        },
    }


class SigninView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        email = (request.data.get("email") or "").strip().lower()
        password = request.data.get("password")

        if not email or not password:
            return Response(
                {
                    "success": False,
                    "status": 400,
                    "message": "Email and password are required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = authenticate(request, email=email, password=password)
        if user is None:
            # Deliberately identical for "no such user" and "wrong password" —
            # distinguishing them turns this endpoint into an account-enumeration
            # oracle.
            return Response(
                {
                    "success": False,
                    "status": 401,
                    "message": "Invalid email or password",
                },
                status=status.HTTP_401_UNAUTHORIZED,
            )

        if not user.is_verified:
            return Response(
                {
                    "success": False,
                    "status": 403,
                    "message": "User not verified",
                    "is_verified": False,
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        user_data = get_auth_for_user(user)
        user_data["user_role"] = user.role
        user_data["is_verified"] = user.is_verified

        return Response(
            {"success": True, "status": 200, "data": user_data},
            status=status.HTTP_200_OK,
        )


class SignupView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        data = request.data.copy()
        role = data.get("role") or User.VIEWER

        # Privileged roles are never self-assignable over a public endpoint —
        # without this check anyone could POST role=Admin and get one.
        if role not in User.SELF_SIGNUP_ROLES:
            return Response(
                {
                    "success": False,
                    "status": 403,
                    "message": (
                        "This role cannot be self-registered. "
                        "Ask an administrator to create the account."
                    ),
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        data["role"] = role
        # Self-signup always starts unverified — OTP flips it.
        data["is_verified"] = False

        serializer = SignUpSerializer(data=data)
        if not serializer.is_valid():
            return Response(
                {
                    "success": False,
                    "status": 400,
                    "message": "Validation failed",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = serializer.save()
        otp = generate_otp(user.email)
        send_email_async(
            f"OTP for {settings.PORTAL_NAME}",
            f"Your {settings.PORTAL_NAME} verification code is {otp.otp}. "
            "It expires in 5 minutes.",
            [user.email],
        )

        return Response(
            {
                "success": True,
                "status": 201,
                "message": "Account created. OTP sent for verification.",
            },
            status=status.HTTP_201_CREATED,
        )


class VerifyOTPView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        email = (request.data.get("email") or "").strip().lower()
        entered_otp = request.data.get("otp")

        if not email or not entered_otp:
            return Response(
                {"success": False, "status": 400, "message": "Email and OTP are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            otp = OTP.objects.get(email=email)
            user = User.objects.get(email=email)
        except (OTP.DoesNotExist, User.DoesNotExist):
            return Response(
                {"success": False, "status": 404, "message": "No pending OTP for this email"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not otp.is_valid(entered_otp):
            return Response(
                {"success": False, "status": 400, "message": "OTP expired or incorrect"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        otp.delete()
        user.is_verified = True
        user.save(update_fields=["is_verified", "updated_at"])

        user_data = get_auth_for_user(user)
        user_data["user_role"] = user.role

        return Response(
            {
                "success": True,
                "status": 200,
                "message": "OTP verified successfully",
                "data": user_data,
            },
            status=status.HTTP_200_OK,
        )


class SendOTPView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        email = (request.data.get("email") or "").strip().lower()
        try:
            User.objects.get(email=email)
        except User.DoesNotExist:
            # Same response either way — do not confirm whether an account exists.
            return Response(
                {"success": True, "status": 200, "message": "OTP sent if the account exists"},
                status=status.HTTP_200_OK,
            )

        otp = generate_otp(email)
        send_email_async(
            f"OTP for {settings.PORTAL_NAME}",
            f"Your {settings.PORTAL_NAME} verification code is {otp.otp}. "
            "It expires in 5 minutes.",
            [email],
        )

        return Response(
            {"success": True, "status": 200, "message": "OTP sent if the account exists"},
            status=status.HTTP_200_OK,
        )


class MeView(APIView):
    """Current user — lets the frontend rehydrate a session from a stored token."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(
            {
                "success": True,
                "status": 200,
                "data": UserSerializer(request.user).data,
            },
            status=status.HTTP_200_OK,
        )


class FetchUserView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        role = request.query_params.get("role")
        users = User.objects.all()
        if role:
            users = users.filter(role=role)
        users = users.order_by("first_name")

        data = [
            {
                "id": user.id,
                "name": user.full_name or user.email,
                "email": user.email,
                "role": user.role,
                "department": user.department,
            }
            for user in users
        ]

        return Response(
            {"success": True, "status": 200, "data": data},
            status=status.HTTP_200_OK,
        )


class ResetPasswordView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        email = (request.data.get("email") or "").strip().lower()
        try:
            user = User.objects.get(email=email)
        except User.DoesNotExist:
            # Uniform response — see SendOTPView.
            return Response(
                {
                    "success": True,
                    "status": 200,
                    "message": "If that account exists, a reset link has been sent.",
                },
                status=status.HTTP_200_OK,
            )

        token = default_token_generator.make_token(user)
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        reset_url = f"{settings.FRONTEND_URL}/reset-password/?uid={uid}&token={token}"

        send_email_async(
            f"{settings.PORTAL_NAME} password reset",
            f"Use the link below to reset your password:\n{reset_url}",
            [user.email],
        )

        return Response(
            {
                "success": True,
                "status": 200,
                "message": "If that account exists, a reset link has been sent.",
            },
            status=status.HTTP_200_OK,
        )


class ConfirmResetPasswordView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        # Accept uid/token from either the query string or the body so the
        # frontend can forward the link parameters however it prefers.
        uid = request.query_params.get("uid") or request.data.get("uid")
        token = request.query_params.get("token") or request.data.get("token")
        new_password = request.data.get("new_password")

        if not uid or not token or not new_password:
            return Response(
                {
                    "success": False,
                    "status": 400,
                    "message": "uid, token and new_password are required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            user_pk = urlsafe_base64_decode(uid).decode()
            user = User.objects.get(pk=user_pk)
        except (User.DoesNotExist, ValueError, TypeError, UnicodeDecodeError):
            return Response(
                {"success": False, "status": 400, "message": "Invalid reset link"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not default_token_generator.check_token(user, token):
            return Response(
                {"success": False, "status": 400, "message": "Invalid or expired token"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            validate_password(new_password, user=user)
        except DjangoValidationError as exc:
            return Response(
                {
                    "success": False,
                    "status": 400,
                    "message": "Password rejected",
                    "errors": list(exc.messages),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.set_password(new_password)
        user.save()

        return Response(
            {"success": True, "status": 200, "message": "Password has been reset successfully."},
            status=status.HTTP_200_OK,
        )


class ChangePasswordView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        old_password = request.data.get("old_password")
        new_password = request.data.get("new_password")

        if not old_password or not new_password:
            return Response(
                {
                    "success": False,
                    "status": 400,
                    "message": "old_password and new_password are required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not request.user.check_password(old_password):
            return Response(
                {"success": False, "status": 400, "message": "Current password is incorrect"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            validate_password(new_password, user=request.user)
        except DjangoValidationError as exc:
            return Response(
                {
                    "success": False,
                    "status": 400,
                    "message": "Password rejected",
                    "errors": list(exc.messages),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        request.user.set_password(new_password)
        request.user.save()

        return Response(
            {"success": True, "status": 200, "message": "Password changed successfully"},
            status=status.HTTP_200_OK,
        )
