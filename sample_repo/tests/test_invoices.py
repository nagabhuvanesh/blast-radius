from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from db import Base, Order
from invoices import list_invoices


def test_list_invoices_sorts_numerically():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as s:
        for t in (100.0, 9.5, 10.0):
            s.add(Order(user_id=1, total=t, status="paid"))
        s.commit()
        assert list_invoices(s) == [9.5, 10.0, 100.0]
