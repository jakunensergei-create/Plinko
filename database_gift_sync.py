import time
from contextlib import closing

from config import GIFT_BANK_USERNAME

from db_sql import sql_upsert
from db_tx import immediate_transaction


class _DbProxy:
    def __getattr__(self, name):
        import database as database_module
        return getattr(database_module, name)


_db = _DbProxy()


def get_gift_price_cache(gift_key):
    gift_key = str(gift_key or "").strip().lower()
    if not gift_key:
        return None
    with closing(_db.connect()) as conn:
        row = conn.execute(
            "SELECT gift_key, gift_name, fragment_slug, fragment_url, stars_value, ton_value, source, raw_payload, updated_at FROM gift_price_cache WHERE gift_key=?",
            (gift_key,),
        ).fetchone()
        return dict(row) if row else None


def upsert_gift_price_cache(gift_key, gift_name, stars_value=0, ton_value=0.0, source="unknown", fragment_slug="", fragment_url="", raw_payload=""):
    gift_key = str(gift_key or "").strip().lower()
    if not gift_key:
        return False
    now = int(time.time())
    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            _db._ensure_gift_withdrawals_schema(cur)
            cur.execute(
                sql_upsert(
                    "gift_price_cache",
                    (
                        "gift_key",
                        "gift_name",
                        "fragment_slug",
                        "fragment_url",
                        "stars_value",
                        "ton_value",
                        "source",
                        "raw_payload",
                        "updated_at",
                    ),
                    ("gift_key",),
                    (
                        "gift_name",
                        "fragment_slug",
                        "fragment_url",
                        "stars_value",
                        "ton_value",
                        "source",
                        "raw_payload",
                        "updated_at",
                    ),
                ),
                (
                    gift_key,
                    str(gift_name or gift_key),
                    str(fragment_slug or ""),
                    str(fragment_url or ""),
                    int(stars_value or 0),
                    float(ton_value or 0.0),
                    str(source or "unknown"),
                    str(raw_payload or ""),
                    now,
                ),
            )
            return True


def add_auto_gift_event(event_key, user_id, gift_code, gift_name, qty=1, stars_value=0, source_bot=GIFT_BANK_USERNAME, sender_peer="", fragment_url="", fragment_slug="", event_payload="", gift_id=""):
    user_id = _db.ensure_user(user_id)
    event_key = str(event_key or "").strip()
    if not event_key:
        raise ValueError("event_key_required")
    gift_code = str(gift_code or "").strip() or _db._gift_code_from_name(gift_name)
    gift_name = str(gift_name or "").strip() or gift_code
    qty = max(1, int(qty or 1))
    stars_value = max(0, int(stars_value or 0))
    now = int(time.time())

    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            _db._ensure_gift_withdrawals_schema(cur)
            existing = cur.execute("SELECT id FROM gift_sync_events WHERE event_key=?", (event_key,)).fetchone()
            if existing:
                return {"status": "duplicate", "event_id": int(existing["id"])}

            row = cur.execute(
                "SELECT id, qty, stars_value, gift_name FROM gift_inventory WHERE user_id=? AND gift_code=?",
                (user_id, gift_code),
            ).fetchone()
            if row:
                new_qty = int(row["qty"]) + qty
                if _db._has_column(cur, "gift_inventory", "title"):
                    cur.execute(
                        "UPDATE gift_inventory SET qty=?, gift_name=?, title=?, stars_value=?, updated_at=? WHERE id=?",
                        (new_qty, gift_name or row["gift_name"], _db._legacy_gift_title(gift_name, gift_code), row["stars_value"], now, row["id"]),
                    )
                else:
                    cur.execute(
                        "UPDATE gift_inventory SET qty=?, gift_name=?, stars_value=?, updated_at=? WHERE id=?",
                        (new_qty, gift_name or row["gift_name"], row["stars_value"], now, row["id"]),
                    )
            else:
                _db._insert_gift_inventory_row(cur, user_id, gift_code, gift_name, qty, stars_value, now, gift_id=gift_id)

            cur.execute(
                """INSERT INTO gift_sync_events(event_key, user_id, sender_peer, gift_code, gift_name, qty, stars_value, source_bot, fragment_url, fragment_slug, event_payload, status, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    event_key,
                    user_id,
                    str(sender_peer or ""),
                    gift_code,
                    gift_name,
                    qty,
                    stars_value,
                    str(source_bot or GIFT_BANK_USERNAME),
                    str(fragment_url or ""),
                    str(fragment_slug or ""),
                    str(event_payload or ""),
                    "credited",
                    now,
                ),
            )
            event_id = int(getattr(cur, "lastrowid", 0) or 0)
            if event_id <= 0:
                row = cur.execute(
                    "SELECT id FROM gift_sync_events WHERE event_key=?",
                    (event_key,),
                ).fetchone()
                event_id = int((row["id"] if row else 0) or 0)
            cur.execute(
                "INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)",
                (
                    int(user_id),
                    "gift_auto_credit",
                    0,
                    "done",
                    f"gift_name={gift_name};gift_code={gift_code};qty={qty};stars_value={stars_value};event_key={event_key};fragment_slug={fragment_slug}",
                    now,
                ),
            )
            return {"status": "credited", "event_id": event_id}


def get_recent_gift_sync_events(user_id=None, limit=20):
    limit = max(1, int(limit or 20))
    with closing(_db.connect()) as conn:
        if user_id is None:
            rows = conn.execute(
                "SELECT id, event_key, user_id, sender_peer, gift_code, gift_name, qty, stars_value, source_bot, fragment_url, fragment_slug, status, created_at FROM gift_sync_events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, event_key, user_id, sender_peer, gift_code, gift_name, qty, stars_value, source_bot, fragment_url, fragment_slug, status, created_at FROM gift_sync_events WHERE user_id=? ORDER BY id DESC LIMIT ?",
                (_db.ensure_user(user_id), limit),
            ).fetchall()
        return [dict(row) for row in rows]


__all__ = [
    "add_auto_gift_event",
    "get_gift_price_cache",
    "get_recent_gift_sync_events",
    "upsert_gift_price_cache",
]
