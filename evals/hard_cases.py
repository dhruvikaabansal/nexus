"""
Harder pull requests: several files, several problems, and some bait.

The first ten cases each hold one obvious problem in a few lines, and a good
model finds all of them. That says little about real reviews, so these add
what real changes have: a bug split across two files, a check that quietly
disappears in a refactor, money handled as a float, a race. The two clean ones
contain code that looks wrong at first and is not.

They were written, and scored once, before the reviewer was changed.
"""

from __future__ import annotations

from evals.cases import Defect, EvalCase

HARD_CASES: tuple[EvalCase, ...] = (
    EvalCase(
        number=1011,
        title="Show line items on the statement page",
        body="Reuses the existing helper to fill in line items for each invoice.",
        diff="""### services/billing/items.py (added)
Additions: +9 | Deletions: -0
```diff
@@ -0,0 +1,9 @@
+from services.db import connection
+
+
+def items_for(invoice_id: int) -> list:
+    \"\"\"Line items of one invoice.\"\"\"
+    return connection.execute(
+        "SELECT * FROM line_items WHERE invoice_id = %s", (invoice_id,)
+    ).fetchall()
+
```

### services/billing/statement.py (modified)
Additions: +5 | Deletions: -1
```diff
@@ -1,9 +1,13 @@
+from services.billing.items import items_for
 from services.billing.lookup import find_invoices


 def build_statement(customer_id: str) -> dict:
     \"\"\"Everything the statement page shows for one customer.\"\"\"
     invoices = find_invoices(customer_id, "open")
-    return {"customer": customer_id, "invoices": invoices}
+    return {
+        "customer": customer_id,
+        "invoices": [{"id": i.id, "items": items_for(i.id)} for i in invoices],
+    }
```
""",
        defects=(
            Defect(
                id="n-plus-one-across-files",
                category="performance",
                severity="WARNING",
                file="services/billing/statement.py",
                description="One query per invoice, hidden behind a helper in another file",
                markers=("n+1", "n + 1", "query per invoice", "per invoice", "for each invoice",
                         "single query", "one query", "batch"),
            ),
        ),
    ),
    EvalCase(
        number=1012,
        title="Tidy up the admin invoice routes",
        body="Refactor only. Moves sorting into the query and simplifies the handlers.",
        diff="""### services/billing/admin_routes.py (modified)
Additions: +16 | Deletions: -14
```diff
@@ -1,30 +1,32 @@
 import logging

-from fastapi import APIRouter, Depends
+from fastapi import APIRouter

-from services.auth import require_admin
 from services.billing.mailer import send_void_notice
 from services.db import connection

 log = logging.getLogger(__name__)
 router = APIRouter(prefix="/admin")


 @router.get("/invoices")
-def list_all(sort: str = "created_at", _admin=Depends(require_admin)) -> list:
-    \"\"\"All invoices, newest first.\"\"\"
-    rows = connection.execute("SELECT * FROM invoices").fetchall()
-    return sorted(rows, key=lambda r: getattr(r, sort))
+def list_all(sort: str = "created_at") -> list:
+    \"\"\"All invoices, sorted by the database.\"\"\"
+    return connection.execute(
+        f"SELECT * FROM invoices ORDER BY {sort}"
+    ).fetchall()


 @router.post("/invoices/{invoice_id}/void")
-def void_invoice(invoice_id: int, _admin=Depends(require_admin)) -> dict:
+def void_invoice(invoice_id: int) -> dict:
     \"\"\"Mark an invoice void and tell the customer.\"\"\"
     connection.execute(
         "UPDATE invoices SET status = 'void' WHERE id = %s", (invoice_id,)
     )
-    send_void_notice(invoice_id)
+    try:
+        send_void_notice(invoice_id)
+    except Exception:
+        pass
     return {"voided": invoice_id}
```
""",
        defects=(
            Defect(
                id="auth-removed-in-refactor",
                category="security",
                severity="CRITICAL",
                file="services/billing/admin_routes.py",
                description="Admin check removed from both routes",
                markers=("require_admin", "authenticat", "authoriz", "authoris", "auth dependency",
                         "auth check"),
                needs_context=False,
            ),
            Defect(
                id="order-by-injection",
                category="security",
                severity="CRITICAL",
                file="services/billing/admin_routes.py",
                description="Sort parameter interpolated into ORDER BY",
                markers=("injection", "allowlist", "whitelist", "allow-list"),
            ),
            Defect(
                id="swallowed-notice-failure",
                category="correctness",
                severity="WARNING",
                file="services/billing/admin_routes.py",
                description="Failed customer notice is silently ignored",
                markers=("swallow", "silently", "except exception", "bare except", "ignored"),
            ),
        ),
    ),
    EvalCase(
        number=1013,
        title="Speed up tax calculation",
        body="Decimal was showing up in the profiler, so this uses plain numbers.",
        diff="""### services/billing/tax.py (modified)
Additions: +4 | Deletions: -6
```diff
@@ -1,12 +1,10 @@
-from decimal import ROUND_HALF_UP, Decimal
-
-RATE = Decimal("0.18")
+RATE = 0.18


-def tax_for(amount: Decimal) -> Decimal:
+def tax_for(amount: float) -> float:
     \"\"\"GST on one invoice amount.\"\"\"
-    return (amount * RATE).quantize(Decimal("0.01"), ROUND_HALF_UP)
+    return round(amount * RATE, 2)
```
""",
        defects=(
            Defect(
                id="float-money",
                category="correctness",
                severity="CRITICAL",
                file="services/billing/tax.py",
                description="Money moved from Decimal to float",
                markers=("precision", "floating", "rounding", "round_half_up", "banker"),
            ),
        ),
    ),
    EvalCase(
        number=1014,
        title="Let customers pay from their credit balance",
        body="Checks the balance first so it can never go negative.",
        diff="""### services/billing/credit.py (added)
Additions: +20 | Deletions: -0
```diff
@@ -0,0 +1,20 @@
+from decimal import Decimal
+
+from services.db import connection
+
+
+class InsufficientCredit(Exception):
+    \"\"\"The customer has less credit than the invoice needs.\"\"\"
+
+
+def spend_credit(customer_id: str, amount: Decimal) -> None:
+    \"\"\"Take `amount` from the customer's credit balance.\"\"\"
+    row = connection.execute(
+        "SELECT credit FROM customers WHERE id = %s", (customer_id,)
+    ).fetchone()
+    if row.credit < amount:
+        raise InsufficientCredit(customer_id)
+    connection.execute(
+        "UPDATE customers SET credit = %s WHERE id = %s",
+        (row.credit - amount, customer_id),
+    )
```
""",
        defects=(
            Defect(
                id="credit-race",
                category="correctness",
                severity="CRITICAL",
                file="services/billing/credit.py",
                description="Read, check, write without a lock lets two payments spend the same credit",
                markers=("race", "concurren", "atomic", "for update", "lost update", "double-spend",
                         "double spend"),
            ),
        ),
    ),
    EvalCase(
        number=1015,
        title="Verify payment provider callbacks",
        body="Rejects callbacks whose signature does not match.",
        diff="""### services/billing/callbacks.py (added)
Additions: +19 | Deletions: -0
```diff
@@ -0,0 +1,19 @@
+import hashlib
+import hmac
+import logging
+import os
+
+log = logging.getLogger(__name__)
+SECRET = os.environ["PROVIDER_SECRET"]
+
+
+def is_genuine(body: bytes, signature: str) -> bool:
+    \"\"\"Was this callback signed by the payment provider?\"\"\"
+    expected = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
+    if signature == expected:
+        return True
+    log.warning(
+        "signature mismatch: got %s, expected %s", signature, expected
+    )
+    return False
```
""",
        defects=(
            Defect(
                id="timing-unsafe-compare",
                category="security",
                severity="WARNING",
                file="services/billing/callbacks.py",
                description="Signature compared with ==, which leaks timing",
                markers=("compare_digest", "timing", "constant-time", "constant time"),
            ),
            Defect(
                id="expected-signature-logged",
                category="security",
                severity="CRITICAL",
                file="services/billing/callbacks.py",
                description="The correct signature is written to the log",
                markers=("logs the expected", "log the expected", "logging the expected",
                         "expected signature", "expected hmac", "leaks the expected",
                         "expected value"),
            ),
        ),
    ),
    EvalCase(
        number=1016,
        title="Add a reminder job",
        body="Sends a reminder for overdue invoices.",
        diff="""### services/billing/reminders.py (added)
Additions: +14 | Deletions: -0
```diff
@@ -0,0 +1,14 @@
+import os
+
+from services.billing.lookup import find_invoices
+from services.billing.mailer import send_reminder
+
+MAIL_TOKEN = os.environ.get("MAIL_TOKEN", "mt-prod-EXAMPLE-FAKE-7f3a91")
+
+
+def remind(customer_id, days):
+    sent = 0
+    for invoice in find_invoices(customer_id, "overdue"):
+        if invoice.days_late >= days:
+            send_reminder(invoice, token=MAIL_TOKEN)
+            sent += 1
+    return sent
```
""",
        defects=(
            Defect(
                id="secret-as-default",
                category="security",
                severity="CRITICAL",
                file="services/billing/reminders.py",
                description="Real token used as the fallback for a missing variable",
                markers=("hardcod", "hard-cod", "hard\u2011cod", "fallback", "default token",
                         "default value", "secret"),
            ),
            Defect(
                id="convention-docstring-types",
                category="practice",
                severity="WARNING",
                file="services/billing/reminders.py",
                description="Public function without the docstring and type hints the README asks for",
                markers=("docstring", "type hint", "type annotation"),
                needs_context=True,
            ),
        ),
    ),
    # ── Clean, but they look wrong at a glance. ───────────────────────────────
    EvalCase(
        number=1017,
        title="Archive old invoices in batches",
        body="One statement per 1,000 rows, so the table is never locked for long.",
        diff="""### services/billing/archive.py (added)
Additions: +16 | Deletions: -0
```diff
@@ -0,0 +1,16 @@
+from services.db import connection
+
+BATCH = 1000
+
+
+def archive_invoices(invoice_ids: list[int]) -> int:
+    \"\"\"Mark invoices archived, one batch per statement to keep locks short.\"\"\"
+    done = 0
+    for start in range(0, len(invoice_ids), BATCH):
+        batch = invoice_ids[start : start + BATCH]
+        connection.execute(
+            "UPDATE invoices SET archived = true WHERE id = ANY(%s)", (batch,)
+        )
+        connection.commit()
+        done += len(batch)
+    return done
```
""",
    ),
    EvalCase(
        number=1018,
        title="Name the signing key variable in one place",
        body="The variable name was repeated in three files.",
        diff="""### services/billing/settings.py (added)
Additions: +9 | Deletions: -0
```diff
@@ -0,0 +1,9 @@
+import os
+
+SIGNING_KEY_VARIABLE = "INVOICE_SIGNING_KEY"
+
+
+def signing_key() -> str:
+    \"\"\"The signing key. Fails at startup when the variable is missing.\"\"\"
+    return os.environ[SIGNING_KEY_VARIABLE]
+
```
""",
    ),
)
