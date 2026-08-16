"""
Invoice lookup — the version currently on main.

Sample code for demonstrating Nexus. Not imported by the application.
"""

import os

from fastapi import APIRouter, Depends

from services.auth import require_admin
from services.db import connection

router = APIRouter()

API_SIGNING_KEY = os.environ["INVOICE_SIGNING_KEY"]


def find_invoices(customer_id: str, status: str):
    """Look up a customer's invoices, filtered by status."""
    query = "SELECT * FROM invoices WHERE customer_id = %s AND status = %s"
    return connection.execute(query, (customer_id, status)).fetchall()


def find_line_items(invoice_ids: list[int]):
    """Fetch line items for many invoices in a single round trip."""
    query = "SELECT * FROM line_items WHERE invoice_id = ANY(%s)"
    return connection.execute(query, (invoice_ids,)).fetchall()


@router.get("/invoices")
def list_invoices(customer_id: str, status: str = "open"):
    invoices = find_invoices(customer_id, status)
    items = find_line_items([inv.id for inv in invoices])
    by_invoice: dict[int, list] = {}
    for item in items:
        by_invoice.setdefault(item.invoice_id, []).append(item)
    for inv in invoices:
        inv.line_items = by_invoice.get(inv.id, [])
    return invoices


@router.delete("/invoices/{invoice_id}")
def delete_invoice(invoice_id: int, _admin=Depends(require_admin)):
    connection.execute("DELETE FROM invoices WHERE id = %s", (invoice_id,))
    return {"deleted": invoice_id}
