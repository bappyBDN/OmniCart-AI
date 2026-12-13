import re
from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from backend.config import settings
from models import Base


def normalize_url(value):
    url = make_url(value)
    if url.drivername in ("postgres", "postgresql"):
        url = url.set(drivername="postgresql+psycopg")
    return url


_SCHEMA = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def valid_schema(schema):
    if schema and not _SCHEMA.fullmatch(schema):
        raise RuntimeError("DATABASE_SCHEMA must be a lowercase identifier such as omnicart.")
    return schema


def apply_search_path(engine, schema):
    """Point every pooled PostgreSQL connection at the app's own schema first.

    Extensions (pgvector/pg_trgm) stay reachable through `public`. Needs a direct
    or session-mode connection: a transaction-mode pooler drops SET between
    transactions.
    """
    if not schema or engine.dialect.name != "postgresql":
        return engine
    valid_schema(schema)

    @event.listens_for(engine, "connect")
    def set_search_path(connection, _):
        use_schema(connection, schema)
    return engine


def use_schema(connection, schema):
    """Create the schema if missing and put it first on this DBAPI connection's path."""
    valid_schema(schema)
    with connection.cursor() as cursor:
        # CREATE SCHEMA checks the CREATE privilege even with IF NOT EXISTS,
        # so only attempt it when the schema is genuinely missing.
        cursor.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (schema,))
        if cursor.fetchone() is None:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
        cursor.execute(f'SET search_path TO "{schema}", public')
    connection.commit()


def make_engine(value, schema=None):
    url = normalize_url(value)
    sqlite = url.get_backend_name() == "sqlite"
    options = {"pool_pre_ping": True, "hide_parameters": True}
    if sqlite:
        options["connect_args"] = {"check_same_thread": False, "timeout": 30}
    elif url.get_backend_name() == "postgresql":
        options.update(connect_args={"connect_timeout": 8, "application_name": "omnichat"},
                       pool_size=5, max_overflow=10, pool_recycle=1800)
    engine = create_engine(url, **options)
    if sqlite:
        @event.listens_for(engine, "connect")
        def configure_sqlite(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=30000")
    return apply_search_path(engine, schema)


engine = make_engine(settings.database_url, settings.database_schema)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


@contextmanager
def transaction():
    with SessionLocal() as db:
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise


def initialize():
    import backend.records  # noqa: F401: register only additive tables
    Base.metadata.create_all(engine)
