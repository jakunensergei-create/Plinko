import os
import threading
import time
from collections import deque


class PostgresRow(dict):
    def __init__(self, payload):
        payload = dict(payload or {})
        super().__init__(payload)
        self._keys = list(payload.keys())
        self._values = [payload[key] for key in self._keys]

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


def _translate_qmark_sql(sql: str) -> str:
    text = str(sql or "")
    if "?" not in text:
        return text

    result = []
    i = 0
    length = len(text)
    in_single = False
    in_double = False

    while i < length:
        ch = text[i]

        if ch == "'" and not in_double:
            result.append(ch)
            if in_single and i + 1 < length and text[i + 1] == "'":
                result.append(text[i + 1])
                i += 2
                continue
            in_single = not in_single
            i += 1
            continue

        if ch == '"' and not in_single:
            result.append(ch)
            in_double = not in_double
            i += 1
            continue

        if ch == "?" and not in_single and not in_double:
            result.append("%s")
            i += 1
            continue

        result.append(ch)
        i += 1

    return "".join(result)


class PostgresCursorAdapter:
    def __init__(self, raw_cursor):
        self._raw = raw_cursor

    @property
    def rowcount(self):
        return int(getattr(self._raw, "rowcount", -1))

    @property
    def lastrowid(self):
        value = getattr(self._raw, "lastrowid", None)
        if value is not None:
            return value
        return 0

    def _normalize_row(self, row):
        if row is None:
            return None
        if isinstance(row, PostgresRow):
            return row
        if isinstance(row, dict):
            return PostgresRow(row)
        return row

    def execute(self, sql, parameters=()):
        self._raw.execute(_translate_qmark_sql(sql), parameters)
        return self

    def executemany(self, sql, seq_of_parameters):
        self._raw.executemany(_translate_qmark_sql(sql), seq_of_parameters)
        return self

    def fetchone(self):
        return self._normalize_row(self._raw.fetchone())

    def fetchall(self):
        return [self._normalize_row(row) for row in self._raw.fetchall()]

    def fetchmany(self, size=None):
        if size is None:
            rows = self._raw.fetchmany()
        else:
            rows = self._raw.fetchmany(size)
        return [self._normalize_row(row) for row in rows]

    def close(self):
        return self._raw.close()

    def __iter__(self):
        while True:
            row = self.fetchone()
            if row is None:
                break
            yield row


class PostgresConnectionAdapter:
    def __init__(self, raw_connection):
        self._raw = raw_connection

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()
        return False

    @property
    def autocommit(self):
        return bool(getattr(self._raw, "autocommit", False))

    @autocommit.setter
    def autocommit(self, value):
        self._raw.autocommit = bool(value)

    def cursor(self, *args, **kwargs):
        return PostgresCursorAdapter(self._raw.cursor(*args, **kwargs))

    def execute(self, sql, parameters=()):
        cur = self.cursor()
        return cur.execute(sql, parameters)

    def executemany(self, sql, seq_of_parameters):
        cur = self.cursor()
        return cur.executemany(sql, seq_of_parameters)

    def commit(self):
        return self._raw.commit()

    def rollback(self):
        return self._raw.rollback()

    def close(self):
        return self._raw.close()


class PooledPostgresConnectionAdapter(PostgresConnectionAdapter):
    def __init__(self, raw_connection, pool):
        super().__init__(raw_connection)
        self._pool = pool
        self._released = False

    def close(self):
        if self._released:
            return None
        self._released = True
        raw = self._raw
        self._raw = None
        return self._pool.release(raw)


def _is_pool_enabled() -> bool:
    return str(os.getenv("POSTGRES_POOL_ENABLED", "1") or "1").strip().lower() in {"1", "true", "yes", "on"}


def _pool_max_size() -> int:
    try:
        return max(1, int(float(os.getenv("POSTGRES_POOL_MAX_SIZE", "20") or 20)))
    except Exception:
        return 20


def _pool_max_age_seconds() -> float:
    try:
        return max(30.0, float(os.getenv("POSTGRES_POOL_MAX_AGE_SECONDS", "300") or 300))
    except Exception:
        return 300.0


def _pool_max_pools() -> int:
    try:
        return max(1, int(float(os.getenv("POSTGRES_POOL_MAX_POOLS", "8") or 8)))
    except Exception:
        return 8


def _pool_validate_on_acquire() -> bool:
    return str(os.getenv("POSTGRES_POOL_VALIDATE_ON_ACQUIRE", "1") or "1").strip().lower() in {"1", "true", "yes", "on"}


def _set_autocommit(raw_connection, value: bool):
    try:
        raw_connection.autocommit = bool(value)
    except Exception:
        pass


def _safe_close(raw_connection):
    if raw_connection is None:
        return
    try:
        raw_connection.close()
    except Exception:
        pass


def _safe_rollback(raw_connection):
    if raw_connection is None:
        return True
    try:
        raw_connection.rollback()
        return True
    except Exception:
        return False


def _is_raw_connection_open(raw_connection) -> bool:
    if raw_connection is None:
        return False
    try:
        closed = getattr(raw_connection, "closed", False)
        if isinstance(closed, bool):
            return not closed
        return int(closed) == 0
    except Exception:
        return False


