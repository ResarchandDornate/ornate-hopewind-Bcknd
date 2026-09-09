"""
ASGI config for krishna_box_backend.

Serves both HTTP and the WebSocket telemetry stream. Django is set up BEFORE
importing devices.routing, because that import pulls in consumers which touch
the app registry.
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "krishna_box_backend.settings")

django_asgi_app = get_asgi_application()

from channels.routing import ProtocolTypeRouter, URLRouter  # noqa: E402
from channels.security.websocket import AllowedHostsOriginValidator  # noqa: E402

import devices.routing  # noqa: E402

from .ws_auth import JWTAuthMiddlewareStack  # noqa: E402

application = ProtocolTypeRouter(
    {
        "http": django_asgi_app,
        # JWT-aware stack: the SPA holds a bearer token and never establishes a
        # Django session, so session auth alone would leave every socket
        # anonymous. See ws_auth.py.
        "websocket": AllowedHostsOriginValidator(
            JWTAuthMiddlewareStack(URLRouter(devices.routing.websocket_urlpatterns))
        ),
    }
)
