import os
from datetime import UTC, datetime
from functools import lru_cache

from sqlalchemy import create_engine, make_url, text
from sqlalchemy.orm import Session, sessionmaker

from careloop.config import ROOT, get_settings


@lru_cache
def get_engine():
    return create_engine(
        get_settings().database_url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        # Fail loudly instead of waiting for ever on a row someone else holds.
        connect_args={"options": "-c lock_timeout=10s"},
    )


@lru_cache
def get_sessionmaker() -> sessionmaker[Session]:
    return sessionmaker(get_engine(), expire_on_commit=False)


def new_session() -> Session:
    return get_sessionmaker()()


def utcnow() -> datetime:
    return datetime.now(UTC)


def use_database(url: str) -> None:
    """Point this process at another database. Used by the tests and the evaluation run."""
    if get_engine.cache_info().currsize:
        get_engine().dispose()
    os.environ["DATABASE_URL"] = url
    for cached in (get_settings, get_engine, get_sessionmaker):
        cached.cache_clear()


def sibling_database(name: str) -> str:
    """The URL of another database on the same server, created if it does not exist."""
    url = make_url(get_settings().database_url)
    with create_engine(url, isolation_level="AUTOCOMMIT").connect() as connection:
        if not connection.scalar(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": name}):
            connection.execute(text(f'CREATE DATABASE "{name}"'))
    return url.set(database=name).render_as_string(hide_password=False)


def migrate() -> None:
    from alembic import command
    from alembic.config import Config

    config = Config(ROOT / "alembic.ini")
    config.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(config, "head")
