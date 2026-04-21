from contextlib import contextmanager
from db_runtime import get_database_runtime


@contextmanager
def immediate_transaction(conn):
    cur = conn.cursor()
    runtime = get_database_runtime()
    begin_sql = "BEGIN IMMEDIATE" if str(runtime.engine or "sqlite").strip().lower() == "sqlite" else "BEGIN"
    cur.execute(begin_sql)
    try:
        yield cur
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()
