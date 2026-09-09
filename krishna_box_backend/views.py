from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView


class Home(APIView):
    """Unauthenticated liveness probe — used by the deploy health check."""

    permission_classes = [AllowAny]

    def get(self, request):
        return Response(
            {
                "status": "ok",
                "service": "Krishna Box API",
                "version": "1.0.0",
            }
        )
