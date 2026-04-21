from db_runtime import get_database_runtime


def current_engine(engine: str | None = None) -> str:
    if engine:
        return str(engine).strip().lower()
    return get_database_runtime().engine


def sql_placeholders(count: int, engine: str | None = None) -> str:
    count = max(0, int(count or 0))
    token = "?" if current_engine(engine) == "sqlite" else "%s"
    return ",".join(token for _ in range(count))


def sql_in_list(column_or_values, count: int | None = None, engine: str | None = None):
    if count is None and not isinstance(column_or_values, str):
        values = tuple(column_or_values or ())
        return sql_placeholders(len(values), engine=engine), values

    column = str(column_or_values or "").strip()
    return f"{column} IN ({sql_placeholders(count or 0, engine=engine)})"


def sql_insert_or_ignore(table: str, columns: list[str] | tuple[str, ...], engine: str | None = None) -> str:
    engine = current_engine(engine)
    cols = ", ".join(str(col).strip() for col in columns if str(col).strip())
    values = sql_placeholders(len(columns), engine=engine)
    if engine == "sqlite":
        return f"INSERT OR IGNORE INTO {table}({cols}) VALUES({values})"
    return f"INSERT INTO {table}({cols}) VALUES({values}) ON CONFLICT DO NOTHING"


def sql_upsert_key_value(table: str, key_column: str, value_column: str, engine: str | None = None) -> str:
    engine = current_engine(engine)
    if engine == "sqlite":
        return (
            f"INSERT INTO {table}({key_column}, {value_column}) VALUES(?, ?) "
            f"ON CONFLICT({key_column}) DO UPDATE SET {value_column}=excluded.{value_column}"
        )
    return (
        f"INSERT INTO {table}({key_column}, {value_column}) VALUES(%s, %s) "
        f"ON CONFLICT({key_column}) DO UPDATE SET {value_column}=EXCLUDED.{value_column}"
    )


def sql_upsert(
    table: str,
    insert_columns: list[str] | tuple[str, ...],
    conflict_columns: list[str] | tuple[str, ...],
    update_columns: list[str] | tuple[str, ...] | None = None,
    engine: str | None = None,
) -> str:
    engine = current_engine(engine)
    insert_columns = [str(col).strip() for col in insert_columns if str(col).strip()]
    conflict_columns = [str(col).strip() for col in conflict_columns if str(col).strip()]
    update_columns = [str(col).strip() for col in (update_columns or insert_columns) if str(col).strip()]
    update_columns = [col for col in update_columns if col not in set(conflict_columns)]

    cols = ", ".join(insert_columns)
    values = sql_placeholders(len(insert_columns), engine=engine)
    conflicts = ", ".join(conflict_columns)
    updates = ", ".join(f"{col}=EXCLUDED.{col}" for col in update_columns)
    return f"INSERT INTO {table}({cols}) VALUES({values}) ON CONFLICT({conflicts}) DO UPDATE SET {updates}"
