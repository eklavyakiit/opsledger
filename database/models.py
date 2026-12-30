
from sqlalchemy import (
    Column,
    Integer,
    String,
    Boolean,
    ForeignKey,
    DateTime,
    Text,
    UniqueConstraint,
    Index
)
from sqlalchemy.sql import func
from database.db import Base

class Account(Base):
    __tablename__ = "accounts"

    account_id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    tier = Column(String, nullable=False)
    region = Column(String, nullable=False)


class Order(Base):
    __tablename__ = "orders"

    order_id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey("accounts.account_id"), nullable=False)
    product_name = Column(String, nullable=False)
    amount = Column(Integer, nullable=False)
    order_date = Column(DateTime, nullable=False)
    status = Column(String, nullable=False)
    is_defective = Column(Boolean, default=False)


class Shipment(Base):
    __tablename__ = "shipments"

    shipment_id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("orders.order_id"), nullable=False)
    status = Column(String, nullable=False)
    shipped_at = Column(DateTime, nullable=True)
    delivered_at = Column(DateTime, nullable=True)


class Refund(Base):
    __tablename__ = "refunds"

    refund_id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("orders.order_id"), nullable=False)
    amount = Column(Integer, nullable=False)
    status = Column(String, nullable=False)
    idempotency_key = Column(String, unique=True, nullable=False)
    created_at = Column(DateTime, server_default=func.now())


class Approval(Base):
    __tablename__ = "approvals"

    approval_id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("orders.order_id"), nullable=False)
    token_hash = Column(String, unique=True, nullable=False)
    status = Column(String, nullable=False)
    expires_at = Column(DateTime, nullable=False)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    log_id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("orders.order_id"), nullable=True)
    action = Column(String, nullable=False)
    details = Column(Text, nullable=True)
    timestamp = Column(DateTime, server_default=func.now())


class RefundOperation(Base):
    __tablename__ = "refund_operations"
    __table_args__ = (
        UniqueConstraint("app_name", "actor_id", "session_id", "call_id"),
    )

    operation_id = Column(String, primary_key=True)
    app_name = Column(String, nullable=False)
    actor_id = Column(String, nullable=False)
    session_id = Column(String, nullable=False)
    call_id = Column(String, nullable=False)
    order_id = Column(Integer, ForeignKey("orders.order_id"), nullable=False)
    account_id = Column(Integer, ForeignKey("accounts.account_id"), nullable=False)
    approval_id = Column(Integer, ForeignKey("approvals.approval_id"), nullable=False, unique=True)
    amount = Column(Integer, nullable=False)
    confirmation_details = Column(Text, nullable=False)


class OrderNote(Base):
    __tablename__ = "order_notes"

    order_id = Column(Integer, ForeignKey("orders.order_id"), primary_key=True)
    customer_notes = Column(Text, nullable=False)


class ChaosOperation(Base):
    __tablename__ = "chaos_operations"

    operation_id = Column(String, ForeignKey("refund_operations.operation_id"), primary_key=True)
    scenario = Column(String, nullable=False)
    refund_status = Column(String, nullable=False)
    failed_attempts = Column(Integer, nullable=False, default=0)


class DemoReplacementShipment(Base):
    __tablename__ = "demo_replacement_shipments"

    operation_id = Column(String, ForeignKey("chaos_operations.operation_id"), primary_key=True)
    order_id = Column(Integer, ForeignKey("orders.order_id"), nullable=False)
    status = Column(String, nullable=False)
    cancelled_at = Column(DateTime, nullable=True)


Index(
    "uq_successful_refund_per_order",
    Refund.order_id,
    unique=True,
    sqlite_where=(Refund.status == "success")
)
