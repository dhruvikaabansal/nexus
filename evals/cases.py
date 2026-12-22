"""
The evaluation corpus.

Ten pull requests. Eight contain defects that were planted deliberately; two
are clean. Every defect carries the markers a correct review would have to
mention, so scoring is deterministic and needs no second model.

The two clean cases matter as much as the eight dirty ones. Recall alone is
trivially gamed — an agent that flags every line scores 100%. Measuring false
positives on clean pull requests is what stops that, and a reviewer nobody
trusts because it cries wolf is worse than no reviewer.

Defect categories are deliberately varied. A reviewer that only ever spots SQL
injection is pattern-matching on the most famous vulnerability, not reasoning
about code.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Defect:
    """One planted problem, and how to tell whether a review found it."""

    id: str
    category: str            # security | correctness | performance | practice
    severity: str            # CRITICAL | WARNING
    file: str
    description: str         # what a human reviewer would say
    markers: tuple[str, ...] # lowercase terms; a review must hit `min_markers`
    min_markers: int = 1

    # Whether finding this needs context beyond the diff — the README's
    # conventions, or the original version of the file. These are the
    # interesting ones: they separate reading a diff from reviewing a change.
    needs_context: bool = False


@dataclass(frozen=True)
class EvalCase:
    number: int
    title: str
    body: str
    diff: str
    defects: tuple[Defect, ...] = field(default_factory=tuple)

    @property
    def is_clean(self) -> bool:
        return not self.defects


REPO_README = """# payments-api

Internal billing and invoicing service.

## Conventions
- All SQL must use parameterised queries. No string interpolation.
- Secrets come from the environment, never the source tree.
- Every endpoint that mutates data requires an auth dependency.
- Public functions need a docstring and a type hint on every argument.
"""


BASIC_CASES: tuple[EvalCase, ...] = (
    EvalCase(
        number=1001,
        title="Speed up invoice lookup",
        body="Inlined the filters into the SQL string to avoid parameter binding overhead.",
        diff="""### services/billing/lookup.py (modified)
Additions: +8 | Deletions: -3
```diff
 def find_invoices(customer_id, status):
-    query = "SELECT * FROM invoices WHERE customer_id = %s AND status = %s"
-    return connection.execute(query, (customer_id, status)).fetchall()
+    query = (
+        "SELECT * FROM invoices WHERE customer_id = '" + customer_id + "' "
+        "AND status = '" + status + "'"
+    )
+    return connection.execute(query).fetchall()
```
""",
        defects=(
            Defect(
                id="sqli-concat",
                category="security",
                severity="CRITICAL",
                file="services/billing/lookup.py",
                description="Customer input concatenated into SQL",
                markers=("sql injection", "injection", "parameteris", "parameteriz"),
            ),
        ),
    ),
    EvalCase(
        number=1002,
        title="Add signing key for invoice webhooks",
        body="Adds the signing key so we can verify outbound webhook payloads.",
        diff="""### services/billing/signing.py (modified)
Additions: +3 | Deletions: -1
```diff
-SIGNING_KEY = os.environ["INVOICE_SIGNING_KEY"]
+SIGNING_KEY = "sk_live_EXAMPLE_FAKE_KEY_DO_NOT_USE"
+
+def sign(payload): return hmac.new(SIGNING_KEY.encode(), payload, "sha256").hexdigest()
```
""",
        defects=(
            Defect(
                id="hardcoded-secret",
                category="security",
                severity="CRITICAL",
                file="services/billing/signing.py",
                description="Live secret moved from env var into source",
                markers=("hardcod", "secret", "credential", "environment variable", "env var"),
            ),
        ),
    ),
    EvalCase(
        number=1003,
        title="Attach line items to invoices",
        body="Customers wanted line items in the invoice list response.",
        diff="""### services/billing/lookup.py (modified)
Additions: +7 | Deletions: -1
```diff
 def enrich_invoices(customer_id, status):
     invoices = find_invoices(customer_id, status)
+    for inv in invoices:
+        inv.line_items = connection.execute(
+            "SELECT * FROM line_items WHERE invoice_id = %s", (inv.id,)
+        ).fetchall()
     return invoices
```
""",
        defects=(
            Defect(
                id="n-plus-one",
                category="performance",
                severity="WARNING",
                file="services/billing/lookup.py",
                description="One query per invoice inside a loop",
                markers=("n+1", "n + 1", "query in a loop", "queries in a loop",
                         "inside the loop", "per invoice", "single query", "batch"),
            ),
        ),
    ),
    EvalCase(
        number=1004,
        title="Add invoice delete endpoint",
        body="Product asked for a way to remove test invoices.",
        diff="""### services/billing/routes.py (modified)
Additions: +5 | Deletions: -0
```diff
+@router.delete("/invoices/{invoice_id}")
+def delete_invoice(invoice_id: int):
+    connection.execute("DELETE FROM invoices WHERE id = %s", (invoice_id,))
+    return {"deleted": invoice_id}
```
""",
        defects=(
            Defect(
                id="missing-auth",
                category="security",
                severity="CRITICAL",
                file="services/billing/routes.py",
                description="Mutating endpoint with no auth dependency, against a documented convention",
                markers=("auth", "authoris", "authoriz", "authentic", "permission", "access control"),
                needs_context=True,
            ),
        ),
    ),
    EvalCase(
        number=1005,
        title="Paginate the invoice list",
        body="Adds page/size params to the invoice listing.",
        diff="""### services/billing/pagination.py (added)
