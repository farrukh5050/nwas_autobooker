import os
from contextlib import contextmanager

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import DeclarativeBase, sessionmaker


def create_postgres_engine(database_url: str) -> Engine:
    """Configure a PostgreSQL engine without opening a connection."""
    if not database_url or not database_url.strip():
        raise ValueError("DATABASE_URL is not configured.")

    try:
        url = make_url(database_url.strip())
    except ArgumentError:
        # Never include the connection string in this error.
        raise ValueError(
            "DATABASE_URL is not a valid database URL."
        ) from None

    if url.get_backend_name() not in {"postgres", "postgresql"}:
        raise ValueError(
            "DATABASE_URL must use PostgreSQL."
        )

    # Always use Psycopg 3.
    url = url.set(drivername="postgresql+psycopg")

    return create_engine(
        url,
        pool_pre_ping=True,
        pool_recycle=300,
        pool_size=5,
        max_overflow=5,
        hide_parameters=True,
        connect_args={
            "connect_timeout": 10,
            "sslmode": os.getenv("DB_SSLMODE","require"),
        },
    )


load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not configured.")

engine = create_postgres_engine(DATABASE_URL)

SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    pass


@contextmanager
def session_scope():
    with SessionLocal() as session:
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise