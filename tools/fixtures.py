"""
Demo fixtures.

A realistic snapshot of a repository mid-sprint: one PR that genuinely
deserves to be blocked (SQL injection + a hardcoded secret + an N+1 query),
a backlog of stale PRs, and a commit history. Running Nexus in demo mode
against this data exercises every agent and every routing branch without
touching a real GitHub or Slack account.

The SQL injection is deliberate and lives only in this fixture string — it is
sample input for the review agent, not code that Nexus executes.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

NOW = datetime.now(timezone.utc)


def _hours_ago(h: float) -> str:
    return (NOW - timedelta(hours=h)).isoformat()


DEMO_REPO = "acme/payments-api"

PR_DIFF = """### services/billing/lookup.py (modified)
Additions: +41 | Deletions: -6
```diff
@@ -12,9 +12,20 @@ from services.db import connection
+API_SIGNING_KEY = "sk_live_EXAMPLE_FAKE_KEY_DO_NOT_USE"
+
 def find_invoices(customer_id, status):
-    query = "SELECT * FROM invoices WHERE customer_id = %s AND status = %s"
-    return connection.execute(query, (customer_id, status)).fetchall()
+    query = (
+        "SELECT * FROM invoices WHERE customer_id = '" + customer_id + "' "
+        "AND status = '" + status + "'"
+    )
+    return connection.execute(query).fetchall()
+
+
+def enrich_invoices(customer_id, status):
+    invoices = find_invoices(customer_id, status)
+    for inv in invoices:
+        inv.line_items = connection.execute(
+            "SELECT * FROM line_items WHERE invoice_id = " + str(inv.id)
+        ).fetchall()
+    return invoices
```

### services/billing/routes.py (modified)
Additions: +14 | Deletions: -2
```diff
@@ -30,8 +30,18 @@ router = APIRouter()
 @router.get("/invoices")
 def list_invoices(customer_id: str, status: str = "open"):
-    return find_invoices(customer_id, status)
+    return enrich_invoices(customer_id, status)
+
+
+@router.delete("/invoices/{invoice_id}")
+def delete_invoice(invoice_id: int):
+    connection.execute(f"DELETE FROM invoices WHERE id = {invoice_id}")
+    return {"deleted": invoice_id}
```
"""

PR_METADATA = f"""Title: Speed up invoice lookup and add delete endpoint
Author: jordan-dev
Branch: feat/invoice-perf → main
Body: Customers complained the invoice list was slow, so I inlined the filters
into the SQL string to avoid the parameter binding overhead. Also added the
delete endpoint product asked for. Tested locally.
Labels: ['performance', 'needs-review']
Requested reviewers: ['sam-lead']
State: open
Created: {_hours_ago(2)}
Commits: 3
Changed files: 2
"""

OPEN_PRS = """PR #482: Speed up invoice lookup and add delete endpoint | Author: jordan-dev | Age: 2.0h | Review comments: 0 | Base: main | Draft: False
PR #477: Migrate auth service to new token format | Author: priya-eng | Age: 91.4h | Review comments: 0 | Base: main | Draft: False
PR #471: Refactor webhook retry logic | Author: sam-lead | Age: 137.2h | Review comments: 2 | Base: main | Draft: False
PR #468: Bump dependencies for Q3 security audit | Author: dependabot | Age: 168.0h | Review comments: 0 | Base: main | Draft: False
PR #465: WIP: new pricing engine | Author: jordan-dev | Age: 212.6h | Review comments: 1 | Base: release/2.4 | Draft: True
"""

RECENT_COMMITS = f"""- [a3f91c2] Inline SQL filters in invoice lookup by jordan-dev at {_hours_ago(2.5)}
- [7b2e884] Add delete invoice endpoint by jordan-dev at {_hours_ago(3.1)}
- [c19da05] Fix flaky billing integration test by sam-lead at {_hours_ago(9.4)}
- [e88f430] Update token refresh window to 15m by priya-eng at {_hours_ago(20.2)}
- [1d47a6b] Revert "cache customer lookups" by sam-lead at {_hours_ago(26.8)}
- [90cbb17] Add structured logging to webhook handler by sam-lead at {_hours_ago(31.0)}
- [4a0e2f9] Bump cryptography to 43.0.1 by dependabot at {_hours_ago(48.5)}
"""

REPO_FILES = {
    "README.md": (
        "# payments-api\n\n"
        "Internal billing and invoicing service.\n\n"
        "## Conventions\n"
        "- All SQL must use parameterised queries. No string interpolation.\n"
        "- Secrets come from the environment, never the source tree.\n"
        "- Every endpoint that mutates data requires an auth dependency.\n"
    ),
    "services/billing/lookup.py": (
        "from services.db import connection\n\n\n"
        "def find_invoices(customer_id, status):\n"
        '    query = "SELECT * FROM invoices WHERE customer_id = %s AND status = %s"\n'
        "    return connection.execute(query, (customer_id, status)).fetchall()\n"
    ),
    "CHANGELOG.md": "# Changelog\n\n## [2.3.0]\n- Added webhook retry backoff\n",
}


def get_fixture_file(path: str) -> str:
    if path in REPO_FILES:
        return REPO_FILES[path]
    available = ", ".join(REPO_FILES)
    return f"Error reading file: '{path}' not found in demo repo. Available: {available}"
