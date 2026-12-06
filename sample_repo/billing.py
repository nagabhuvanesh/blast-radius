def charge_order(conn, order_id):
    row = conn.execute(f"SELECT total FROM orders WHERE id = {order_id}").fetchone()
    if row is None:
        raise ValueError(f"no order {order_id}")
    return round(row[0] * 1.0, 2)
