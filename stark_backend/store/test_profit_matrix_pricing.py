"""Integration checks for the approved product profit override contract."""
from decimal import Decimal
from django.test import TestCase
from store.models import Product, ProductCategoryProfit, Section
from store.services.pricing import PricingPolicy
from users.models import CustomerCategory, User


class ProductMatrixPricingTests(TestCase):
    def setUp(self):
        self.category = CustomerCategory.objects.create(
            name="matrix-pricing", display_name="Matrix Pricing",
            profit_percentage=Decimal("2.00"), is_default=True,
        )
        self.user = User.objects.create_user(
            name="matrix-pricing-user", password="TestPassword123!", role="user",
            category=self.category,
        )
        self.product = Product.objects.create(
            section=Section.objects.create(name_en="Matrix", name_ar="Matrix"),
            name_en="Matrix product", name_ar="Matrix product", product_type="amount_based",
            currency="USD", base_price=Decimal("100.00"),
            min_amount=Decimal("1"), max_amount=Decimal("200"),
            product_profit_percentage=Decimal("5.00"), is_active=True,
        )

    def test_blank_cell_inherits_base_product_profit(self):
        self.assertEqual(PricingPolicy.effective_product_profit_percentage(self.product, self.user), Decimal("5.00"))
        ProductCategoryProfit.objects.create(product=self.product, customer_category=self.category, profit_percentage=None)
        self.assertEqual(PricingPolicy.effective_product_profit_percentage(self.product, self.user), Decimal("5.00"))

    def test_override_replaces_base_product_profit_and_adds_category(self):
        ProductCategoryProfit.objects.create(product=self.product, customer_category=self.category, profit_percentage=Decimal("8.00"))
        rate = PricingPolicy.effective_product_profit_percentage(self.product, self.user)
        self.assertEqual(rate, Decimal("8.00"))
        calculation = PricingPolicy.native_final_amount(
            Decimal("100"), self.user, include_agent_adjustment=False,
            product_profit_percentage=rate,
        )
        self.assertEqual(calculation[-1], Decimal("110.000000000000"))

    def test_zero_override_is_not_missing(self):
        ProductCategoryProfit.objects.create(product=self.product, customer_category=self.category, profit_percentage=Decimal("0.00"))
        self.assertEqual(PricingPolicy.effective_product_profit_percentage(self.product, self.user), Decimal("0.00"))

    def test_unassigned_user_uses_default_category(self):
        self.user.category = None
        self.user.save(update_fields=["category"])
        ProductCategoryProfit.objects.create(product=self.product, customer_category=self.category, profit_percentage=Decimal("3.00"))
        self.assertEqual(PricingPolicy.effective_product_profit_percentage(self.product, self.user), Decimal("3.00"))

    def _prefetch_for(self, category, products=None):
        from django.db.models import IntegerField, Prefetch, Value
        queryset = products or Product.objects.filter(pk=self.product.pk)
        rates = ProductCategoryProfit.objects.none() if category is None else ProductCategoryProfit.objects.filter(customer_category_id=category.pk)
        return queryset.prefetch_related(Prefetch(
            "category_profit_rates", queryset=rates, to_attr="_pricing_category_profit_rates",
        )).annotate(_pricing_category_id=Value(getattr(category, "pk", None), output_field=IntegerField()))

    def test_prefetched_empty_and_null_overrides_inherit_base(self):
        product = self._prefetch_for(self.category).get(pk=self.product.pk)
        self.assertEqual(PricingPolicy.effective_product_profit_percentage(product, self.user), Decimal("5.00"))
        ProductCategoryProfit.objects.create(product=self.product, customer_category=self.category, profit_percentage=None)
        product = self._prefetch_for(self.category).get(pk=self.product.pk)
        self.assertEqual(PricingPolicy.effective_product_profit_percentage(product, self.user), Decimal("5.00"))

    def test_prefetched_zero_and_positive_overrides_preserve_decimal(self):
        ProductCategoryProfit.objects.create(product=self.product, customer_category=self.category, profit_percentage=Decimal("0"))
        product = self._prefetch_for(self.category).get(pk=self.product.pk)
        self.assertEqual(PricingPolicy.effective_product_profit_percentage(product, self.user), Decimal("0.00"))
        ProductCategoryProfit.objects.filter(product=self.product).update(profit_percentage=Decimal("8.25"))
        product = self._prefetch_for(self.category).get(pk=self.product.pk)
        rate = PricingPolicy.effective_product_profit_percentage(product, self.user)
        self.assertEqual(rate, Decimal("8.25"))
        self.assertEqual(type(rate), Decimal)
        self.assertEqual(PricingPolicy.native_final_amount(Decimal("100.123456789012"), self.user, include_agent_adjustment=False, product_profit_percentage=rate)[-1], Decimal("110.386111109886"))

    def test_prefetch_does_not_query_per_product_and_guards_category_identity(self):
        from django.test.utils import CaptureQueriesContext
        from django.db import connection
        category_b = CustomerCategory.objects.create(name="matrix-b", display_name="B", profit_percentage=Decimal("9"))
        ProductCategoryProfit.objects.create(product=self.product, customer_category=self.category, profit_percentage=Decimal("7"))
        ProductCategoryProfit.objects.create(product=self.product, customer_category=category_b, profit_percentage=Decimal("11"))
        product = self._prefetch_for(self.category).get(pk=self.product.pk)
        with CaptureQueriesContext(connection) as queries:
            rate_a = PricingPolicy.effective_product_profit_percentage(product, self.user)
        self.assertEqual(len(queries), 0)
        self.assertEqual(rate_a, Decimal("7"))
        user_b = User.objects.create_user(name="matrix-b-user", password="TestPassword123!", role="user", category=category_b)
        # A category mismatch falls back to the standalone lookup, never the prefetched A value.
        self.assertEqual(PricingPolicy.effective_product_profit_percentage(product, user_b), Decimal("11"))

    def test_inactive_category_uses_active_default(self):
        default = CustomerCategory.objects.create(name="matrix-default", display_name="Default", profit_percentage=Decimal("4"), is_default=True)
        inactive = CustomerCategory.objects.create(name="matrix-inactive", display_name="Inactive", is_active=False, profit_percentage=Decimal("90"))
        user = User.objects.create_user(name="matrix-inactive-user", password="TestPassword123!", role="user", category=inactive)
        ProductCategoryProfit.objects.create(product=self.product, customer_category=default, profit_percentage=Decimal("6"))
        self.assertEqual(PricingPolicy.effective_product_profit_percentage(self.product, user), Decimal("6"))

    def test_admin_standalone_pricing_and_user_without_category(self):
        admin = User.objects.create_superuser(name="matrix-admin", password="TestPassword123!", email="matrix-admin@example.test")
        ProductCategoryProfit.objects.create(product=self.product, customer_category=self.category, profit_percentage=Decimal("8"))
        self.assertEqual(PricingPolicy.effective_product_profit_percentage(self.product, admin), Decimal("5.00"))
        self.user.category = None
        self.user.save(update_fields=["category"])
        self.assertEqual(PricingPolicy.effective_product_profit_percentage(self.product, self.user), Decimal("8"))
