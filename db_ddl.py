from db_runtime import get_database_runtime


def current_engine(engine: str | None = None) -> str:
    if engine:
        return str(engine).strip().lower()
    return str(get_database_runtime().engine or "sqlite").strip().lower() or "sqlite"


def ddl_auto_pk(engine: str | None = None) -> str:
    return "INTEGER PRIMARY KEY AUTOINCREMENT" if current_engine(engine) == "sqlite" else "BIGSERIAL PRIMARY KEY"


__all__ = [
    "ddl_auto_pk",
]
