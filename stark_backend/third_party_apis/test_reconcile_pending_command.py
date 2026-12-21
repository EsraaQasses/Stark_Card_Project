from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.test import TransactionTestCase

from third_party_apis.management.commands.reconcile_pending_purchases import LOCK_KEY, LOCK_NAMESPACE


class PendingPurchaseReconciliationCommandTests(TransactionTestCase):
    def test_runs_one_reconciliation_under_advisory_lock(self):
        output = StringIO()
        with patch(
            "third_party_apis.management.commands.reconcile_pending_purchases._poll_pending_purchases_once"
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
