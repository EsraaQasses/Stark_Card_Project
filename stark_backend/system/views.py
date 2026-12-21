from rest_framework import mixins, viewsets, permissions, generics, status
from rest_framework.pagination import PageNumberPagination
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.decorators import action
from drf_spectacular.utils import extend_schema
from django.db import connection
from django.http import JsonResponse
from django.views.decorators.http import require_GET
from .models import Ad, LastAction, Notification, PushDeviceToken, SystemLog
from .serializers import (
    AdSerializer,
    LastActionSerializer,
    NotificationSerializer,
    PushDeviceTokenSerializer,
    PushDeviceTokenUnregisterSerializer,
    PushDeviceTokenRegisterResponseSerializer,
    PushDeviceTokenUnregisterResponseSerializer,
    SystemLogSerializer,
)
from users.permissions import IsAdminUser
from system.models import log_admin_action


@require_GET
def health_check(request):
    """Minimal readiness probe that confirms the configured database is reachable."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        return JsonResponse({"status": "unavailable"}, status=503)
    return JsonResponse({"status": "ok"})

# الإشعارات
class NotificationPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class NotificationViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet):
    serializer_class = NotificationSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = NotificationPagination
    queryset = Notification.objects.none()

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.queryset
        return Notification.objects.filter(recipient=self.request.user).order_by('-created_at', '-id')

    def perform_update(self, serializer):
        if "is_read" in serializer.validated_data:
            serializer.save(is_read=serializer.validated_data["is_read"])
        else:
            serializer.save()

    @action(detail=False, methods=["get"], url_path="unread-count")
    def unread_count(self, request):
        count = Notification.objects.filter(recipient=request.user, is_read=False).count()
        return Response({"unread": count})

    @action(detail=False, methods=["post"], url_path="mark-all-read")
    def mark_all_read(self, request):
        updated = Notification.objects.filter(recipient=request.user, is_read=False).update(is_read=True)
        return Response({"updated": updated})


class PushTokenRegisterView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=PushDeviceTokenSerializer, responses=PushDeviceTokenRegisterResponseSerializer)
    def post(self, request):
        serializer = PushDeviceTokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        token = serializer.validated_data["token"]
        platform = serializer.validated_data["platform"]

        device, created = PushDeviceToken.objects.update_or_create(
            token=token,
            defaults={
                "user": request.user,
                "platform": platform,
                "is_active": True,
            },
        )
        return Response(
            {
                "registered": True,
                "created": created,
                "token": device.token,
                "platform": device.platform,
                "is_active": device.is_active,
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class PushTokenUnregisterView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=PushDeviceTokenUnregisterSerializer, responses=PushDeviceTokenUnregisterResponseSerializer)
    def post(self, request):
        serializer = PushDeviceTokenUnregisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        updated = PushDeviceToken.objects.filter(
            user=request.user,
            token=serializer.validated_data["token"],
        ).update(is_active=False)
        return Response({"unregistered": True, "updated": updated})


# تحكم بالإعلانات (للأدمن فقط)
class AdViewSet(viewsets.ModelViewSet):
    serializer_class = AdSerializer
    permission_classes = [IsAdminUser]
    
    def get_queryset(self):
        # Return active ads by default, admin can see all
        if getattr(self.request.user, 'role', None) == 'admin':
            return Ad.objects.all().order_by('-created_at')
        return Ad.objects.filter(is_active=True).order_by('-created_at')

    def create(self, request, *args, **kwargs):
        response = super().create(request, *args, **kwargs)
        log_admin_action(
            admin=request.user,
            action_type='create_ad',
            description=f'Created ad: {request.data.get("title", "New Ad")}'
        )
        return Response({
            "message": "تمت إضافة إعلان بنجاح ✅",
            "data": response.data
        }, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        response = super().update(request, *args, **kwargs)
        log_admin_action(
            admin=request.user,
            action_type='update_ad',
            description=f'Updated ad ID: {kwargs.get("pk")}'
        )
        return Response({
            "message": "تم تعديل الإعلان بنجاح ✅",
            "data": response.data
        }, status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        ad_title = instance.title
        self.perform_destroy(instance)
        log_admin_action(
            admin=request.user,
            action_type='delete_ad',
            description=f'Deleted ad: {ad_title}'
        )
        return Response({
            "message": "تم حذف الإعلان بنجاح ❌"
        }, status=status.HTTP_200_OK)


# عرض الإعلانات للمستخدمين (فقط الإعلانات النشطة)
class AdListView(generics.ListAPIView):
    serializer_class = AdSerializer
    permission_classes = [IsAuthenticated]
    
    def get_queryset(self):
        return Ad.objects.filter(is_active=True).order_by('-created_at')


class SystemLogListView(APIView):
    permission_classes = [IsAuthenticated, IsAdminUser]

    @extend_schema(responses=SystemLogSerializer(many=True))
    def get(self, request):
        user = request.user
        if getattr(user, "role", None) != "admin":
            return Response({"detail": "غير مصرح لك."}, status=403)

        logs = SystemLog.objects.all().order_by('-created_at')
        serializer = SystemLogSerializer(logs, many=True)
        return Response(serializer.data)


class LastActionListAPIView(APIView):
    permission_classes = [IsAdminUser]

    @extend_schema(responses=LastActionSerializer(many=True))
    def get(self, request):
        actions = LastAction.objects.all().order_by('-created_at')
        serializer = LastActionSerializer(actions, many=True)
        return Response(serializer.data)
