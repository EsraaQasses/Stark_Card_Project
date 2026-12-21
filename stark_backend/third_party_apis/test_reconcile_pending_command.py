from io import StringIO
import logging
import os
import select
import subprocess
import sys
import tempfile
from decimal import Decimal
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TransactionTestCase, override_settings

from finance.services import FinanceService
from users.models import User
from wallets.models import Wallet
from third_party_apis.models import APITransaction, ThirdPartyAPI
from third_party_apis.management.commands.reconcile_pending_purchases import LOCK_KEY, LOCK_NAMESPACE
from third_party_apis.tasks import _poll_pending_purchases_once
from transactions.models import Transaction


class PendingPurchaseReconciliationCommandTests(TransactionTestCase):
    def test_empty_reconciliation_initializes_audit_log_and_completes(self):
        audit_logger = logging.getLogger("pending_purchases_audit")
        old_handlers = list(audit_logger.handlers)
        for handler in old_handlers:
            audit_logger.removeHandler(handler)
            handler.close()

        with tempfile.TemporaryDirectory() as temp_dir:
            log_path = os.path.join(temp_dir, "logs", "pending_purchases.log")
            try:
                with override_settings(PENDING_PURCHASE_LOG_FILE=log_path):
                    with patch("third_party_apis.services.api_service.APIService.update_order_status") as update:
                        output = StringIO()
                        call_command("reconcile_pending_purchases", stdout=output)
                    update.assert_not_called()
                    self.assertTrue(os.path.isfile(log_path))
                    self.assertIn("completed", output.getvalue())
            finally:
                for handler in list(audit_logger.handlers):
                    audit_logger.removeHandler(handler)
                    handler.close()
                for handler in old_handlers:
                    audit_logger.addHandler(handler)

    def test_runs_one_reconciliation_under_advisory_lock(self):
        output = StringIO()
        with patch(
            "third_party_apis.management.commands.reconcile_pending_purchases._poll_pending_purchases_once"
        ) as poll:
            call_command("reconcile_pending_purchases", stdout=output)
        poll.assert_called_once_with()
        self.assertIn("completed", output.getvalue())

    def test_provider_errors_return_failure_and_release_the_lock(self):
        with patch(
            "third_party_apis.management.commands.reconcile_pending_purchases._poll_pending_purchases_once",
            return_value={"checked": 1, "updated": 0, "pending": 0, "failed": 1, "unknown": 0},
        ):
            with self.assertRaises(CommandError):
                call_command("reconcile_pending_purchases", stdout=StringIO())

        with patch(
            "third_party_apis.management.commands.reconcile_pending_purchases._poll_pending_purchases_once",
            return_value={"checked": 0, "updated": 0, "failed": 0, "unknown": 0},
        ):
            output = StringIO()
            call_command("reconcile_pending_purchases", stdout=output)
        self.assertIn("completed", output.getvalue())

    def test_unknown_status_is_reported_as_unresolved_and_command_fails(self):
        with patch(
            "third_party_apis.management.commands.reconcile_pending_purchases._poll_pending_purchases_once",
            return_value={"checked": 1, "updated": 0, "pending": 0, "failed": 0, "unknown": 1},
        ):
            with self.assertRaisesRegex(CommandError, "1 unresolved provider statuses"):
                call_command("reconcile_pending_purchases", stdout=StringIO())

    def test_poll_classifies_unknown_timeout_and_missing_ids_and_ignores_completed(self):
        user = User.objects.create_user(name="reconcile-test-user")
        wallet = Wallet.objects.get(user=user, currency="USD")
        wallet.available_balance = "100.00"
        wallet.save(update_fields=["available_balance"])
        provider = ThirdPartyAPI.objects.create(
            name="Synthetic reconciliation provider",
            provider="stark-card",
            base_url="https://provider.invalid",
        )

        def purchase(key):
            return FinanceService.withdraw(
                wallet_id=wallet.pk, amount="1.00", idempotency_key=key
            )

        unknown = purchase("reconcile-unknown")
        timed_out = purchase("reconcile-timeout")
        still_pending = purchase("reconcile-pending")
        missing_id = purchase("reconcile-missing-id")
        completed = purchase("reconcile-completed")
        FinanceService.approve(completed.pk)

        for transaction, external_id in (
            (unknown, "order-unknown"),
            (timed_out, "order-timeout"),
            (still_pending, "order-pending"),
            (missing_id, ""),
            (completed, "order-completed"),
        ):
            APITransaction.objects.create(
                api_config=provider,
                internal_transaction=transaction,
                endpoint_used="/api/purchase",
                external_transaction_id=external_id,
                response_payload={},
            )

        def fake_status(_api_id, external_id):
            if external_id == "order-timeout":
                raise TimeoutError("synthetic provider timeout")
            if external_id == "order-pending":
                return {"success": True, "status": "pending", "raw_status": "processing"}
            return {"success": True, "status": "unknown", "raw_status": "unrecognized"}

        with patch("third_party_apis.tasks._get_audit_logger"):
            with patch(
                "third_party_apis.services.api_service.APIService.update_order_status",
                side_effect=fake_status,
            ) as update:
                result = _poll_pending_purchases_once()

        self.assertEqual(result, {
            "checked": 4, "updated": 0, "pending": 1, "failed": 2, "unknown": 1,
        })
        self.assertCountEqual(
            [call.args[1] for call in update.call_args_list],
            ["order-unknown", "order-timeout", "order-pending"],
        )

    def test_already_refunded_purchase_is_not_polled_or_refunded_again(self):
        user = User.objects.create_user(name="reconcile-refunded-user")
        wallet = Wallet.objects.get(user=user, currency="USD")
        wallet.available_balance = "100.00"
        wallet.save(update_fields=["available_balance"])
        provider = ThirdPartyAPI.objects.create(
            name="Synthetic reconciliation provider",
            provider="stark-card",
            base_url="https://provider.invalid",
        )
        original = FinanceService.withdraw(
            wallet_id=wallet.pk,
            amount="10.00",
            transaction_type="purchase",
            idempotency_key="reconcile-already-refunded",
        )
        FinanceService.approve(original.pk)
        FinanceService.cancel(original.pk, reason="synthetic provider rejection")
        APITransaction.objects.create(
            api_config=provider,
            internal_transaction=original,
            endpoint_used="/api/purchase",
            external_transaction_id="order-already-refunded",
            response_payload={},
        )

        with patch("third_party_apis.tasks._get_audit_logger"):
            with patch("third_party_apis.services.api_service.APIService.update_order_status") as update:
                first = _poll_pending_purchases_once()
                second = _poll_pending_purchases_once()

        update.assert_not_called()
        original.refresh_from_db()
        wallet.refresh_from_db()
        self.assertEqual(original.status, "cancelled")
        self.assertEqual(wallet.available_balance, Decimal("100.00000000"))
        self.assertEqual(wallet.pending_balance, Decimal("0E-8"))
        self.assertEqual(
            Transaction.objects.filter(
                related_transaction=original,
                transaction_type="refund",
                status="approved",
            ).count(),
            1,
        )
        self.assertEqual(first["checked"], 0)
        self.assertEqual(second["checked"], 0)

    def test_duplicate_rejection_results_use_api_service_and_refund_once(self):
        from third_party_apis.services.api_service import APIService

        user = User.objects.create_user(name="reconcile-duplicate-result-user")
        wallet = Wallet.objects.get(user=user, currency="USD")
        wallet.available_balance = "100.00"
        wallet.save(update_fields=["available_balance"])
        provider = ThirdPartyAPI.objects.create(
            name="Synthetic reconciliation provider",
            provider="stark-card",
            base_url="https://provider.invalid",
        )
        original = FinanceService.withdraw(
            wallet_id=wallet.pk,
            amount="10.00",
            transaction_type="purchase",
            idempotency_key="reconcile-duplicate-provider-result",
        )
        FinanceService.approve(original.pk)
        APITransaction.objects.create(
            api_config=provider,
            internal_transaction=original,
            endpoint_used="/api/purchase",
            external_transaction_id="order-duplicate-result",
            response_payload={},
        )

        connector = Mock()
        connector.check_order_status.return_value = {
            "success": True,
            "data": {"data": [{"status": "rejected"}]},
        }
        with patch(
            "third_party_apis.services.api_service.ConnectorFactory.get_connector",
            return_value=connector,
        ) as get_connector:
            first = APIService.update_order_status(provider.pk, "order-duplicate-result")
            second = APIService.update_order_status(provider.pk, "order-duplicate-result")

        self.assertEqual(first["status"], "rejected")
        self.assertEqual(second["status"], "rejected")
        self.assertEqual(get_connector.call_count, 2)
        self.assertEqual(connector.check_order_status.call_count, 2)
        connector.check_order_status.assert_called_with("order-duplicate-result")
        # The connector boundary is mocked; APIService's real locking, status
        # transition, cancellation and refund path executes for both results.
        original.refresh_from_db()
        wallet.refresh_from_db()
        self.assertEqual(original.status, "cancelled")
        self.assertEqual(wallet.available_balance, Decimal("100.00000000"))
        self.assertEqual(wallet.pending_balance, Decimal("0E-8"))
        self.assertEqual(
            Transaction.objects.filter(
                related_transaction=original,
                transaction_type="refund",
                status="approved",
            ).count(),
            1,
        )

    def test_disposable_worker_interruption_releases_lock_for_recovery(self):
        db_settings = connection.settings_dict
        child_env = os.environ.copy()
        child_env.update({
            "DJANGO_ENV": "test",
            "DB_NAME": str(db_settings["NAME"]),
            "DB_USER": str(db_settings["USER"]),
            "DB_PASSWORD": str(db_settings["PASSWORD"]),
            "DB_HOST": str(db_settings["HOST"]),
            "DB_PORT": str(db_settings["PORT"]),
            "USE_SQLITE": "0",
        })
        child_code = (
            "import os,time,django; "
            "os.environ.setdefault('DJANGO_SETTINGS_MODULE','stark_backend.settings'); "
            "django.setup(); "
            "from django.db import connection; "
            f"from third_party_apis.management.commands.reconcile_pending_purchases import LOCK_NAMESPACE,LOCK_KEY; "
            "cursor=connection.cursor(); "
            "cursor.execute('SELECT pg_advisory_lock(%s,%s)',(LOCK_NAMESPACE,LOCK_KEY)); "
            "print('LOCK_ACQUIRED',flush=True); time.sleep(120)"
        )
        worker = subprocess.Popen(
            [sys.executable, "-c", child_code],
            cwd=os.path.dirname(os.path.dirname(__file__)),
            env=child_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready, _, _ = select.select([worker.stdout], [], [], 20)
            self.assertTrue(ready, "disposable worker did not acquire its PostgreSQL lock")
            self.assertEqual(worker.stdout.readline().strip(), "LOCK_ACQUIRED")
        finally:
            worker.terminate()
            try:
                worker.wait(timeout=10)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait(timeout=10)

        output = StringIO()
        with patch(
            "third_party_apis.management.commands.reconcile_pending_purchases._poll_pending_purchases_once",
            return_value={"checked": 0, "updated": 0, "pending": 0, "failed": 0, "unknown": 0},
        ) as poll:
            call_command("reconcile_pending_purchases", stdout=output)
        poll.assert_called_once_with()
        self.assertIn("completed", output.getvalue())

    def test_overlapping_run_skips_without_polling(self):
        lock_connection = connection.copy(alias="pending_purchase_lock_test")
        try:
            with lock_connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_lock(%s, %s)", (LOCK_NAMESPACE, LOCK_KEY))
            output = StringIO()
            with patch(
                "third_party_apis.management.commands.reconcile_pending_purchases._poll_pending_purchases_once"
            ) as poll:
                call_command("reconcile_pending_purchases", stdout=output)
            poll.assert_not_called()
            self.assertIn("already running", output.getvalue())
        finally:
            try:
                with lock_connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_unlock(%s, %s)", (LOCK_NAMESPACE, LOCK_KEY))
            finally:
                lock_connection.close()
