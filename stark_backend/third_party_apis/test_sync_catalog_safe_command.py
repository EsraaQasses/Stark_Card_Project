from io import StringIO
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import call, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from store.models import ExternalProduct, Product, Section, StoreProduct
from third_party_apis.models import ThirdPartyAPI


class SyncCatalogSafeCommandTests(TestCase):
    def setUp(self):
        self.api = ThirdPartyAPI.objects.create(
            id=2, name="Synthetic Alaeddin", provider="alaaeddin",
            base_url="https://provider.invalid", is_active=True,
        )
        self.stark_api = ThirdPartyAPI.objects.create(
            id=3, name="Synthetic Stark Card", provider="stark-card",
            base_url="https://stark.invalid", is_active=True,
        )
        self.section_parent = Section.objects.create(name_en="Telecom", name_ar="اتصالات")
        self.section = Section.objects.create(
            name_en="Syriatel", name_ar="سيريتل", father_section=self.section_parent,
        )
        self.ext = ExternalProduct.objects.create(
            api_config=self.api, external_id="synthetic-1", name="Syriatel Units",
            base_price="2", category="General", is_active=True,
            provider_status="active", external_data={"allowed_wallet": "USD"},
        )

    def run_command(self, *args, **kwargs):
        output = StringIO()
        call_command("sync_catalog_safe", *args, stdout=output, **kwargs)
        return output.getvalue()

    @patch("third_party_apis.services.product_sync_service.ConnectorFactory.get_connector")
    def test_default_reads_cache_without_provider_contact_or_staging(self, connector):
        result = self.run_command()
        connector.assert_not_called()
        self.assertIn("READY_TO_STAGE: 1", result)
        self.assertEqual(Product.objects.count(), 0)
        self.assertEqual(StoreProduct.objects.count(), 0)

    @patch("third_party_apis.management.commands.sync_catalog_safe.ProductSynchronizationService.synchronize")
    def test_sync_existing_uses_service_and_zero_lines_keeps_summary(self, sync):
        sync.return_value = {"success": True}
        result = self.run_command("--sync-existing", "--max-lines", "0")
        self.assertEqual(sync.call_args_list, [call(self.api.id), call(self.stark_api.id)])
        self.assertIn("=== CATALOG SUMMARY ===", result)
        self.assertIn("READY_TO_STAGE: 1", result)
        self.assertNotIn("EXT=synthetic-1", result)
        self.assertEqual(Product.objects.count(), 0)

    def test_stage_new_creates_disabled_review_draft(self):
        self.run_command("--stage-new", "--provider", "2")
        product = Product.objects.get(external_product=self.ext)
        store = StoreProduct.objects.get(external_product=self.ext)
        self.assertFalse(product.is_active)
        self.assertTrue(product.administrator_disabled)
        self.assertFalse(store.is_active)
        self.assertTrue(store.administrator_disabled)

    def test_provider_filter_limits_rows_but_report_has_selected_provider(self):
        excluded = ThirdPartyAPI.objects.create(
            id=4, name="Synthetic second Alaeddin", provider="alaaeddin",
            base_url="https://excluded.invalid", is_active=True,
        )
        ExternalProduct.objects.create(api_config=excluded, external_id="excluded-1", name="Excluded", base_price="1")
        result = self.run_command("--provider", "2")
        self.assertIn("READY_TO_STAGE: 1", result)
        self.assertNotIn("Other", result)

    @patch("third_party_apis.management.commands.sync_catalog_safe.ProductSynchronizationService.synchronize", side_effect=RuntimeError("synthetic failure"))
    def test_provider_error_propagates_without_mutating_catalog(self, sync):
        with self.assertRaises(RuntimeError):
            self.run_command("--sync-existing")
        self.assertEqual(Product.objects.count(), 0)

    @patch("third_party_apis.management.commands.sync_catalog_safe.ProductSynchronizationService.synchronize")
    def test_sync_rejects_missing_provider_before_contact_or_catalog_writes(self, sync):
        self.stark_api.delete()
        with self.assertRaisesMessage(CommandError, "configured ID 3"):
            self.run_command("--sync-existing")
        sync.assert_not_called()
        self.assertEqual(Product.objects.count(), 0)
        self.assertEqual(StoreProduct.objects.count(), 0)

    @patch("third_party_apis.management.commands.sync_catalog_safe.ProductSynchronizationService.synchronize")
    def test_sync_rejects_mismatched_provider_before_contact_or_catalog_writes(self, sync):
        ThirdPartyAPI.objects.filter(pk=3).update(provider="alaaeddin")
        with self.assertRaisesMessage(CommandError, "configured ID 3"):
            self.run_command("--sync-existing")
        sync.assert_not_called()
        self.assertEqual(Product.objects.count(), 0)
        self.assertEqual(StoreProduct.objects.count(), 0)

    def test_report_and_repeated_dry_runs_are_stable(self):
        with TemporaryDirectory() as tmp:
            report = Path(tmp) / "catalog.csv"
            self.run_command("--report", str(report))
            self.assertIn("synthetic-1", report.read_text(encoding="utf-8-sig"))
        self.run_command()
        self.run_command()
        self.assertEqual(Product.objects.count(), 0)
        self.assertEqual(StoreProduct.objects.count(), 0)

