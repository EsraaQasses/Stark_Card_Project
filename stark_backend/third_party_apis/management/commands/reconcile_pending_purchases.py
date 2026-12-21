from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from third_party_apis.tasks import _poll_pending_purchases_once


# Stable lock namespace for the one-shot reconciliation process. The pair is
# kept separate from application locks by using ASCII-like integer constants.
LOCK_NAMESPACE = 0x53544152
LOCK_KEY = 0x4B505552


class Command(BaseCommand):
    help = "Reconcile pending provider purchases once, if no other run is active."

    def handle(self, *args, **options):
        if connection.vendor != "postgresql":
            raise CommandError("Pending purchase reconciliation requires PostgreSQL advisory locks.")

        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", (LOCK_NAMESPACE, LOCK_KEY))
            acquired = cursor.fetchone()[0]
            if not acquired:
                self.stdout.write("Pending purchase reconciliation already running; skipped.")
                return

            try:
                result = _poll_pending_purchases_once()
                if isinstance(result, dict) and (result.get("failed", 0) or result.get("unknown", 0)):
                    raise CommandError(
                        "Pending purchase reconciliation completed with "
                        f"{result.get('failed', 0)} provider or data errors and "
                        f"{result.get('unknown', 0)} unresolved provider statuses."
                    )
                self.stdout.write("Pending purchase reconciliation completed.")
            finally:
                cursor.execute("SELECT pg_advisory_unlock(%s, %s)", (LOCK_NAMESPACE, LOCK_KEY))
