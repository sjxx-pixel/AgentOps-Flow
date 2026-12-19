from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from fastapi.encoders import jsonable_encoder
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.engine import CursorResult, Engine, make_url
from sqlalchemy.orm import Session

from app.core.errors import missing

_sqlite_begin_immediate: ContextVar[bool] = ContextVar(
    "aof_sqlite_begin_immediate", default=False
)


def create_db_engine(url: str) -> Engine:
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite":
        return create_engine(parsed)
    if parsed.database and parsed.database != ":memory:":
        Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        parsed, connect_args={"check_same_thread": False, "timeout": 15.0}
    )

    @event.listens_for(engine, "connect")
    def configure(connection, _):
        connection.isolation_level = None
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=15000")
            cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()

    @event.listens_for(engine, "begin")
    def begin(connection):
        # Include DDL and SAVEPOINT in the outer transaction on SQLite.
        stmt = "BEGIN IMMEDIATE" if _sqlite_begin_immediate.get() else "BEGIN"
        connection.exec_driver_sql(stmt)

    return engine


@contextmanager
def immediate_write_transaction(db: Session):
    """End any prior read-only snapshot and open a SQLite BEGIN IMMEDIATE transaction.

    Prevents instant SQLITE_BUSY read-to-write lock-upgrade deadlocks when
    concurrent requests read and then insert audit/state rows on SQLite.
    On PostgreSQL this starts a normal transaction.
    """
    db.rollback()
    token = _sqlite_begin_immediate.set(True)
    try:
        db.connection()
        yield
    finally:
        _sqlite_begin_immediate.reset(token)


def scoped(ctx, model):
    return select(model).where(model.workspace_id == ctx.workspace_id)


def one(db, query):
    row = db.scalar(query)
    if row is None:
        raise missing()
    return row


def exec_rowcount(db: Session, stmt: Any) -> int:
    res = cast(CursorResult[Any], db.execute(stmt))
    return int(res.rowcount or 0)


def record(row):
    return {
        column.key: jsonable_encoder(
            getattr(row, column.key), custom_encoder={Decimal: str}
        )
        for column in row.__table__.columns
    }


def page_rows(db, query, page, size, convert=record, joined=False):
    total = db.scalar(
        select(func.count()).select_from(query.order_by(None).subquery())
    )
    result = db.execute(query.offset((page - 1) * size).limit(size))
    return dict(
        items=[convert(row) for row in (result if joined else result.scalars())],
        total=total,
        page=page,
        page_size=size,
    )
