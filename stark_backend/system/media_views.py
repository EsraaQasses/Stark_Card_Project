"""Local filesystem delivery. No URL tokens, public directory aliases or blanket staff access."""
import hashlib
import os
from io import BytesIO
import stat
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.http import FileResponse, Http404
from django.utils.cache import patch_vary_headers
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.authentication import SessionAuthentication
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from users.authentication import VersionedJWTAuthentication

PUBLIC = frozenset({"products", "sections", "ads_images"})


def _receipt(user, name):
    from all_requests.models import Request
    from shipping.models import StandardShippingRequest

    # Both viewsets restrict agents to their currently assigned customers.
    # AgentShippingRequest has no receipt_image and never grants file access.
    if user.role == "admin":
        scope = Q()
    elif user.role == "agent":
        scope = Q(user__agent_id=user.pk)
    else:
        scope = Q(user_id=user.pk)
    return any(model.objects.filter(scope, receipt_image=name).exists()
               for model in (Request, StandardShippingRequest))


def _allowed(user, name):
    folder = name.partition("/")[0]
    authenticated = user.is_authenticated
    if authenticated and (not user.is_active or user.is_banned):
        return False
    admin = authenticated and user.role == "admin"
    if folder in PUBLIC:
        from store.models import Product, Section
        from system.models import Ad

        model = {"products": Product, "sections": Section, "ads_images": Ad}[folder]
        records = model.objects.filter(image=name)
        if not admin:
            records = records.filter(is_active=True)
            if model is Product:
                records = records.filter(administrator_disabled=False, section__is_active=True)
        return records.exists()
    if not authenticated:
        return False
    if folder == "receipts":
        return _receipt(user, name)
    if folder == "avatars":
        records = get_user_model().objects.filter(avatar=name)
        return (records if admin else records.filter(pk=user.pk)).exists()
    if folder == "qr_codes":
        from qr_code.models import UserQRCode
        records = UserQRCode.objects.filter(qr_code=name)
        return (records if admin else records.filter(user_id=user.pk)).exists()
    if folder == "payment_methods":
        from payment_methods.models import PaymentMethod
        methods = PaymentMethod.objects.all()
        if not admin:
            methods = methods.filter(is_active=True)
        return methods.filter(Q(icon_url=name) | Q(qr_image=name) |
                              Q(instruction_image=name) | Q(additional_images__image=name)).exists()
    return False


def _open(parts):
    # Pin each directory descriptor until the next component has been opened.
    # Production requires Linux local storage. Do not follow symlinks.
    root = Path(settings.MEDIA_ROOT)
    if not root.is_absolute():
        raise Http404
    if os.name == "nt":
        # Development only. Windows lacks openat and O_NOFOLLOW.
        if not settings.DEBUG:
            raise Http404
        file = root.joinpath(*parts)
        if file.resolve(strict=True) != file or not file.is_file():
            raise Http404
        return file.open("rb")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(root, flags | os.O_DIRECTORY)
    try:
        for component in parts[:-1]:
            child = os.open(component, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Http404
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _image_type(filename, head):
    ext = filename.rpartition(".")[2].lower()
    if ext == "png" and head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if ext in ("jpg", "jpeg", "jfif") and head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if ext == "webp" and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if ext == "ico" and head.startswith(b"\x00\x00\x01\x00"):
        return "image/x-icon"
    raise Http404


# Three pre-migration image payloads have misleading extensions. Only accept
# reviewed bytes under the matching folder and extension, after authorization.
_LEGACY_IMAGES = {
    ("products", "png"): (b"\xff\xd8\xff", "image/jpeg", {
        "c597faffa37ad916b85f89ca9cc9a904ce87838c16b39f33c4792f75a5a6e3cc",
        "70112827d1222c002bd0fa3fe72ddb3a8b962b9730d5093fd9e7d1bf68ad8930",
    }),
    ("payment_methods", "ico"): (b"\x89PNG\r\n\x1a\n", "image/png", {
        "adf8a49c3ecad9c95593d0f3a1ce86702dcf82696a2b83f3a19f492049b44d64",
    }),
}


def _image_response(parts, stream):
    head = stream.read(12)
    stream.seek(0)
    try:
        mime = _image_type(parts[-1], head)
    except Http404:
        key = (parts[0], parts[-1].rpartition(".")[2].lower())
        rule = _LEGACY_IMAGES.get(key)
        if not rule or not head.startswith(rule[0]):
            raise
        # Serve precisely the checked bytes. Bound work for unknown uploads.
        with stream:
            payload = stream.read(1048577)
        if len(payload) > 1048576 or hashlib.sha256(payload).hexdigest() not in rule[2]:
            raise
        mime = rule[1]
        stream = BytesIO(payload)
    return FileResponse(stream, filename=parts[-1], content_type=mime)


class ImageNegotiation(DefaultContentNegotiation):
    def select_renderer(self, request, renderers, format_suffix=None):
        # FileResponse streams binary content. JSON is used only for errors/metadata.
        return renderers[0], renderers[0].media_type


class AuthorizedMediaView(APIView):
    authentication_classes = [VersionedJWTAuthentication, SessionAuthentication]
    renderer_classes = [JSONRenderer]
    content_negotiation_class = ImageNegotiation
    http_method_names = ["get", "head", "options"]

    def get_permissions(self):
        folder = self.kwargs.get("media_path", "").partition("/")[0]
        return [AllowAny()] if folder in PUBLIC else [IsAuthenticated()]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        response["Content-Security-Policy"] = "default-src 'none'; sandbox"
        patch_vary_headers(response, ["Authorization", "Cookie"])
        return response

    @extend_schema(operation_id="stark_media_read", description=(
        "Active catalog and advertisement images allow anonymous requests. "
        "Other images require a current user and record-specific permission. "
        "Send credentials only to the trusted origin. Never put tokens in URLs."
    ), responses={
        (200, "image/png"): OpenApiTypes.BINARY,
        (200, "image/jpeg"): OpenApiTypes.BINARY,
        (200, "image/webp"): OpenApiTypes.BINARY,
        (200, "image/x-icon"): OpenApiTypes.BINARY,
        401: OpenApiTypes.OBJECT, 403: OpenApiTypes.OBJECT, 404: OpenApiTypes.OBJECT,
    })
    def get(self, request, media_path):
        parts = media_path.split("/")
        if (len(media_path) > 512 or len(parts) < 2 or any(
                not part or part.startswith(".") or ":" in part or "\\" in part
                or not part.isprintable() for part in parts)):
            raise Http404
        if not _allowed(request.user, media_path):
            raise Http404
        try:
            stream = _open(parts)
        except (OSError, ValueError):
            raise Http404 from None
        try:
            return _image_response(parts, stream)
        except BaseException:
            stream.close()
            raise
