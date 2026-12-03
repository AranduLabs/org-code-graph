"""Create a small demo "organization" of local git repos + an org-code-graph.yaml.

    python scripts/make_demo.py demo/        # then: org-code-graph sync -c demo/org-code-graph.yaml
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.fixtures.gitrepo import TempRepo  # noqa: E402

PAYMENTS_MAIN = {
    "payments/gateway.py": '''
class StripeGateway:
    """Thin client around the Stripe charges API."""

    def charge(self, customer_id: str, amount_cents: int, currency: str = "usd") -> dict:
        """Charge a customer's default payment method."""
        ...

    def refund(self, charge_id: str, amount_cents: int | None = None) -> dict:
        """Refund a charge fully or partially."""
        ...
''',
    "payments/invoices.py": '''
def compute_invoice_total(items: list[dict], tax_rate: float) -> float:
    """Sum line items and apply the tax rate."""
    return round(sum(i["price"] * i["qty"] for i in items) * (1 + tax_rate), 2)


def render_invoice_pdf(invoice_id: str) -> bytes:
    """Render an invoice as a PDF document."""
    ...
''',
    "payments/money.py": '''
def format_amount(cents: int, currency: str = "USD") -> str:
    """Format an amount in cents as a human readable currency string."""
    return f"{cents / 100:,.2f} {currency}"
''',
    "pyproject.toml": "[project]\nname = 'payments'\n",
    "Dockerfile": "FROM python:3.11-slim\n",
}

PAYMENTS_FEATURE = {
    "payments/retry.py": '''
import time


def retry_failed_charge(charge_id: str, max_attempts: int = 5, base_delay: float = 1.0) -> bool:
    """Retry a failed card charge with exponential backoff and jitter."""
    for attempt in range(max_attempts):
        time.sleep(base_delay * 2 ** attempt)
    return False
''',
}

WEB_MAIN = {
    "src/auth/session.ts": '''
/** Create a signed session cookie for a logged-in user. */
export function createSession(userId: string, ttlSeconds: number): string {
  return sign({ userId, exp: Date.now() / 1000 + ttlSeconds });
}

/** Validate a session cookie and return the user id. */
export function readSession(cookie: string): string | null {
  return verify(cookie)?.userId ?? null;
}
''',
    "src/utils/format.ts": '''
/** Format an amount of cents as a localized currency string. */
export const formatMoney = (cents: number, currency: string) =>
  new Intl.NumberFormat("en-US", { style: "currency", currency }).format(cents / 100);
''',
    "package.json": '{"name": "web"}',
}

WEB_FEATURE = {
    "src/notifications/email.ts": '''
/** Send a password reset email containing a one-time token link. */
export async function sendPasswordResetEmail(email: string, token: string): Promise<void> {
  await mailer.send({ to: email, template: "password-reset", vars: { token } });
}
''',
}


WORKER_MAIN = {
    "worker/jobs.py": '''
import random
import time


def retry_with_backoff(fn, retries: int = 4, base_delay: float = 0.5):
    """Call fn and retry on failure with exponential backoff and random jitter."""
    for attempt in range(retries):
        try:
            return fn()
        except Exception:
            time.sleep(base_delay * 2 ** attempt + random.random())
    return fn()


def process_payout_batch(batch_id: str) -> int:
    """Process a batch of merchant payouts from the queue."""
    ...
''',
    "worker/queue.py": '''
class QueueConsumer:
    """Consume jobs from a Redis queue."""

    def poll(self, timeout: int = 5) -> list:
        """Fetch the next jobs from the queue."""
        ...
''',
    "pyproject.toml": "[project]\nname = 'billing-worker'\n",
    "Dockerfile": "FROM python:3.11-slim\n",
}

WORKER_FEATURE = {
    "worker/notify.py": '''
def notify_payout_failed(merchant_email: str, batch_id: str) -> None:
    """Email a merchant when a payout batch fails."""
    ...
''',
}


def main(target: str) -> None:
    root = Path(target).resolve()
    pay = TempRepo(root / "repos" / "payments")
    pay.commit(PAYMENTS_MAIN, "payments service", author="Bob")
    pay.checkout("feat/charge-retries", create=True)
    pay.commit(PAYMENTS_FEATURE, "wip: retry failed charges", author="Alice", email="alice@acme.dev")
    pay.checkout("main")

    web = TempRepo(root / "repos" / "web")
    web.commit(WEB_MAIN, "web app", author="Carol")
    web.checkout("feat/password-reset", create=True)
    web.commit(WEB_FEATURE, "wip: password reset", author="Dave", email="dave@acme.dev")
    web.checkout("main")

    worker = TempRepo(root / "repos" / "billing-worker")
    worker.commit(WORKER_MAIN, "billing worker", author="Erin")
    worker.checkout("feat/payout-alerts", create=True)
    worker.commit(WORKER_FEATURE, "wip: payout failure alerts", author="Frank", email="frank@acme.dev")
    worker.checkout("main")

    (root / "org-code-graph.yaml").write_text("""\
database: {path: .org-code-graph/graph}
cache_dir: .org-code-graph
sources:
  - provider: local
    org: acme
    repos: [repos/payments, repos/web, repos/billing-worker]
""")
    print(f"demo ready: org-code-graph sync -c {root / 'org-code-graph.yaml'}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "demo")
