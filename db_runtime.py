import sqlite3
from dataclasses import dataclass

from config import (
    DATABASE_ENGINE,
    DATABASE_URL,
    SQLITE_BUSY_TIMEOUT_MS,
    SQLITE_DB_PATH,
    SQLITE_TIMEOUT_SECONDS,
)
from db_postgres import connect_postgresql, postgres_driver_available, postgres_driver_name


@dataclass(frozen=True)
class DatabaseRuntime:
    engine: str
    url: str
    sqlite_path: str
    sqlite_timeout_seconds: float
    sqlite_busy_timeout_ms: int


def get_database_runtime() -> DatabaseRuntime:
    return DatabaseRuntime(
        engine=str(DATABASE_ENGINE or "sqlite").strip().lower() or "sqlite",
        url=str(DATABASE_URL or "").strip(),
        sqlite_path=str(SQLITE_DB_PATH or "").strip(),
        sqlite_timeout_seconds=max(1.0, float(SQLITE_TIMEOUT_SECONDS or 60)),
        sqlite_busy_timeout_ms=max(1000, int(SQLITE_BUSY_TIMEOUT_MS or 120000)),
    )


def is_sqlite_runtime(runtime: DatabaseRuntime | None = None) -> bool:
    runtime = runtime or get_database_runtime()
    return runtime.engine == "sqlite"


def ensure_supported_runtime(runtime: DatabaseRuntime | None = None) -> DatabaseRuntime:
    runtime = runtime or get_database_runtime()
    if runtime.engine not in {"sqlite", "postgresql"}:
        raise RuntimeError(f"Unsupported DATABASE_ENGINE: {runtime.engine}")
    return runtime


def connect_sqlite_runtime(factory, row_factory=sqlite3.Row):
    runtime = ensure_supported_runtime()
    if runtime.engine != "sqlite":
        raise RuntimeError(
            "DATABASE_ENGINE is configured as "
            f"'{runtime.engine}', but the current runtime still uses SQLite. "
            "Complete the PostgreSQL migration before switching the engine."
        )

    conn = sqlite3.connect(
        runtime.sqlite_path,
        check_same_thread=False,
        timeout=runtime.sqlite_timeout_seconds,
        isolation_level=None,
        factory=factory,
    )
    conn.row_factory = row_factory
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute(f"PRAGMA busy_timeout = {runtime.sqlite_busy_timeout_ms}")
    return conn


def connect_postgresql_runtime():
    runtime = ensure_supported_runtime()
    if runtime.engine != "postgresql":
        raise RuntimeError(
            "DATABASE_ENGINE is configured as "
            f"'{runtime.engine}', but PostgreSQL runtime was requested."
        )
    if not runtime.url:
        raise RuntimeError("DATABASE_URL is required when DATABASE_ENGINE=postgresql")
    return connect_postgresql(runtime.url, autocommit=True)


def configured_runtime_driver_status() -> dict:
    runtime = ensure_supported_runtime()
    if runtime.engine == "sqlite":
        return {
            "engine": "sqlite",
            "ready": True,
            "driver": "sqlite3",
        }
    return {
        "engine": "postgresql",
        "ready": bool(runtime.url) and postgres_driver_available(),
        "driver": postgres_driver_name(),
        "has_url": bool(runtime.url),
    }
