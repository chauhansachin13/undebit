"""Test fixtures. Database tests run against a throwaway PostgreSQL database created for this run.

Set UNDEBIT_TEST_ADMIN_URL (default postgresql://localhost/postgres) to a role that may create databases.
If no server is reachable, database tests are skipped.
"""

from __future__ import annotations

import os
from datetime import datetime

import psycopg
import pytest
from sqlalchemy import text

from undebit.db.models import Base
from undebit.db.session import create_schema, make_engine, make_sessionmaker
from undebit.domain import IST

ADMIN_URL = os.environ.get("UNDEBIT_TEST_ADMIN_URL", "postgresql://localhost/postgres")


@pytest.fixture(scope="session")
def pg_url():
    name = f"undebit_test_{os.getpid()}"
    try:
        with psycopg.connect(ADMIN_URL, autocommit=True, connect_timeout=3) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
            conn.execute(f'CREATE DATABASE "{name}"')
    except psycopg.OperationalError as exc:  # pragma: no cover - depends on the machine
        pytest.skip(f"PostgreSQL not available: {exc}")
    base = ADMIN_URL.rsplit("/", 1)[0]
    yield f"{base}/{name}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(scope="session")
async def engine(pg_url):
    eng = make_engine(pg_url.replace("postgresql://", "postgresql+psycopg://", 1))
    await create_schema(eng)
    yield eng
    await eng.dispose()


@pytest.fixture
async def db(engine):
    """A session factory over empty tables."""
    tables = ", ".join(f'"{t.name}"' for t in reversed(Base.metadata.sorted_tables))
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    return make_sessionmaker(engine)


@pytest.fixture
def t0():
    return datetime(2026, 12, 1, 10, 0, tzinfo=IST)
