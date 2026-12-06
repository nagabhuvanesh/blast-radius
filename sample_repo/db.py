"""SQLAlchemy model for the shop database (matches schema.sql)."""

from sqlalchemy import Column, Float, Integer, String
from sqlalchemy.orm import declarative_base

Base = declarative_base()


class Order(Base):
    __tablename__ = "orders"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False)
    total = Column(Float)
    status = Column(String, nullable=False)