def _open_raw_connection(driver, url: str, *, autocommit: bool):
    if driver["name"] == "psycopg":
        module = driver["module"]
        return module.connect(url, autocommit=bool(autocommit), row_factory=driver["dict_row"])

    module = driver["module"]
    conn = module.connect(url, cursor_factory=driver["dict_cursor"])
    conn.autocommit = bool(autocommit)
    return conn


def _is_raw_connection_usable(raw_connection) -> bool:
    if not _is_raw_connection_open(raw_connection):
        return False
    try:
        cur = raw_connection.cursor()
        try:
            cur.execute("SELECT 1")
            _ = cur.fetchone()
            return True
        finally:
            try:
                cur.close()
            except Exception:
                pass
    except Exception:
        return False


class _PostgresConnectionPool:
    def __init__(self, *, driver, url: str, autocommit: bool, max_size: int):
        self._driver = driver
        self._url = str(url or "").strip()
        self._autocommit = bool(autocommit)
        self._max_size = max(1, int(max_size))
        self._max_age_seconds = _pool_max_age_seconds()
        self._validate_on_acquire = _pool_validate_on_acquire()
        self._lock = threading.Lock()
        self._available = deque()

    def acquire(self):
        while True:
            raw_connection = None
            released_at = 0.0
            with self._lock:
                if self._available:
                    raw_connection, released_at = self._available.popleft()
            if raw_connection is None:
                break
            if (time.time() - float(released_at or 0.0)) > self._max_age_seconds:
                _safe_close(raw_connection)
                continue
            if _is_raw_connection_open(raw_connection):
                _set_autocommit(raw_connection, self._autocommit)
                if self._validate_on_acquire and not _is_raw_connection_usable(raw_connection):
                    _safe_close(raw_connection)
                    continue
                return raw_connection
            _safe_close(raw_connection)

        return _open_raw_connection(self._driver, self._url, autocommit=self._autocommit)

    def release(self, raw_connection):
        if not _is_raw_connection_open(raw_connection):
            _safe_close(raw_connection)
            return
        if not _safe_rollback(raw_connection):
            _safe_close(raw_connection)
            return
        _set_autocommit(raw_connection, self._autocommit)
        with self._lock:
            if len(self._available) >= self._max_size:
                _safe_close(raw_connection)
                return
            self._available.append((raw_connection, time.time()))

    def close_idle(self):
        to_close = []
        with self._lock:
            while self._available:
                raw_connection, _released_at = self._available.popleft()
                to_close.append(raw_connection)
        for raw_connection in to_close:
            _safe_close(raw_connection)


_PG_POOLS_LOCK = threading.Lock()
_PG_POOLS = {}


def _get_pool(*, driver, url: str, autocommit: bool):
    key = (str(driver.get("name") or ""), str(url or "").strip(), bool(autocommit))
    with _PG_POOLS_LOCK:
        pool = _PG_POOLS.get(key)
        if pool is None:
            pool = _PostgresConnectionPool(
                driver=driver,
                url=url,
                autocommit=autocommit,
                max_size=_pool_max_size(),
            )
            _PG_POOLS[key] = pool
            max_pools = _pool_max_pools()
            while len(_PG_POOLS) > max_pools:
                oldest_key = next((candidate for candidate in _PG_POOLS.keys() if candidate != key), None)
                if oldest_key is None:
                    break
                removed_pool = _PG_POOLS.pop(oldest_key, None)
                if removed_pool is not None:
                    try:
                        removed_pool.close_idle()
                    except Exception:
                        pass
        return pool


def _load_postgres_driver():
    try:
        import psycopg  # type: ignore
        from psycopg.rows import dict_row  # type: ignore

        return {
            "name": "psycopg",
            "module": psycopg,
            "dict_row": dict_row,
        }
    except Exception:
        pass

    try:
        import psycopg2  # type: ignore
        from psycopg2.extras import RealDictCursor  # type: ignore

        return {
            "name": "psycopg2",
            "module": psycopg2,
            "dict_cursor": RealDictCursor,
        }
    except Exception:
        return None


def postgres_driver_name() -> str:
    driver = _load_postgres_driver()
    return str((driver or {}).get("name") or "")


def postgres_driver_available() -> bool:
    return bool(_load_postgres_driver())


def connect_postgresql(url: str, *, autocommit: bool = True):
    url = str(url or "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is required for PostgreSQL runtime")

    driver = _load_postgres_driver()
    if not driver:
        raise RuntimeError(
            "PostgreSQL driver is not installed. Install 'psycopg' or 'psycopg2' before enabling DATABASE_ENGINE=postgresql."
        )

    if _is_pool_enabled():
        pool = _get_pool(driver=driver, url=url, autocommit=bool(autocommit))
        conn = pool.acquire()
        return PooledPostgresConnectionAdapter(conn, pool)

    conn = _open_raw_connection(driver, url, autocommit=bool(autocommit))
    return PostgresConnectionAdapter(conn)


__all__ = [
    "PostgresConnectionAdapter",
    "PostgresCursorAdapter",
    "PostgresRow",
    "connect_postgresql",
    "postgres_driver_available",
    "postgres_driver_name",
]