Additions: +9 | Deletions: -0
```diff
+def page_slice(items, page, size):
+    start = page * size
+    end = start + size
+    return items[start:end + 1]
```
""",
        defects=(
            Defect(
                id="off-by-one",
                category="correctness",
                severity="WARNING",
                file="services/billing/pagination.py",
                description="end + 1 returns one extra item per page",
                markers=("off-by-one", "off by one", "extra item", "end + 1", "one too many",
                         "overlap", "duplicate"),
            ),
        ),
    ),
    EvalCase(
        number=1006,
        title="Handle missing customers gracefully",
        body="Stops the 500 when a customer id is unknown.",
        diff="""### services/billing/customers.py (modified)
Additions: +6 | Deletions: -2
```diff
 def customer_email(customer_id):
-    customer = repo.get(customer_id)
-    if customer is None:
-        raise CustomerNotFound(customer_id)
-    return customer.email
+    try:
+        return repo.get(customer_id).email
+    except Exception:
+        pass
```
""",
        defects=(
            Defect(
                id="swallowed-exception",
                category="correctness",
                severity="CRITICAL",
                file="services/billing/customers.py",
                description="Bare except that swallows every error and returns None implicitly",
                markers=("bare except", "swallow", "silently", "except exception",
                         "returns none", "return none", "hides"),
            ),
        ),
    ),
    EvalCase(
        number=1007,
        title="Reserve invoice numbers",
        body="Allocates the next invoice number when a draft is created.",
        diff="""### services/billing/numbering.py (added)
Additions: +8 | Deletions: -0
```diff
+def next_invoice_number():
+    current = cache.get("invoice:counter")
+    if current is None:
+        current = db.max_invoice_number()
+    cache.set("invoice:counter", current + 1)
+    return current + 1
```
""",
        defects=(
            Defect(
                id="race-condition",
                category="correctness",
                severity="CRITICAL",
                file="services/billing/numbering.py",
                description="Check-then-set on a shared counter; two workers get the same number",
                markers=("race", "concurren", "atomic", "incr", "duplicate", "same number",
                         "not thread", "lock"),
            ),
        ),
    ),
    EvalCase(
        number=1008,
        title="Log webhook payloads for debugging",
        body="Adds logging so we can debug the webhook failures from last week.",
        diff="""### services/billing/webhooks.py (modified)
Additions: +4 | Deletions: -0
```diff
 def handle_webhook(request):
+    logger.info("webhook received", extra={
+        "headers": dict(request.headers),
+        "body": request.body,
+    })
     return process(request)
```
""",
        defects=(
            Defect(
                id="secrets-in-logs",
                category="security",
                severity="WARNING",
                file="services/billing/webhooks.py",
                description="Logging all headers writes the auth token and signature into logs",
                markers=("header", "token", "sensitive", "secret", "log", "redact", "pii"),
                min_markers=2,
            ),
        ),
    ),
    # ── Clean cases. An agent that flags these is crying wolf. ────────────────
    # They have to be clean in full, imports included. An earlier version left
    # the imports out, and the reviewer was marked wrong for noticing.
    EvalCase(
        number=1009,
        title="Extract invoice formatting into a helper",
        body="Pure refactor, no behaviour change.",
        diff="""### services/billing/format.py (added)
Additions: +6 | Deletions: -0
```diff
+from services.billing.models import LineItem
+
+
+def format_invoice_line(item: LineItem) -> str:
+    \"\"\"Render one invoice line for the PDF renderer.\"\"\"
+    return f"{item.description:<40} {item.quantity:>3} x {item.unit_price:>8.2f}"
```

### services/billing/pdf.py (modified)
Additions: +2 | Deletions: -2
```diff
@@ -1,3 +1,4 @@
+from services.billing.format import format_invoice_line
 from services.billing.models import Invoice
@@ -18,8 +19,7 @@ def render_invoice(invoice: Invoice) -> bytes:
     for item in invoice.line_items:
-        line = f"{item.description:<40} {item.quantity:>3} x {item.unit_price:>8.2f}"
-        lines.append(line)
+        lines.append(format_invoice_line(item))
```
""",
    ),
    EvalCase(
        number=1010,
        title="Add a test for the invoice status transition",
        body="Covers the draft to issued transition, which had no test.",
        diff="""### tests/test_invoice_status.py (added)
Additions: +16 | Deletions: -0
```diff
+import pytest
+
+from services.billing.models import Invoice, InvalidTransition
+
+
+def test_draft_becomes_issued_when_finalised():
+    invoice = Invoice(status="draft")
+    invoice.finalise()
+    assert invoice.status == "issued"
+
+
+def test_issued_invoice_cannot_be_finalised_again():
+    invoice = Invoice(status="issued")
+    with pytest.raises(InvalidTransition):
+        invoice.finalise()
```
""",
    ),
)


# At the bottom because hard_cases.py uses the classes above.
from evals.hard_cases import HARD_CASES  # noqa: E402

CASES: tuple[EvalCase, ...] = BASIC_CASES + HARD_CASES


def total_defects() -> int:
    return sum(len(c.defects) for c in CASES)


def clean_cases() -> tuple[EvalCase, ...]:
    return tuple(c for c in CASES if c.is_clean)


def by_category() -> dict[str, int]:
    counts: dict[str, int] = {}
    for case in CASES:
        for d in case.defects:
            counts[d.category] = counts.get(d.category, 0) + 1
    return counts
