import argparse
import os
import sqlite3
from dataclasses import dataclass

CRASH_PVP_TABLES = (
    "crash_user_settings",
    "crash_round_events",
    "crash_round_history",
    "pvp_rounds",
    "pvp_entries",
    "pvp_fee_ledger",
)


def _connect_postgres(url: str):
    try:
        import psycopg  # type: ignore

        return "psycopg", psycopg.connect(url)
    except Exception:
        import psycopg2  # type: ignore

        return "psycopg2", psycopg2.connect(url)


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


@dataclass
class TablePlan:
    name: str
    sqlite_columns: list[str]
    postgres_columns: list[str]
    row_count: int


def _sqlite_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        """
        SELECT name
        FROM sqlite_master
        WHERE type='table'
          AND name NOT LIKE 'sqlite_%'
        ORDER BY name
        """
    ).fetchall()
    return [str(row[0]) for row in rows]


def _normalize_table_names(raw_tables: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for chunk in str(raw_tables or "").split(","):
        table = str(chunk or "").strip()
        if not table or table in seen:
            continue
        seen.add(table)
        out.append(table)
    return out


def _resolve_tables(sqlite_conn: sqlite3.Connection, *, profile: str = "", table_names: str = "") -> list[str]:
    available = _sqlite_tables(sqlite_conn)
    available_set = set(available)
    selected: list[str] = []

    if str(profile or "").strip():
        profile_key = str(profile).strip().lower()
        if profile_key in {"crash_pvp", "crash-pvp", "pvp_crash", "pvp-crash"}:
            selected.extend([name for name in CRASH_PVP_TABLES if name in available_set])
        else:
            raise RuntimeError(f"Unknown profile: {profile}")

    if str(table_names or "").strip():
        selected.extend(_normalize_table_names(table_names))

    if not selected:
        return available

    deduped: list[str] = []
    seen: set[str] = set()
    for table in selected:
        if table in seen:
            continue
        if table not in available_set:
            raise RuntimeError(f"Table is missing in SQLite source: {table}")
        seen.add(table)
        deduped.append(table)
    return deduped


def _sqlite_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = conn.execute(f"PRAGMA table_info({_quote_ident(table)})").fetchall()
    return [str(row[1]) for row in rows]


def _postgres_columns(cur, table: str) -> list[str]:
    cur.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema='public' AND table_name=%s
        ORDER BY ordinal_position
        """,
        (table,),
    )
    rows = cur.fetchall()
    return [str(row[0]) for row in rows]


def _build_plan(sqlite_conn: sqlite3.Connection, pg_cur, tables: list[str]) -> list[TablePlan]:
    plan: list[TablePlan] = []
    for table in tables:
        sqlite_columns = _sqlite_columns(sqlite_conn, table)
        pg_columns = _postgres_columns(pg_cur, table)
        if not pg_columns:
            raise RuntimeError(f"Target PostgreSQL table is missing: {table}")
        missing_in_pg = [column for column in sqlite_columns if column not in pg_columns]
        if missing_in_pg:
            raise RuntimeError(
                f"PostgreSQL table {table} is missing columns from SQLite: {', '.join(missing_in_pg)}"
            )
        row_count = int(
            sqlite_conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(table)}").fetchone()[0] or 0
        )
        plan.append(
            TablePlan(
                name=table,
                sqlite_columns=sqlite_columns,
                postgres_columns=pg_columns,
                row_count=row_count,
            )
        )
    return plan


def _reset_sequence(pg_cur, table: str):
    if table == "app_meta":
        return
    pg_cur.execute(
        "SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name=%s AND column_name='id'",
        (table,),
    )
    if not pg_cur.fetchone():
        return
    pg_cur.execute("SELECT pg_get_serial_sequence(%s, 'id')", (table,))
    row = pg_cur.fetchone()
    sequence_name = row[0] if row else None
    if not sequence_name:
        return
    pg_cur.execute(f"SELECT COALESCE(MAX(id), 0) FROM {_quote_ident(table)}")
    max_id = int((pg_cur.fetchone() or [0])[0] or 0)
    if max_id > 0:
        pg_cur.execute("SELECT setval(%s, %s, true)", (sequence_name, max_id))
    else:
        pg_cur.execute("SELECT setval(%s, 1, false)", (sequence_name,))


def _migrate(sqlite_conn: sqlite3.Connection, pg_conn, pg_cur, plan: list[TablePlan]):
    for table in reversed([item.name for item in plan]):
        pg_cur.execute(f"TRUNCATE TABLE {_quote_ident(table)} RESTART IDENTITY")

    sqlite_conn.row_factory = sqlite3.Row
    for item in plan:
        if item.row_count <= 0:
            continue
        column_list = ", ".join(_quote_ident(column) for column in item.sqlite_columns)
        placeholders = ", ".join(["%s"] * len(item.sqlite_columns))
        insert_sql = f"INSERT INTO {_quote_ident(item.name)} ({column_list}) VALUES ({placeholders})"
        select_sql = f"SELECT {column_list} FROM {_quote_ident(item.name)}"
        rows = sqlite_conn.execute(select_sql).fetchall()
        payload = [tuple(row[column] for column in item.sqlite_columns) for row in rows]
        try:
            pg_cur.executemany(insert_sql, payload)
            _reset_sequence(pg_cur, item.name)
        except Exception as exc:
            raise RuntimeError(
                f"Failed while migrating table {item.name} ({item.row_count} rows): {exc}"
            ) from exc

    pg_conn.commit()


def main():
    parser = argparse.ArgumentParser(description="Migrate data from SQLite to PostgreSQL.")
    parser.add_argument("--sqlite-path", default="database.db", help="Path to the SQLite database file.")
    parser.add_argument(
        "--postgres-url",
        default=str(os.getenv("DATABASE_URL") or "").strip(),
        help="PostgreSQL connection URL. Defaults to DATABASE_URL.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually perform the migration. Without this flag, the script only prints the plan.",
    )
    parser.add_argument(
        "--profile",
        default="",
        help="Optional preset table group. Supported: crash_pvp.",
    )
    parser.add_argument(
        "--tables",
        default="",
        help="Optional comma-separated explicit table names to migrate.",
    )
    args = parser.parse_args()

    if not args.postgres_url:
        raise SystemExit("DATABASE_URL or --postgres-url is required")

    sqlite_conn = sqlite3.connect(args.sqlite_path)
    driver_name, pg_conn = _connect_postgres(args.postgres_url)
    pg_conn.autocommit = False
    pg_cur = pg_conn.cursor()

    try:
        tables = _resolve_tables(sqlite_conn, profile=args.profile, table_names=args.tables)
        plan = _build_plan(sqlite_conn, pg_cur, tables)

        print(f"sqlite_path={args.sqlite_path}")
        print(f"postgres_driver={driver_name}")
        print(f"profile={args.profile or 'all'}")
        print(f"tables_mode={'filtered' if (args.profile or args.tables) else 'full'}")
        print(f"tables={len(plan)}")
        for item in plan:
            print(f"{item.name}: {item.row_count}")

        if not args.apply:
            print("dry_run=true")
            return

        _migrate(sqlite_conn, pg_conn, pg_cur, plan)
        print("applied=true")
    finally:
        try:
            pg_cur.close()
        except Exception:
            pass
        try:
            pg_conn.close()
        except Exception:
            pass
        sqlite_conn.close()


if __name__ == "__main__":
    main()
