"""JWT authentication for Channels WebSocket connections.

Channels' stock AuthMiddlewareStack authenticates from the session cookie. The
frontend is a token-based SPA that never establishes a Django session, so under
that stack every socket arrives anonymous and the consumer rejects it.

Browsers cannot set custom headers on a WebSocket handshake, so the token comes
in as a query parameter: ws://host/ws/devices/data/?token=<access token>.

That does put the token in the URL, where it can reach server access logs — an
accepted trade-off for browser WebSockets, and the reason access tokens should
stay short-lived. Anything longer-lived belongs in a session cookie instead.
"""

from urllib.parse import parse_qs

from channels.auth import AuthMiddlewareStack
from channels.db import database_sync_to_async
from channels.middleware import BaseMiddleware
from django.contrib.auth.models import AnonymousUser


@database_sync_to_async
def get_user_from_token(raw_token):
    # Imported lazily: this module is imported from asgi.py, which must not pull
    # in models before django.setup() has run.
    from django.contrib.auth import get_user_model
    from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
    from rest_framework_simplejwt.tokens import AccessToken

    User = get_user_model()
    try:
        token = AccessToken(raw_token)
        user = User.objects.get(id=token["user_id"])
    except (InvalidToken, TokenError, KeyError, User.DoesNotExist):
        return AnonymousUser()

    # Mirror the REST layer: a deactivated account keeps no access just because
    # it still holds a signed token.
    if not user.is_active:
        return AnonymousUser()
    return user


class JWTAuthMiddleware(BaseMiddleware):
    """Populate scope["user"] from a `token` query parameter."""

    async def __call__(self, scope, receive, send):
        # Leave an already-authenticated scope alone, so this composes with the
        # session stack rather than overriding it.
        if scope.get("user") is not None and scope["user"].is_authenticated:
            return await super().__call__(scope, receive, send)

        query = parse_qs(scope.get("query_string", b"").decode())
        tokens = query.get("token") or []
        scope["user"] = await get_user_from_token(tokens[0]) if tokens else AnonymousUser()

        return await super().__call__(scope, receive, send)


def JWTAuthMiddlewareStack(inner):
    """Session auth first, then the JWT query parameter as a fallback."""
    return JWTAuthMiddleware(AuthMiddlewareStack(inner))
