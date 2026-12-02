from functools import lru_cache

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from fedisport.config import get_settings


@lru_cache
def get_engine() -> AsyncEngine:
    # web and worker each get up to 30; Postgres allows 100
    return create_async_engine(
        get_settings().database_url,
        pool_pre_ping=True,
        # every process (each web pod, each worker) has its own pool, and they share
        # Postgres's max_connections (100 by default) with Keycloak: 15 at most each
        pool_size=5,
        max_overflow=10,
        pool_timeout=20,
    )


@lru_cache
def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(get_engine(), expire_on_commit=False)


def libpq_url(sqlalchemy_url: str) -> str:
    """postgresql+psycopg://… → postgresql://… (for psycopg/procrastinate directly)."""
    scheme, rest = sqlalchemy_url.split("://", 1)
    return "postgresql://" + rest if scheme.startswith("postgresql") else sqlalchemy_url
