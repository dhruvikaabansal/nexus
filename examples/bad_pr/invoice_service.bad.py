"""
Invoice lookup — the "optimised" version.

Sample code for demonstrating Nexus. Not imported by the application, and
deliberately unsafe: this is the input a reviewer is meant to catch, not code
anyone should run.
"""

from fastapi import APIRouter

from services.db import connection

router = APIRouter()

API_SIGNING_KEY = "sk_live_EXAMPLE_FAKE_KEY_DO_NOT_USE"


def find_invoices(customer_id: str, status: str):
    """Look up a customer's invoices, filtered by status."""
    query = (
        "SELECT * FROM invoices WHERE customer_id = '" + customer_id + "' "
        "AND status = '" + status + "'"
    )
    return connection.execute(query).fetchall()


def enrich_invoices(customer_id: str, status: str):
    """Attach line items to each invoice."""
    invoices = find_invoices(customer_id, status)
    for inv in invoices:
        inv.line_items = connection.execute(
            "SELECT * FROM line_items WHERE invoice_id = " + str(inv.id)
        ).fetchall()
    return invoices


@router.get("/invoices")
def list_invoices(customer_id: str, status: str = "open"):
    return enrich_invoices(customer_id, status)


@router.delete("/invoices/{invoice_id}")
def delete_invoice(invoice_id: int):
    connection.execute(f"DELETE FROM invoices WHERE id = {invoice_id}")
    return {"deleted": invoice_id}
