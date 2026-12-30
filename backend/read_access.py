"""Authorize an operational read and perform it in the same SQLite snapshot."""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from database.db import SessionLocal
from database.models import Account, Order


class AccessDenied(Exception):
    """The requested record is not available in the caller's account scope."""


@contextmanager
def authorized_read(
    accounts: frozenset[int], *, order_id: int | None = None, account_id: int | None = None,
) -> Iterator[tuple[Session, int]]:
    if not accounts or (order_id is None) == (account_id is None):
        raise AccessDenied
    with SessionLocal.begin() as db:
        db.execute(text("BEGIN"))
        if order_id is not None:
            account_id = db.scalar(select(Order.account_id).where(
                Order.order_id == order_id, Order.account_id.in_(accounts),
            ))
        if account_id not in accounts or db.get(Account, account_id) is None:
            raise AccessDenied
        yield db, account_id
