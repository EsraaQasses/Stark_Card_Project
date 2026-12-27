from decimal import Decimal
import statistics
import time

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from store.models import Product, ProductRequirement, Section
from users.models import CustomerCategory, User


class ProductReadQueryOptimizationTests(TestCase):
    """PostgreSQL regression coverage for bounded catalogue reads."""

    def setUp(self):
        self.client = APIClient()
        category = CustomerCategory.objects.create(
            name="query-category", display_name="Query category", profit_percentage=Decimal("10.00")
        )
        self.user = User.objects.create_user(
            name="query-user", password="Password-9!", role="user", category=category
        )
        self.section = Section.objects.create(name_en="Query products", name_ar="استعلام")
        self.client.force_authenticate(self.user)

    def _create_products(self, count):
        for index in range(count):
            product = Product.objects.create(
                section=self.section,
                name_en=f"Product {index}",
                name_ar=f"منتج {index}",
                product_type="amount_based",
                currency="USD",
                min_amount=Decimal("1"),
                max_amount=Decimal("10"),
                base_price=Decimal("2.00"),
                is_active=True,
            )
            ProductRequirement.objects.create(
                product=product,
                field_name="account",
                field_type="text",
                is_required=True,
                order=0,
            )

    def _query_count(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/api/store/user/products/", {"page_size": 100})
        self.assertEqual(response.status_code, 200)
        return len(queries), response

    def test_product_list_queries_do_not_grow_with_serialized_rows(self):
        self._create_products(1)
        one_count, one_response = self._query_count()

        self._create_products(7)
        many_count, many_response = self._query_count()

        self.assertEqual(one_response.data['count'], 1)
        self.assertEqual(many_response.data['count'], 8)
        self.assertEqual(len(one_response.data['results']), 1)
        self.assertEqual(len(many_response.data['results']), 8)
        # Fixed setup, pagination, quote, requirements, and favorite queries are
        # allowed; adding seven products must not add per-row database queries.
        self.assertLessEqual(many_count, one_count + 1)

    def test_product_list_preserves_response_fields_and_pagination(self):
        self._create_products(3)
        response = self.client.get("/api/store/user/products/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 3)
        self.assertIn("price_info", response.data[0])
        self.assertIn("requirements", response.data[0])

    def test_product_list_query_benchmark_sizes(self):
        fixtures = 0
        for target in (1, 8, 50, 100):
            self._create_products(target - fixtures)
            fixtures = target
            paged_runs, unpaged_runs = [], []
            for _ in range(5):
                pages, ids = [], []
                for page in (1, 2) if target == 100 else (1,):
                    params = {"page_size": 50, "page": page} if target > 1 else {"page_size": 50}
                    started = time.perf_counter()
                    with CaptureQueriesContext(connection) as queries:
                        response = self.client.get("/api/store/user/products/", params)
                    elapsed = time.perf_counter() - started
                    self.assertEqual(response.status_code, 200)
                    rows = response.data["results"]
                    ids.extend(item["id"] for item in rows)
                    pages.append((len(rows), len(queries), elapsed))
                    self.assertTrue(all(Decimal(str(item["price_info"]["user_final_prices"]["USD"])) == Decimal("2.2") for item in rows))
                self.assertEqual(len(ids), target)
                self.assertEqual(len(set(ids)), target)
                paged_runs.append(pages)
                started = time.perf_counter()
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get("/api/store/user/products/")
                unpaged_runs.append((len(response.data), len(queries), time.perf_counter() - started))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(response.data), target)
                self.assertTrue(all(Decimal(str(item["price_info"]["user_final_prices"]["USD"])) == Decimal("2.2") for item in response.data))
            paged = [(sum(page[i] for page in run), sum(page[1] for page in run)) for run in paged_runs for i in (0,)]
            print("PAGED_PRODUCT_BENCHMARK", target, paged[-1][1], statistics.median(run[0][2] for run in paged_runs), flush=True)
            print("UNPAGED_PRODUCT_BENCHMARK", target, unpaged_runs[-1][0], statistics.median(run[1] for run in unpaged_runs), statistics.median(run[2] for run in unpaged_runs), flush=True)

