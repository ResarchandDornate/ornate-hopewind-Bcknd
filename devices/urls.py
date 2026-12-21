from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (
    ActivationViewSet,
    DeviceAggregateViewSet,
    DeviceReadingViewSet,
    DeviceViewSet,
    HealthViewSet,
    ManufacturerViewSet,
    MQTTViewSet,
)
from .ota_views import FirmwareReleaseViewSet, OtaCampaignViewSet

router = DefaultRouter()
router.register("manufacturers", ManufacturerViewSet, basename="manufacturer")
router.register("devices", DeviceViewSet, basename="device")
router.register("activations", ActivationViewSet, basename="activation")
router.register("readings", DeviceReadingViewSet, basename="reading")
router.register("aggregates", DeviceAggregateViewSet, basename="aggregate")
router.register("mqtt", MQTTViewSet, basename="mqtt")
router.register("health", HealthViewSet, basename="health")
router.register("ota/releases", FirmwareReleaseViewSet, basename="ota-release")
router.register("ota/campaigns", OtaCampaignViewSet, basename="ota-campaign")

urlpatterns = [
    path("", include(router.urls)),
]
