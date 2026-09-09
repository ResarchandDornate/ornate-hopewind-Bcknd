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

router = DefaultRouter()
router.register("manufacturers", ManufacturerViewSet, basename="manufacturer")
router.register("devices", DeviceViewSet, basename="device")
router.register("activations", ActivationViewSet, basename="activation")
router.register("readings", DeviceReadingViewSet, basename="reading")
router.register("aggregates", DeviceAggregateViewSet, basename="aggregate")
router.register("mqtt", MQTTViewSet, basename="mqtt")
router.register("health", HealthViewSet, basename="health")

urlpatterns = [
    path("", include(router.urls)),
]
