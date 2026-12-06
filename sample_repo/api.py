"""HTTP routes for the shop."""

from billing import charge_order
from invoices import list_invoices
from router import get, post


@post("/checkout")
def checkout(conn, order_id):
    return charge_order(conn, order_id)


@get("/invoices")
def show_invoices(session):
    return list_invoices(session)
