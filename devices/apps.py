from django.apps import AppConfig


class DevicesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "devices"

    def ready(self):
        # Signal registration only - keep this import side-effect free
        # beyond connecting receivers.
        import devices.signals  # noqa: F401
