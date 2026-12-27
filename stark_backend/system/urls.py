from rest_framework.routers import DefaultRouter
from django.urls import path, include
from .views import (
    AdListView,
    LastActionListAPIView,
    NotificationViewSet,
    AdViewSet,
    PushTokenRegisterView,
    PushTokenUnregisterView,
    SystemLogListView,
    health_check,
)

router = DefaultRouter()
router.register(r'notifications', NotificationViewSet, basename='notification')
router.register(r'ads', AdViewSet, basename='ads')

urlpatterns = [
    path('healthz/', health_check, name='health-check'),
    path('all/', AdListView.as_view(), name='ad_list_all'),
    path('push-tokens/register/', PushTokenRegisterView.as_view(), name='push-token-register'),
    path('push-tokens/unregister/', PushTokenUnregisterView.as_view(), name='push-token-unregister'),
    path('', include(router.urls)),  
    path('system-logs/', SystemLogListView.as_view(), name='system-logs'),
    path('admin-actions/', LastActionListAPIView.as_view(), name='admin-actions'),
]
