"""Async engine and session factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from undebit.db.models import Base


def make_engine(url: str, **kw) -> AsyncEngine:
    return create_async_engine(url, pool_pre_ping=True, **kw)


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


# Columns added after the first release. create_all does not alter existing tables, so databases created
# earlier get them here (the schema is small enough not to need a migration tool).
_ADDED_COLUMNS = (
    "ALTER TABLE cases ADD COLUMN IF NOT EXISTS run_started_at TIMESTAMP WITH TIME ZONE",
    "CREATE INDEX IF NOT EXISTS ix_cases_run_started_at ON cases (run_started_at)",
    "ALTER TABLE proposals ADD COLUMN IF NOT EXISTS outgoing_reply TEXT",
)


async def create_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if conn.dialect.name == "postgresql":
            for statement in _ADDED_COLUMNS:
                await conn.exec_driver_sql(statement)


async def drop_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@asynccontextmanager
async def session_scope(factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except BaseException:
            await session.rollback()
            raise


def libpq_url(sqlalchemy_url: str) -> str:
    """postgresql+psycopg://... -> postgresql://... (for psycopg / the LangGraph checkpointer)."""
    return sqlalchemy_url.replace("postgresql+psycopg://", "postgresql://", 1)
