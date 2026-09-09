from django.urls import path

from .views import (
    ChangePasswordView,
    ConfirmResetPasswordView,
    FetchUserView,
    MeView,
    ResetPasswordView,
    SendOTPView,
    SigninView,
    SignupView,
    VerifyOTPView,
)

urlpatterns = [
    path("signin/", SigninView.as_view(), name="signin"),
    path("signup/", SignupView.as_view(), name="signup"),
    path("verify-otp/", VerifyOTPView.as_view(), name="verify-otp"),
    path("send-otp/", SendOTPView.as_view(), name="send-otp"),
    path("me/", MeView.as_view(), name="me"),
    path("fetch-user/", FetchUserView.as_view(), name="fetch-user"),
    path("reset-password/", ResetPasswordView.as_view(), name="reset-password"),
    path(
        "confirm-reset-password/",
        ConfirmResetPasswordView.as_view(),
        name="confirm-reset-password",
    ),
    path("change-password/", ChangePasswordView.as_view(), name="change-password"),
]
