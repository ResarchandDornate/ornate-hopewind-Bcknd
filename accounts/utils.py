import logging
import threading

from django.conf import settings
from django.core.mail import send_mail

from .models import OTP

logger = logging.getLogger(__name__)


def generate_otp(email):
    """Issue a fresh OTP for `email`, replacing any outstanding one.

    Replacing rather than reusing means a leaked-but-unused code stops working
    the moment the user asks for another.
    """
    OTP.objects.filter(email=email).delete()
    otp_instance = OTP.create(email)
    otp_instance.save()
    return otp_instance


def send_email_async(subject, message, recipient_list):
    """Fire-and-forget email.

    SMTP round-trips are slow enough to dominate a signup request, and a
    delivery failure must never fail the request that triggered it — the user
    is already created / the OTP already stored.
    """

    def _send():
        try:
            send_mail(
                subject,
                message,
                settings.DEFAULT_FROM_EMAIL or settings.EMAIL_HOST_USER,
                recipient_list,
                fail_silently=False,
            )
        except Exception:
            logger.exception("Failed to send email | recipients=%s", recipient_list)

    threading.Thread(target=_send, daemon=True).start()
