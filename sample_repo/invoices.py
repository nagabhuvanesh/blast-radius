"""Invoice listing. Uses SQLAlchemy, so the SQL is hidden in an ORM call."""

from db import Order


def list_invoices(session):
    rows = session.query(Order.total).order_by(Order.total).all()
    return [r[0] for r in rows]
