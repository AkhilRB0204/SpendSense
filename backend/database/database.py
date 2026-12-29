import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

SQLALCHEMY_DATABASE_URL = os.getenv(
    "DATABASE_URL",
    f"sqlite:///{os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'spendsense.db')}"
)

if SQLALCHEMY_DATABASE_URL.startswith("postgres://"):
    SQLALCHEMY_DATABASE_URL = SQLALCHEMY_DATABASE_URL.replace("postgres://", "postgresql://", 1)

# Supabase's pooler allows 15 client connections per pool on its smallest plans (direct
# connections: 60). One app instance uses at most DB_POOL_SIZE + DB_MAX_OVERFLOW = 10 by default,
# which leaves room for migrations, the dashboard and a second instance during a deploy.
DB_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "5"))
DB_MAX_OVERFLOW = int(os.getenv("DB_MAX_OVERFLOW", "5"))
DB_POOL_TIMEOUT = float(os.getenv("DB_POOL_TIMEOUT", "5"))           # wait for a free connection
DB_CONNECT_TIMEOUT = int(os.getenv("DB_CONNECT_TIMEOUT", "5"))       # open a new connection
DB_STATEMENT_TIMEOUT_MS = int(os.getenv("DB_STATEMENT_TIMEOUT_MS", "10000"))  # any one SQL statement


def engine_options(url: str) -> dict:
    """Connection settings. Nothing waits forever on PostgreSQL: opening a connection gives up after
    DB_CONNECT_TIMEOUT s, a statement is cancelled after DB_STATEMENT_TIMEOUT_MS, TCP keepalives
    notice a dead server in about 25 s, and a request waits at most DB_POOL_TIMEOUT s for a pooled
    connection before it gets a quick 503 ("busy, try again"). pool_pre_ping drops dead connections."""
    if url.startswith("sqlite"):
        return {"connect_args": {"check_same_thread": False}, "pool_pre_ping": True}
    connect_args = {
        "connect_timeout": DB_CONNECT_TIMEOUT,
        "keepalives": 1, "keepalives_idle": 10, "keepalives_interval": 5, "keepalives_count": 3,
    }
    if DB_STATEMENT_TIMEOUT_MS > 0:
        # Sent at connection startup. Works for direct and session-mode connections; if a
        # transaction-mode pooler rejects it, set DB_STATEMENT_TIMEOUT_MS=0 and use
        # ALTER ROLE <app role> SET statement_timeout = '10s' instead.
        connect_args["options"] = f"-c statement_timeout={DB_STATEMENT_TIMEOUT_MS}"
    return {
        "connect_args": connect_args,
        "pool_pre_ping": True,
        "pool_size": DB_POOL_SIZE,
        "max_overflow": DB_MAX_OVERFLOW,
        "pool_timeout": DB_POOL_TIMEOUT,
    }


engine = create_engine(SQLALCHEMY_DATABASE_URL, **engine_options(SQLALCHEMY_DATABASE_URL))

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def get_db():
    """One session per request. The token check (auth.get_current_user) depends on this too, and
    FastAPI shares a dependency within a request, so a request holds one pooled connection, not two.
    Holding one while waiting for a second is what jammed the pool under load."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
