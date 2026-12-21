"""
Django settings for krishna_box_backend.

Environment-driven: every deployment-specific value comes from a .env file
sitting next to manage.py (see .env.example). Nothing secret is hard-coded.
"""
import os
from pathlib import Path
import datetime
from dotenv import load_dotenv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.getenv("SECRET_KEY")

if not SECRET_KEY:
    raise Exception("SECRET_KEY is missing from environment variables")

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.getenv("DEBUG", "False").lower() in ("true", "1", "yes")

# Email domains permitted to register. Comma-separated in the environment.
ALLOWED_EMAIL_DOMAINS = [
    d.strip().lower()
    for d in os.getenv(
        "ALLOWED_EMAIL_DOMAINS",
        "ornatesolar.com,ornatesolar.in,gmail.com",
    ).split(",")
    if d.strip()
]

INSTALLED_APPS = [
    # Must precede django.contrib.staticfiles: it is what makes
    # `manage.py runserver` an ASGI server, so the WebSocket routes in
    # asgi.py are served in development too (Channels 4 dropped its own
    # runserver). Production runs daphne directly.
    "daphne",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "rest_framework_simplejwt",
    "corsheaders",
    "django_filters",
    "channels",
    "accounts",
    "master",
    "devices",
]

# ASGI / WebSockets
ASGI_APPLICATION = "krishna_box_backend.asgi.application"

# In-memory channel layer is fine for a single-process deployment. For
# multi-process / multi-server, switch to channels_redis (see README).
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels.layers.InMemoryChannelLayer",
    },
}

# Redis — used ONLY for the MQTT ingestion queue (devices/queue_client.py),
# separate from CHANNEL_LAYERS above. The key prefix namespaces our keys so a
# Redis instance shared with other services cannot collide with ours.
REDIS_HOST = os.getenv("KRISHNA_REDIS_HOST", "redis")
REDIS_PORT = int(os.getenv("KRISHNA_REDIS_PORT", "6379"))
REDIS_DB = int(os.getenv("KRISHNA_REDIS_DB", "0"))
REDIS_KEY_PREFIX = os.getenv("KRISHNA_REDIS_KEY_PREFIX", "krishnabox:")

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ALLOWED_HOSTS = [
    h.strip()
    for h in os.getenv("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
    if h.strip()
]

CSRF_TRUSTED_ORIGINS = [
    o.strip()
    for o in os.getenv("CSRF_TRUSTED_ORIGINS", "http://localhost:8000").split(",")
    if o.strip()
]

ROOT_URLCONF = "krishna_box_backend.urls"

# CORS. Set CORS_ALLOW_ALL_ORIGINS=False and list CORS_ALLOWED_ORIGINS in
# production once the frontend origin is known.
CORS_ALLOW_ALL_ORIGINS = os.getenv("CORS_ALLOW_ALL_ORIGINS", "True").lower() in (
    "true",
    "1",
    "yes",
)
CORS_ALLOWED_ORIGINS = [
    o.strip() for o in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",") if o.strip()
]

CORS_ALLOW_METHODS = [
    "DELETE",
    "GET",
    "OPTIONS",
    "PATCH",
    "POST",
    "PUT",
]

CORS_ALLOW_HEADERS = [
    "accept",
    "accept-encoding",
    "authorization",
    "content-type",
    "dnt",
    "origin",
    "user-agent",
    "x-csrftoken",
    "x-requested-with",
]

# Security hardening — only meaningful once TLS terminates in front of us.
if not DEBUG:
    SECURE_SSL_REDIRECT = os.getenv("SECURE_SSL_REDIRECT", "False").lower() in (
        "true",
        "1",
        "yes",
    )
    SESSION_COOKIE_SECURE = SECURE_SSL_REDIRECT
    CSRF_COOKIE_SECURE = SECURE_SSL_REDIRECT
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_BROWSER_XSS_FILTER = True
    X_FRAME_OPTIONS = "DENY"

# Email
EMAIL_BACKEND = os.getenv("EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = os.getenv("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", 587))
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "True").lower() in ("true", "1", "yes")
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "noreply@example.com")

# Public URL of the frontend — used to build password-reset links.
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:3000")

# Branding used in outgoing emails (OTP, credentials, reset).
PORTAL_NAME = os.getenv("PORTAL_NAME", "Krishna Box")

