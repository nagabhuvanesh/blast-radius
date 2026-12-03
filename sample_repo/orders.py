def order_total(conn, order_id):
    row = conn.execute("SELECT id, total FROM orders WHERE id = ?", (order_id,)).fetchone()
    return row[1]


def apply_discount(conn, order_id, pct):
    conn.execute("UPDATE orders SET total = total * ? WHERE id = ?", (1 - pct, order_id))
