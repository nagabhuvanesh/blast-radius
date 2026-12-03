from orders import order_total


def test_order_total():
    class Cur:
        def fetchone(self):
            return (1, 9.5)

    class Conn:
        def execute(self, sql, params):
            return Cur()

    assert order_total(Conn(), 1) == 9.5