# MQTT
MQTT_BROKER_HOST = os.getenv("MQTT_BROKER_HOST", "localhost")
MQTT_BROKER_PORT = int(os.getenv("MQTT_BROKER_PORT", 1883))
MQTT_CLIENT_ID = os.getenv("MQTT_CLIENT_ID", "krishna_box_client")
MQTT_USERNAME = os.getenv("MQTT_USERNAME", None)
MQTT_PASSWORD = os.getenv("MQTT_PASSWORD", None)
# Leave unset to infer from the port (8883 = TLS). Set explicitly for a broker
# that uses TLS on a non-standard port.
_mqtt_tls = os.getenv("MQTT_USE_TLS")
MQTT_USE_TLS = None if _mqtt_tls is None else _mqtt_tls.lower() in ("true", "1", "yes")
# Topics the ingestion worker subscribes to (comma-separated in the env).
MQTT_TOPICS = [
    t.strip() for t in os.getenv("MQTT_TOPICS", "device/+/data").split(",") if t.strip()
]
# Remote inverter commands are published straight to the broker the loggers
# subscribe to (HiveMQ Cloud), NOT via the local bridge: that bridge imports all
# of ornate/#, so exporting through it would loop commands back in. Unset host
# = commands disabled (the endpoint returns 503).
CMD_MQTT_HOST = os.getenv("CMD_MQTT_HOST", "")
CMD_MQTT_PORT = int(os.getenv("CMD_MQTT_PORT", 8883))
CMD_MQTT_USERNAME = os.getenv("CMD_MQTT_USERNAME") or None
CMD_MQTT_PASSWORD = os.getenv("CMD_MQTT_PASSWORD") or None
CMD_PUBLISH_TIMEOUT_S = float(os.getenv("CMD_PUBLISH_TIMEOUT_S", 10))

# --- Firmware OTA over MQTT (devices/ota.py, `manage.py run_ota`) ---------
# Uses the same broker credentials as commands (CMD_MQTT_*): the loggers only
# talk to HiveMQ, and OTA replies are not bridged, so the OTA worker holds its
# own connection there for both directions. Topics:
#   <OTA_TOPIC_ROOT>/<serial>/ota/{command,metadata,data}   server -> logger
#   <OTA_TOPIC_ROOT>/<serial>/ota/{ack,request,status}      logger -> server
OTA_TOPIC_ROOT = os.getenv("OTA_TOPIC_ROOT", "devices")
OTA_DEFAULT_CHUNK_SIZE = int(os.getenv("OTA_DEFAULT_CHUNK_SIZE", 4096))
OTA_MAX_FIRMWARE_BYTES = int(os.getenv("OTA_MAX_FIRMWARE_BYTES", 8 * 1024 * 1024))
# Chip every uploaded app image must be built for (image header chip_id).
OTA_EXPECTED_CHIP = os.getenv("OTA_EXPECTED_CHIP", "esp32s3")
# Stop-and-wait: resend a chunk not ACKed within this long, give up after N tries.
OTA_ACK_TIMEOUT_S = float(os.getenv("OTA_ACK_TIMEOUT_S", 20))
OTA_CHUNK_TRIES = int(os.getenv("OTA_CHUNK_TRIES", 6))
# START_UPDATE resent if no READY/REJECTED within this long, N tries in all.
OTA_READY_TIMEOUT_S = float(os.getenv("OTA_READY_TIMEOUT_S", 60))
OTA_START_TRIES = int(os.getenv("OTA_START_TRIES", 3))
# After the last chunk: how long to wait for SUCCESS / ROLLBACK / FAILED.
OTA_FINAL_TIMEOUT_S = float(os.getenv("OTA_FINAL_TIMEOUT_S", 900))
# Timezone the devices stamp their readings in (firmware contract).
DEVICE_TIMEZONE = os.getenv("DEVICE_TIMEZONE", "Asia/Kolkata")
# A device counts as "online" if a live reading arrived within this many minutes.
DEVICE_ONLINE_WINDOW_MINUTES = int(os.getenv("DEVICE_ONLINE_WINDOW_MINUTES", 15))
# Fallback window for devices that never report a poll interval. A v2 gateway
# reporting intv_s overrides it with the contract's 3x rule instead.
DEVICE_MIN_ONLINE_WINDOW_SECONDS = int(os.getenv("DEVICE_MIN_ONLINE_WINDOW_SECONDS", 300))
# How many staleness windows a retained "online" claim is believed for once the
# data stops. Guards against a Last Will that never fired.
DEVICE_LINK_TRUST_MULTIPLIER = int(os.getenv("DEVICE_LINK_TRUST_MULTIPLIER", 20))

