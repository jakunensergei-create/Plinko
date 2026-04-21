from db_runtime import get_database_runtime


def _current_engine() -> str:
    return str(get_database_runtime().engine or "sqlite").strip().lower() or "sqlite"


def table_exists(cur, table_name: str) -> bool:
    table_name = str(table_name or "").strip()
    if not table_name:
        return False

    engine = _current_engine()
    if engine == "sqlite":
        row = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
            (table_name,),
        ).fetchone()
        return bool(row)

    row = cur.execute(
        """
        SELECT 1
        FROM information_schema.tables
        WHERE table_schema = current_schema()
          AND table_name = %s
        LIMIT 1
        """,
        (table_name,),
    ).fetchone()
    return bool(row)


def index_exists(cur, index_name: str) -> bool:
    index_name = str(index_name or "").strip()
    if not index_name:
        return False

    engine = _current_engine()
    if engine == "sqlite":
        row = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=? LIMIT 1",
            (index_name,),
        ).fetchone()
        return bool(row)

    row = cur.execute(
        """
        SELECT 1
        FROM pg_indexes
        WHERE schemaname = current_schema()
          AND indexname = %s
        LIMIT 1
        """,
        (index_name,),
    ).fetchone()
    return bool(row)


def table_columns(cur, table_name: str):
    table_name = str(table_name or "").strip()
    if not table_name:
        return []

    engine = _current_engine()
    if engine == "sqlite":
        return cur.execute(f"PRAGMA table_info({table_name})").fetchall()

    rows = cur.execute(
        """
        SELECT
            ordinal_position,
            column_name,
            data_type,
            CASE WHEN is_nullable = 'NO' THEN 1 ELSE 0 END AS notnull,
            column_default,
            0 AS pk
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = %s
        ORDER BY ordinal_position ASC
        """,
        (table_name,),
    ).fetchall()

    normalized = []
    for index, row in enumerate(rows):
        if isinstance(row, dict):
            ordinal = int(row.get("ordinal_position") or index)
            name = str(row.get("column_name") or "")
            data_type = str(row.get("data_type") or "")
            notnull = int(row.get("notnull") or 0)
            default_value = row.get("column_default")
            pk = int(row.get("pk") or 0)
        else:
            ordinal = int(row[0] or index)
            name = str(row[1] or "")
            data_type = str(row[2] or "")
            notnull = int(row[3] or 0)
            default_value = row[4]
            pk = int(row[5] or 0)
        normalized.append((ordinal, name, data_type, notnull, default_value, pk))
    return normalized


def has_column(cur, table_name: str, column_name: str) -> bool:
    target = str(column_name or "").strip()
    if not target:
        return False
    return any(str(row[1] or "") == target for row in table_columns(cur, table_name))


def column_is_not_null(cur, table_name: str, column_name: str) -> bool:
    target = str(column_name or "").strip()
    if not target:
        return False
    for row in table_columns(cur, table_name):
        if str(row[1] or "") == target:
            return bool(row[3])
    return False


__all__ = [
    "column_is_not_null",
    "has_column",
    "index_exists",
    "table_columns",
    "table_exists",
]
