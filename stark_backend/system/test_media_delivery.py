import os
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image
from rest_framework.test import APIClient

from all_requests.models import Request
from payment_methods.models import PaymentMethod, PaymentMethodImage
from qr_code.models import UserQRCode
from shipping.models import AgentShippingRequest, StandardShippingRequest
from store.models import Product, Section
from system.models import Ad
from users.authentication import issue_tokens


@override_settings(DEBUG=False, SECURE_SSL_REDIRECT=False, MEDIA_URL="/media/")
class MediaDeliveryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        # Avoid creating wallets or dispatching financial signals for these fixtures.
        User.objects.bulk_create([
            User(name="media-customer"), User(name="media-stranger"),
            User(name="media-agent", role="agent"),
            User(name="media-admin", role="admin"),
            User(name="media-staff", is_staff=True),
            User(name="media-second-agent", role="agent"),
        ])
        cls.owner, cls.other, cls.agent, cls.admin, cls.staff, cls.second = [
            User.objects.get(name="media-" + suffix)
            for suffix in ("customer", "stranger", "agent", "admin", "staff", "second-agent")
        ]
        User.objects.filter(pk=cls.owner.pk).update(agent=cls.agent)
        Request.objects.bulk_create([Request(
            user=cls.owner, title="Synthetic", description="Test", amount=1,
            currency="USD", receipt_image="receipts/one.png",
        )])
        StandardShippingRequest.objects.bulk_create([StandardShippingRequest(
            user=cls.owner, amount=1, receipt_image="receipts/two.png",
        )])
        cls.method = PaymentMethod.objects.create(
            name="test-media", title="test", icon_url="payment_methods/icon.png",
            qr_image="payment_methods/qr/code.png",
            instruction_image="payment_methods/instructions/info.png",
            account_details="test", instructions="test")
        PaymentMethodImage.objects.create(payment_method=cls.method, image="payment_methods/gallery/add.png")

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        config = override_settings(MEDIA_ROOT=tmp.name)
        config.enable()
        self.addCleanup(config.disable)
        self.api = APIClient()
        self.write("receipts/one.png")
        self.write("receipts/two.png")

    def write(self, name, fmt="PNG"):
        dest = self.root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = BytesIO()
        Image.new("RGB", (32, 32), "orange").save(data, format=fmt)
        dest.write_bytes(data.getvalue())
        return dest

    def request_file(self, name, user, expected, method="get"):
        self.api.force_authenticate(user=user)
        response = getattr(self.api, method)("/media/" + quote(name), secure=True, HTTP_ACCEPT="image/*")
        self.assertEqual(response.status_code, expected, name)
        self.assertIn("no-store", response["Cache-Control"])
        if expected == 200 and method == "get":
            self.assertEqual(response["X-Content-Type-Options"], "nosniff")
            self.assertTrue(response["Content-Type"].startswith("image/"))
            self.assertEqual(b"".join(response.streaming_content), (self.root / name).read_bytes())
        if response.streaming and not response.closed:
            b"".join(response.streaming_content)

    def test_registered_route(self):
        self.assertEqual(reverse("stark-media", kwargs={"media_path": "receipts/one.png"}),
                         "/media/receipts/one.png")

    def test_receipt_scope_both_models(self):
        for name in ("receipts/one.png", "receipts/two.png"):
            for user in (self.owner, self.agent, self.admin):
                self.request_file(name, user, 200)
            for user in (self.other, self.second, self.staff):
                self.request_file(name, user, 404)
            self.request_file(name, None, 401)

    def test_unrelated_agent_shipment_does_not_authorize_receipts(self):
        get_user_model().objects.filter(pk=self.other.pk).update(agent=self.second)
        AgentShippingRequest.objects.bulk_create([AgentShippingRequest(
            user=self.other, agent=self.second, amount=1)])
        for name in ("receipts/one.png", "receipts/two.png"):
            self.request_file(name, self.second, 404)

    def test_agent_reassignment(self):
        get_user_model().objects.filter(pk=self.owner.pk).update(agent=self.second)
        self.request_file("receipts/one.png", self.agent, 404)
        self.request_file("receipts/one.png", self.second, 200)

    def test_no_orphans_even_for_admin(self):
        self.write("receipts/orphan.png")
        self.request_file("receipts/orphan.png", self.admin, 404)
        (self.root / "receipts/one.png").unlink()
        self.request_file("receipts/one.png", self.owner, 404)

    def test_personal_media(self):
        avatar = "avatars/2026/01/01/صورة.png"
        qr = "qr_codes/personal.png"
        get_user_model().objects.filter(pk=self.owner.pk).update(avatar=avatar)
        UserQRCode.objects.create(user=self.owner, qr_code=qr)
        for name in (avatar, qr):
            self.write(name)
            for user in (self.owner, self.admin):
                self.request_file(name, user, 200)
            for user in (self.agent, self.other, self.staff):
                self.request_file(name, user, 404)
            self.request_file(name, None, 401)

    def test_payment_methods(self):
        for active in (True, False):
            PaymentMethod.objects.filter(pk=self.method.pk).update(is_active=active)
            for file in ("icon.png", "qr/code.png", "instructions/info.png", "gallery/add.png"):
                name = "payment_methods/" + file
                self.write(name)
                self.request_file(name, None, 401)
                self.request_file(name, self.other, 200 if active else 404)
                self.request_file(name, self.admin, 200)

    def test_public_and_inactive_records(self):
        section = Section.objects.create(name_en="test", name_ar="اختبار", image="sections/s.png")
        Product.objects.bulk_create([Product(section=section, base_price=1, name_en="test",
                                             name_ar="اختبار", image="products/p.png")])
        Ad.objects.create(title="test", text="test", image="ads_images/a.png")
        for name in ("products/p.png", "sections/s.png", "ads_images/a.png"):
            self.write(name)
            self.request_file(name, None, 200)
        Section.objects.filter(pk=section.pk).update(is_active=False)
        Ad.objects.update(is_active=False)
        for name in ("products/p.png", "sections/s.png", "ads_images/a.png"):
            self.request_file(name, None, 404)
            self.request_file(name, self.admin, 200)

    def test_current_file_types(self):
        for ext, fmt in (("jpg","JPEG"), ("jpeg","JPEG"), ("jfif","JPEG"),
                         ("png","PNG"), ("webp","WEBP"), ("ico","ICO")):
            name = "ads_images/example." + ext
            self.write(name, fmt)
            Ad.objects.create(title="test", text="test", image=name)
            self.request_file(name, None, 200)

    def test_invalid_images(self):
        (self.root / "receipts/one.png").write_bytes(b"<html>not an image</html>")
        self.request_file("receipts/one.png", self.owner, 404)
        self.write("ads_images/example.svg")
        Ad.objects.create(title="test", text="test", image="ads_images/example.svg")
        self.request_file("ads_images/example.svg", None, 404)

    def test_noncanonical_names(self):
        for name in ("receipts/../one.png", "receipts/.hidden.png", "receipts//one.png",
                     "receipts/one\\two.png", "other/one.png"):
            self.request_file(name, self.admin, 404)

    @skipUnless(os.name == "posix", "Linux filesystem")
    def test_symlinks_and_hardlinks(self):
        original = self.root / "receipts/one.png"
        original.unlink()
        original.symlink_to("two.png")
        self.request_file("receipts/one.png", self.owner, 404)
        original.unlink()
        os.link(self.root / "receipts/two.png", original)
        self.request_file("receipts/one.png", self.owner, 404)
        original.unlink()
        (self.root / "receipts").rename(self.root / "elsewhere")
        (self.root / "receipts").symlink_to("elsewhere", target_is_directory=True)
        self.request_file("receipts/two.png", self.owner, 404)

    def test_inactive_and_banned(self):
        self.owner.is_banned = True
        self.request_file("receipts/one.png", self.owner, 404)
        self.owner.is_banned = False
        self.owner.is_active = False
        self.request_file("receipts/one.png", self.owner, 404)

    def test_head_and_post(self):
        self.request_file("receipts/one.png", self.owner, 200, "head")
        self.request_file("receipts/one.png", self.other, 404, "head")
        self.request_file("receipts/one.png", self.owner, 405, "post")

    def test_real_jwt_and_revocation(self):
        _, access = issue_tokens(self.owner)
        self.api.credentials(HTTP_AUTHORIZATION="Bearer " + str(access))
        url = "/media/receipts/one.png"
        response = self.api.get(url, secure=True)
        self.assertEqual(response.status_code, 200)
        if response.streaming and not response.closed:
            b"".join(response.streaming_content)
        get_user_model().objects.filter(pk=self.owner.pk).update(auth_version=self.owner.auth_version + 1)
        self.assertEqual(self.api.get(url, secure=True).status_code, 401)

    def test_expired_jwt(self):
        from datetime import timedelta
        _, access = issue_tokens(self.owner)
        access.set_exp(lifetime=timedelta(days=-1))
        self.api.credentials(HTTP_AUTHORIZATION="Bearer " + str(access))
        self.assertEqual(self.api.get("/media/receipts/one.png", secure=True).status_code, 401)

    def test_session_logout(self):
        self.api.force_login(self.owner, backend="django.contrib.auth.backends.ModelBackend")
        url = "/media/receipts/one.png"
        response = self.api.get(url, secure=True)
        self.assertEqual(response.status_code, 200)
        b"".join(response.streaming_content)
        self.api.logout()
        self.assertEqual(self.api.get(url, secure=True).status_code, 401)

    def test_unreferenced_public_upload(self):
        self.write("products/unpublished.png")
        self.request_file("products/unpublished.png", None, 404)

    def test_pinned_legacy_product_and_changed_content(self):
        import hashlib
        from unittest.mock import patch
        from system.media_views import _LEGACY_IMAGES

        name = "products/legacy.png"
        section = Section.objects.create(name_en="legacy", name_ar="اختبار")
        Product.objects.bulk_create([Product(section=section, base_price=1, name_en="legacy",
                                             name_ar="اختبار", image=name)])
        file = self.write(name, "JPEG")
        data = file.read_bytes()
        self.request_file(name, None, 404)
        key = ("products", "png")
        with patch.dict(_LEGACY_IMAGES, {key: (*_LEGACY_IMAGES[key][:2], {hashlib.sha256(data).hexdigest()})}):
            response = self.api.get("/media/" + name, secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "image/jpeg")
            self.assertEqual(b"".join(response.streaming_content), data)
            (self.root / "receipts/one.png").write_bytes(data)
            self.request_file("receipts/one.png", self.owner, 404)
            file.write_bytes(data + b"changed")
            self.request_file(name, None, 404)

    def test_pinned_legacy_payment_still_requires_authorization(self):
        import hashlib
        from unittest.mock import patch
        from system.media_views import _LEGACY_IMAGES

        name = "payment_methods/legacy.ico"
        PaymentMethod.objects.filter(pk=self.method.pk).update(icon_url=name)
        data = self.write(name, "PNG").read_bytes()
        self.request_file(name, self.owner, 404)
        key = ("payment_methods", "ico")
        with patch.dict(_LEGACY_IMAGES, {key: (*_LEGACY_IMAGES[key][:2], {hashlib.sha256(data).hexdigest()})}):
            self.request_file(name, None, 401)
            self.api.force_authenticate(user=self.owner)
            response = self.api.get("/media/" + name, secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "image/png")
            self.assertIn("no-store", response["Cache-Control"])
            self.assertEqual(b"".join(response.streaming_content), data)
            PaymentMethod.objects.filter(pk=self.method.pk).update(is_active=False)
            self.request_file(name, self.owner, 404)