# Logging: console everywhere + a rotating file for the ingestion paths.
LOGS_DIR = BASE_DIR / "logs"
LOGS_DIR.mkdir(exist_ok=True)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {name} {process:d} {thread:d} {message}",
            "style": "{",
        },
        "simple": {
            "format": "{levelname} {asctime} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "simple",
        },
        "rotating_file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": LOGS_DIR / "application.log",
            "maxBytes": 10 * 1024 * 1024,  # 10 MB
            "backupCount": 5,
            "formatter": "verbose",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO" if DEBUG else "WARNING",
    },
    "loggers": {
        "devices": {
            "handlers": ["console", "rotating_file"],
            "level": "INFO",
            "propagate": False,
        },
        "django": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        "django.security": {
            "handlers": ["console", "rotating_file"],
            "level": "WARNING",
            "propagate": False,
        },
    },
}

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ],
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
    ],
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
    ],
    # Throttling is OFF. The portal's own polling exceeded the old 1000/hour
    # user rate on a single open dashboard tab (six timers, four of them on a
    # 15s interval ~ 1050 req/h), so the limit fired against the operator
    # watching the site rather than against any abuse. A monitoring UI that
    # locks itself out for the rest of the hour is worse than no limit.
    #
    # The counter also lived in LocMemCache, which is per-process and in-memory:
    # it reset on every restart and would have been counted separately by each
    # worker, so the effective ceiling was never really 1000 anyway.
    #
    # If a limit is wanted again, scope it (DEFAULT_THROTTLE_CLASSES with a
    # ScopedRateThrottle on the auth views) and back it with Redis rather than
    # putting a global cap in front of the dashboard.

    # Set THROTTLE_USER_RATE / THROTTLE_ANON_RATE to re-enable, e.g. "5000/hour".
    **(
        {
            "DEFAULT_THROTTLE_CLASSES": [
                "rest_framework.throttling.AnonRateThrottle",
                "rest_framework.throttling.UserRateThrottle",
            ],
            "DEFAULT_THROTTLE_RATES": {
                "anon": os.getenv("THROTTLE_ANON_RATE"),
                "user": os.getenv("THROTTLE_USER_RATE"),
            },
        }
        if os.getenv("THROTTLE_USER_RATE") or os.getenv("THROTTLE_ANON_RATE")
        else {}
    ),
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 100,
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": datetime.timedelta(
        days=int(os.getenv("JWT_ACCESS_TOKEN_DAYS", 30))
    ),
    "REFRESH_TOKEN_LIFETIME": datetime.timedelta(
        days=int(os.getenv("JWT_REFRESH_TOKEN_DAYS", 30))
    ),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "ALGORITHM": "HS256",
    "SIGNING_KEY": SECRET_KEY,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

WSGI_APPLICATION = "krishna_box_backend.wsgi.application"

# PostgreSQL is the deployment target. DB_ENGINE=sqlite is a local-development
# convenience so the stack runs without a Postgres instance — never use it for a
# deployment: concurrent writes from the API and the queue worker will hit
# "database is locked", and it holds none of the tuning the ingestion path
# assumes.
if os.getenv("DB_ENGINE", "postgresql").lower() == "sqlite":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": os.getenv("DB_NAME") or str(BASE_DIR / "db.sqlite3"),
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.getenv("DB_NAME"),
            "USER": os.getenv("DB_USER"),
            "PASSWORD": os.getenv("DB_PASSWORD"),
            "HOST": os.getenv("DB_HOST", "localhost"),
            "PORT": os.getenv("DB_PORT", "5432"),
            "CONN_MAX_AGE": int(os.getenv("DB_CONN_MAX_AGE", 600)),
            "OPTIONS": {
                "connect_timeout": 10,
            },
        }
    }

AUTH_USER_MODEL = "accounts.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 8},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-in"
TIME_ZONE = "Asia/Kolkata"
USE_TZ = True
USE_I18N = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

if not DEBUG:
    STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = 1209600  # 2 weeks

CSRF_COOKIE_HTTPONLY = True
CSRF_COOKIE_SAMESITE = "Lax"
CSRF_USE_SESSIONS = False

ADMIN_URL = os.getenv("ADMIN_URL", "admin/")
