"""WSGI config for krishna_box_backend."""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "krishna_box_backend.settings")

application = get_wsgi_application()
