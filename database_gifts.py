import json
import re
import time
import uuid
from contextlib import closing

from config import GIFT_BANK_USERNAME
from nft_market import (
    build_proxy_image_url as _build_proxy_image_url,
    _is_low_confidence_gift_image_url,
    extract_image_from_raw_payload as _extract_payload_image_url,
)

from db_sql import sql_placeholders
from db_runtime import get_database_runtime
from db_tx import immediate_transaction


class _DbProxy:
    def __getattr__(self, name):
        import database as database_module
        return getattr(database_module, name)


_db = _DbProxy()


def _is_postgresql_runtime():
    return str(get_database_runtime().engine or "sqlite").strip().lower() == "postgresql"


def _invalidate_user_caches(user_id):
    try:
        from database_users import _invalidate_user_caches as invalidate
    except Exception:
        return
    invalidate(user_id)


def _resolve_cached_market_image_url(gift_code="", gift_name=""):
    try:
        from fragment_prices import build_fragment_slug_candidates, get_gift_price_cache
    except Exception:
        return ""
    for cache_key in build_fragment_slug_candidates(gift_name, gift_code):
        cached = get_gift_price_cache(cache_key) or {}
        image = _extract_payload_image_url((cached or {}).get("raw_payload") or "")
        if image and not _is_low_confidence_gift_image_url(image):
            return image
    return ""


def _resolve_store_image_url(conn, user_id, gift_code, gift_name=""):
    if not user_id or not str(gift_code or "").strip():
        return ""
    proxy_url = _build_proxy_image_url(gift_code, gift_name)
    try:
        cur = conn.cursor()
        if not _db._table_exists(cur, "nft_store_items"):
            return proxy_url
        row = conn.execute(
            """
            SELECT image_url, event_payload_raw
            FROM nft_store_items
            WHERE buyer_user_id=? AND gift_code=? AND status='sold'
            ORDER BY sold_at DESC, id DESC
            LIMIT 1
            """,
            (int(user_id), str(gift_code or "").strip()),
        ).fetchone()
        if not row:
            return ""
        direct_url = str(row["image_url"] or "").strip()
        if direct_url and not _is_low_confidence_gift_image_url(direct_url):
            return direct_url
        payload_url = _extract_payload_image_url(str(row["event_payload_raw"] or ""))
        if payload_url and not _is_low_confidence_gift_image_url(payload_url):
            return payload_url
    except Exception:
        return proxy_url
    return proxy_url


def create_gift_request(user_id, gift_name, qty=1, stars_value=0, source_bot=GIFT_BANK_USERNAME):
    user_id = _db.ensure_user(user_id)
    gift_name = str(gift_name or "").strip()
    if not gift_name:
        raise ValueError("gift_name_required")

    qty = max(1, int(qty or 1))
    stars_value = max(0, int(stars_value or 0))
    now = int(time.time())
    gift_code = _db._gift_code_from_name(gift_name)

    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            cur.execute(
                """INSERT INTO gift_requests(user_id, gift_code, gift_name, qty, stars_value, source_bot, status, created_at)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (user_id, gift_code, gift_name, qty, stars_value, str(source_bot or GIFT_BANK_USERNAME), "pending", now),
            )
            return cur.lastrowid


def get_gift_requests(user_id, limit=20):
    user_id = _db.ensure_user(user_id)
    with closing(_db.connect()) as conn:
        cur = conn.cursor()
        _db._ensure_gift_withdrawals_schema(cur)
        rows = conn.execute(
            """SELECT id, gift_code, gift_name, qty, stars_value, source_bot, status, created_at, processed_at, note
               FROM gift_requests WHERE user_id=? ORDER BY id DESC LIMIT ?""",
            (user_id, int(limit)),
        ).fetchall()
        return [dict(row) for row in rows]


def get_pending_gift_requests(limit=50):
    with closing(_db.connect()) as conn:
        cur = conn.cursor()
        _db._ensure_gift_withdrawals_schema(cur)
        rows = conn.execute(
            """SELECT id, user_id, gift_code, gift_name, qty, stars_value, source_bot, status, created_at, note
               FROM gift_requests WHERE status='pending' ORDER BY id ASC LIMIT ?""",
            (int(limit),),
        ).fetchall()
        return [dict(row) for row in rows]


def get_active_gift_withdrawals_map(user_id):
    user_id = _db.ensure_user(user_id)
    now = int(time.time())
    with closing(_db.connect()) as conn:
        cur = conn.cursor()
        _db._ensure_gift_withdrawals_schema(cur)
        rows = conn.execute(
            """SELECT gift_code, gift_name, qty, status, created_at, retry_after_ts, retry_after_seconds, user_message
               FROM gift_withdrawals
               WHERE user_id=? AND status IN ('pending','processing','waiting_transfer')
               ORDER BY id DESC""",
            (user_id,),
        ).fetchall()
        result = {}
        for row in rows:
            item = dict(row)
            gift_code = str(item.get("gift_code") or "").strip()
            if not gift_code:
                continue
            retry_after_ts = int(item.get("retry_after_ts") or 0)
            retry_after_seconds = int(item.get("retry_after_seconds") or 0)
            eta_seconds = max(0, retry_after_ts - now) if retry_after_ts > 0 else max(0, retry_after_seconds)
            bucket = result.setdefault(
                gift_code,
                {
                    "gift_code": gift_code,
                    "gift_name": str(item.get("gift_name") or ""),
                    "qty": 0,
                    "status": str(item.get("status") or "pending"),
                    "created_at": int(item.get("created_at") or 0),
                    "retry_after_ts": retry_after_ts,
                    "retry_after_seconds": retry_after_seconds,
                    "eta_seconds": eta_seconds,
                    "user_message": str(item.get("user_message") or ""),
                },
            )
            bucket["qty"] += max(0, int(item.get("qty") or 0))
            status = str(item.get("status") or "")
            if status == "waiting_transfer" or bucket.get("status") != "waiting_transfer":
                bucket["status"] = status or bucket.get("status") or "pending"
                bucket["retry_after_ts"] = retry_after_ts
                bucket["retry_after_seconds"] = retry_after_seconds
                bucket["eta_seconds"] = eta_seconds
                if str(item.get("user_message") or "").strip():
                    bucket["user_message"] = str(item.get("user_message") or "")
        return result


def get_gift_inventory(user_id):
    user_id = _db.ensure_user(user_id)
    with closing(_db.connect()) as conn:
        cur = conn.cursor()
        _db._ensure_gift_withdrawals_schema(cur)
        rows = conn.execute(
            """SELECT gift_code, gift_name, qty, stars_value, updated_at
               FROM gift_inventory WHERE user_id=? AND qty>0 ORDER BY updated_at DESC, id DESC""",
            (user_id,),
        ).fetchall()
        active_withdrawals = get_active_gift_withdrawals_map(user_id)
        items = []
        for row in rows:
            item = dict(row)
            gift_code = str(item.get("gift_code") or "").strip()
            blocked = active_withdrawals.get(gift_code) or {}
            visible_qty = max(0, int(item.get("qty") or 0) - int(blocked.get("qty") or 0))
            if visible_qty <= 0:
                continue
            item["qty"] = visible_qty
            if blocked:
                item["blocked_qty"] = int(blocked.get("qty") or 0)

            preview_local_url = ""
            event_payload_raw = ""
            if gift_code:
                payload_row = conn.execute(
                    """SELECT event_payload
                       FROM gift_sync_events
                       WHERE user_id=? AND gift_code=?
                       ORDER BY id DESC LIMIT 1""",
                    (user_id, gift_code),
                ).fetchone()
                if payload_row:
                    event_payload_raw = str(payload_row["event_payload"] or "")
            if event_payload_raw:
                item["event_payload_raw"] = event_payload_raw
                preview_local_url = _extract_payload_image_url(event_payload_raw)
                if _is_low_confidence_gift_image_url(preview_local_url):
                    preview_local_url = ""
            if not preview_local_url:
                preview_local_url = _resolve_store_image_url(conn, user_id, item.get("gift_code"), item.get("gift_name"))
            if not preview_local_url:
                preview_local_url = _resolve_cached_market_image_url(item.get("gift_code"), item.get("gift_name"))
            if not preview_local_url:
                preview_local_url = _build_proxy_image_url(item.get("gift_code"), item.get("gift_name"))
            if preview_local_url:
                item["preview_local_url"] = preview_local_url
                item["gift_image_url"] = preview_local_url
                item["image_url"] = preview_local_url

            _base_code, gift_number = _db._split_exact_gift_code(item.get("gift_code"))
            display_name = str(item.get("gift_name") or "").strip()
            if gift_number > 0 and display_name and not re.search(rf"(?:#|в„–)\s*{gift_number}\b", display_name):
                display_name = f"{display_name} #{gift_number}"
            item["gift_number"] = gift_number
            if gift_number > 0 and display_name and not re.search(rf"(?:#|№)\s*{gift_number}\b", display_name):
                display_name = f"{display_name} #{gift_number}"
            item["display_name"] = display_name or item.get("gift_name") or item.get("gift_code")
            items.append(item)
        return items


def update_gift_inventory(user_id, gift_code, gift_name, qty_delta, stars_value=0, gift_id=""):
    user_id = _db.ensure_user(user_id)
    gift_code = str(gift_code or "").strip() or _db._gift_code_from_name(gift_name)
    gift_name = str(gift_name or "").strip() or gift_code
    qty_delta = int(qty_delta or 0)
    stars_value = max(0, int(stars_value or 0))
    now = int(time.time())

    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            _db._ensure_gift_withdrawals_schema(cur)
            row = cur.execute(
                "SELECT id, qty, stars_value, gift_name FROM gift_inventory WHERE user_id=? AND gift_code=?",
                (user_id, gift_code),
            ).fetchone()

            if row:
                new_qty = int(row["qty"]) + qty_delta
                if new_qty < 0:
                    return False
                new_stars_value = stars_value if stars_value > 0 else int(row["stars_value"] or 0)
                if _db._has_column(cur, "gift_inventory", "title"):
                    cur.execute(
                        "UPDATE gift_inventory SET qty=?, gift_name=?, title=?, stars_value=?, updated_at=? WHERE id=?",
                        (new_qty, gift_name or row["gift_name"], _db._legacy_gift_title(gift_name, gift_code), new_stars_value, now, row["id"]),
                    )
                else:
                    cur.execute(
                        "UPDATE gift_inventory SET qty=?, gift_name=?, stars_value=?, updated_at=? WHERE id=?",
                        (new_qty, gift_name or row["gift_name"], new_stars_value, now, row["id"]),
                    )
            else:
                if qty_delta < 0:
                    return False
                _db._insert_gift_inventory_row(cur, user_id, gift_code, gift_name, qty_delta, stars_value, now, gift_id=gift_id)

            return True


def set_gift_request_status(request_id, status, admin_user_id, note=""):
    now = int(time.time())
    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            _db._ensure_gift_withdrawals_schema(cur)
            cur.execute(
                "UPDATE gift_requests SET status=?, processed_at=?, processed_by=?, note=? WHERE id=?",
                (str(status), now, int(admin_user_id), str(note or ""), int(request_id)),
            )


def get_gift_request(request_id):
    with closing(_db.connect()) as conn:
        row = conn.execute(
            """SELECT id, user_id, gift_code, gift_name, qty, stars_value, source_bot, status, created_at, processed_at, processed_by, note
               FROM gift_requests WHERE id=?""",
            (int(request_id),),
        ).fetchone()
        return dict(row) if row else None


def create_gift_withdrawal(user_id, gift_code, gift_name, qty=1, fee_stars=30, charge_fee_from_balance=True, user_message=""):
    user_id = _db.ensure_user(user_id)
    gift_code = str(gift_code or "").strip()
    gift_name = str(gift_name or "").strip() or gift_code
    qty = max(1, int(qty or 1))
    fee_stars = max(0, int(fee_stars or 0))
    user_message = str(user_message or "").strip()
    now = int(time.time())
    total_fee = fee_stars * qty

    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            _db._ensure_gift_withdrawals_schema(cur)

            row = cur.execute(
                "SELECT qty, stars_value FROM gift_inventory WHERE user_id=? AND gift_code=?",
                (user_id, gift_code),
            ).fetchone()
            if not row or int(row["qty"] or 0) < qty:
                return None, "not_enough_gifts"

            active_withdraw = cur.execute(
                "SELECT id FROM gift_withdrawals WHERE user_id=? AND gift_code=? AND status IN ('pending', 'processing', 'waiting_transfer') ORDER BY id DESC LIMIT 1",
                (user_id, gift_code),
            ).fetchone()
            if active_withdraw:
                return None, "gift_withdraw_already_pending"

            if charge_fee_from_balance and total_fee > 0:
                balance_row = cur.execute("SELECT balance FROM users WHERE id=?", (user_id,)).fetchone()
                balance = int(balance_row["balance"] or 0) if balance_row else 0
                if balance < total_fee:
                    return None, "insufficient_balance_for_gift_withdraw"

            source_event_id = 0
            source_ref = ""
            if qty == 1:
                source_row = cur.execute(
                    "SELECT id, event_key FROM gift_sync_events WHERE user_id=? AND gift_code=? AND status='credited' ORDER BY id ASC LIMIT 1",
                    (user_id, gift_code),
                ).fetchone()
                if source_row:
                    source_event_id = int(source_row["id"] or 0)
                    source_ref = str(source_row["event_key"] or "")
                    cur.execute("UPDATE gift_sync_events SET status='reserved' WHERE id=?", (source_event_id,))
                else:
                    source_ref = gift_code

            if charge_fee_from_balance and total_fee > 0:
                cur.execute("UPDATE users SET balance = balance - ? WHERE id=?", (total_fee, user_id))
            insert_sql = "INSERT INTO gift_withdrawals(user_id, gift_code, gift_name, qty, fee_stars, status, created_at, source_event_id, source_ref, retry_after_ts, retry_after_seconds, user_message) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
            insert_params = (user_id, gift_code, gift_name, qty, fee_stars, "pending", now, source_event_id, source_ref, 0, 0, user_message)
            if _is_postgresql_runtime():
                inserted = cur.execute(insert_sql + " RETURNING id", insert_params).fetchone()
                request_id = int(inserted[0] if inserted else 0)
            else:
                cur.execute(insert_sql, insert_params)
                request_id = int(cur.lastrowid or 0)
            if charge_fee_from_balance and total_fee > 0:
                cur.execute(
                    "INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)",
                    (user_id, "gift_withdraw_fee", -total_fee, "done", f"gift_code={gift_code};qty={qty};request_id={request_id};fee_stars={fee_stars};source_ref={source_ref}", now),
                )

            created_row = cur.execute(
                "SELECT id, user_id, gift_code, gift_name, qty, fee_stars, status, transfer_stars, target_peer, note, created_at, processed_at, tx_hash, error, retry_after_ts, retry_after_seconds, user_message FROM gift_withdrawals WHERE id=?",
                (int(request_id),),
            ).fetchone()

        if charge_fee_from_balance and total_fee > 0:
            _invalidate_user_caches(user_id)
        return (dict(created_row) if created_row else {"id": int(request_id)}, None)


def create_gift_withdraw_payment_intent(user_id, gift_code, gift_name, qty=1, fee_stars=25, message_text="", payload_data=None):
    user_id = _db.ensure_user(user_id)
    gift_code = str(gift_code or "").strip()
    gift_name = str(gift_name or "").strip() or gift_code
    qty = max(1, int(qty or 1))
    fee_stars = max(1, int(fee_stars or 25))
    message_text = str(message_text or "").strip()
    now = int(time.time())
    payload_text = ""
    if payload_data is not None:
        try:
            payload_text = json.dumps(payload_data, ensure_ascii=False)
        except Exception:
            payload_text = ""
    token = uuid.uuid4().hex
    nonce = uuid.uuid4().hex
    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            if not _db._has_column(cur, "gift_withdraw_payment_intents", "token"):
                cur.execute("ALTER TABLE gift_withdraw_payment_intents ADD COLUMN token TEXT DEFAULT ''")
            if not _db._has_column(cur, "gift_withdraw_payment_intents", "user_id"):
                cur.execute("ALTER TABLE gift_withdraw_payment_intents ADD COLUMN user_id BIGINT DEFAULT 0")
            if not _db._has_column(cur, "gift_withdraw_payment_intents", "gift_code"):
                cur.execute("ALTER TABLE gift_withdraw_payment_intents ADD COLUMN gift_code TEXT DEFAULT ''")
            if not _db._has_column(cur, "gift_withdraw_payment_intents", "gift_name"):
                cur.execute("ALTER TABLE gift_withdraw_payment_intents ADD COLUMN gift_name TEXT DEFAULT ''")
            if not _db._has_column(cur, "gift_withdraw_payment_intents", "qty"):
                cur.execute("ALTER TABLE gift_withdraw_payment_intents ADD COLUMN qty INTEGER DEFAULT 1")
            if not _db._has_column(cur, "gift_withdraw_payment_intents", "fee_stars"):
                cur.execute("ALTER TABLE gift_withdraw_payment_intents ADD COLUMN fee_stars INTEGER DEFAULT 25")
            if not _db._has_column(cur, "gift_withdraw_payment_intents", "message_text"):
                cur.execute("ALTER TABLE gift_withdraw_payment_intents ADD COLUMN message_text TEXT DEFAULT ''")
            if not _db._has_column(cur, "gift_withdraw_payment_intents", "status"):
                cur.execute("ALTER TABLE gift_withdraw_payment_intents ADD COLUMN status TEXT DEFAULT 'pending'")
            if not _db._has_column(cur, "gift_withdraw_payment_intents", "created_at"):
                cur.execute("ALTER TABLE gift_withdraw_payment_intents ADD COLUMN created_at INTEGER DEFAULT 0")
            if not _db._has_column(cur, "gift_withdraw_payment_intents", "paid_at"):
                cur.execute("ALTER TABLE gift_withdraw_payment_intents ADD COLUMN paid_at INTEGER DEFAULT 0")
            if not _db._has_column(cur, "gift_withdraw_payment_intents", "payment_payload"):
                cur.execute("ALTER TABLE gift_withdraw_payment_intents ADD COLUMN payment_payload TEXT DEFAULT ''")
            if not _db._has_column(cur, "gift_withdraw_payment_intents", "nonce"):
                try:
                    cur.execute("ALTER TABLE gift_withdraw_payment_intents ADD COLUMN nonce TEXT DEFAULT ''")
                except Exception:
                    pass
            if not _db._has_column(cur, "gift_withdraw_payment_intents", "note"):
                try:
                    cur.execute("ALTER TABLE gift_withdraw_payment_intents ADD COLUMN note TEXT DEFAULT ''")
                except Exception:
                    pass
            if not _db._has_column(cur, "gift_withdraw_payment_intents", "payload"):
                try:
                    cur.execute("ALTER TABLE gift_withdraw_payment_intents ADD COLUMN payload TEXT DEFAULT ''")
                except Exception:
                    pass
            if not _db._has_column(cur, "gift_withdraw_payment_intents", "request_id"):
                try:
                    cur.execute("ALTER TABLE gift_withdraw_payment_intents ADD COLUMN request_id INTEGER DEFAULT 0")
                except Exception:
                    pass

            table_info = list(_db._table_columns(cur, "gift_withdraw_payment_intents"))
            columns = {row[1] for row in table_info}
            payload = {
                "token": token,
                "nonce": nonce,
                "user_id": user_id,
                "gift_code": gift_code,
                "gift_name": gift_name,
                "qty": qty,
                "fee_stars": fee_stars,
                "message_text": message_text,
                "note": message_text,
                "status": "pending",
                "created_at": now,
                "paid_at": 0,
                "payment_payload": "",
                "payload": payload_text,
                "request_id": 0,
            }
            for row in table_info:
                col_name = row[1]
                notnull = int(row[3] or 0)
                default_value = row[4]
                pk = int(row[5] or 0)
                if pk or col_name in payload or not col_name:
                    continue
                if notnull and default_value is None:
                    lowered = str(col_name).lower()
                    if lowered.endswith("_id") or lowered in {"qty", "fee_stars", "created_at", "paid_at", "request_id"}:
                        payload[col_name] = 0
                    else:
                        payload[col_name] = ""

            preferred_order = [
                "token", "nonce", "user_id", "gift_code", "gift_name", "qty", "fee_stars",
                "message_text", "note", "status", "created_at", "paid_at", "payment_payload",
                "payload", "request_id",
            ]
            insert_columns = [name for name in preferred_order if name in columns and name in payload]
            for extra_name in columns:
                if extra_name not in insert_columns and extra_name in payload:
                    insert_columns.append(extra_name)
            placeholders = sql_placeholders(len(insert_columns))
            sql = f"INSERT INTO gift_withdraw_payment_intents({','.join(insert_columns)}) VALUES({placeholders})"
            insert_params = tuple(payload[name] for name in insert_columns)
            if _is_postgresql_runtime():
                inserted = cur.execute(sql + " RETURNING id", insert_params).fetchone()
                row_id = int(inserted[0] if inserted else 0)
            else:
                cur.execute(sql, insert_params)
                row_id = int(cur.lastrowid or 0)
    return {
        "id": row_id,
        "token": token,
        "nonce": nonce,
        "user_id": user_id,
        "gift_code": gift_code,
        "gift_name": gift_name,
        "qty": qty,
        "fee_stars": fee_stars,
        "message_text": message_text,
        "payload": payload_text,
        "status": "pending",
        "created_at": now,
    }


def get_gift_withdraw_payment_intent(token):
    with closing(_db.connect()) as conn:
        row = conn.execute("SELECT * FROM gift_withdraw_payment_intents WHERE token=?", (str(token or "").strip(),)).fetchone()
        return dict(row) if row else None


def mark_gift_withdraw_payment_intent_paid(token, payment_payload=""):
    token = str(token or "").strip()
    if not token:
        return None
    now = int(time.time())
    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            row = cur.execute("SELECT * FROM gift_withdraw_payment_intents WHERE token=?", (token,)).fetchone()
            if not row:
                return None
            row_dict = dict(row)
            if str(row_dict.get("status") or "") == "paid":
                row_dict["_already_paid"] = True
                return row_dict
            cur.execute(
                "UPDATE gift_withdraw_payment_intents SET status='paid', paid_at=?, payment_payload=? WHERE token=?",
                (now, str(payment_payload or ""), token),
            )
            row_dict["status"] = "paid"
            row_dict["paid_at"] = now
            row_dict["payment_payload"] = str(payment_payload or "")
            row_dict["_already_paid"] = False
            return row_dict


def get_pending_gift_withdrawals(limit=20):
    with closing(_db.connect()) as conn:
        cur = conn.cursor()
        _db._ensure_gift_withdrawals_schema(cur)
        rows = conn.execute(
            """SELECT gw.id, gw.user_id, gw.gift_code, gw.gift_name, gw.qty, gw.fee_stars, gw.status, gw.transfer_stars,
                      gw.target_peer, gw.note, gw.created_at, gw.processed_at, gw.tx_hash, gw.error, gw.user_message,
                      gw.source_event_id, gw.source_ref, gw.retry_after_ts, gw.retry_after_seconds,
                      gse.event_payload AS source_payload, gse.fragment_slug AS source_fragment_slug, gse.gift_name AS source_gift_name
               FROM gift_withdrawals gw
               LEFT JOIN gift_sync_events gse ON gse.id = gw.source_event_id
               WHERE gw.status = 'pending' OR (gw.status = 'waiting_transfer' AND COALESCE(gw.retry_after_ts, 0) <= ?)
               ORDER BY gw.id ASC LIMIT ?""",
            (int(time.time()), int(limit)),
        ).fetchall()
        return [dict(row) for row in rows]


def set_gift_withdrawal_processing(request_id):
    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            _db._ensure_gift_withdrawals_schema(cur)
            cur.execute("UPDATE gift_withdrawals SET status='processing' WHERE id=? AND status IN ('pending', 'waiting_transfer')", (int(request_id),))
            return cur.rowcount > 0


def complete_gift_withdrawal(request_id, target_peer="", transfer_stars=0, tx_hash="", note=""):
    now = int(time.time())
    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            _db._ensure_gift_withdrawals_schema(cur)
            row = cur.execute("SELECT user_id, gift_code, qty, source_event_id FROM gift_withdrawals WHERE id=?", (int(request_id),)).fetchone()
            if not row:
                return
            item = dict(row)
            cur.execute(
                "UPDATE gift_withdrawals SET status='done', processed_at=?, target_peer=?, transfer_stars=?, tx_hash=?, note=?, error='', retry_after_ts=0, retry_after_seconds=0 WHERE id=?",
                (now, str(target_peer or ""), int(transfer_stars or 0), str(tx_hash or ""), str(note or ""), int(request_id)),
            )
            inv = cur.execute("SELECT qty FROM gift_inventory WHERE user_id=? AND gift_code=?", (int(item["user_id"]), item["gift_code"])).fetchone()
            if inv:
                new_qty = int(inv["qty"] or 0) - int(item["qty"] or 1)
                if new_qty > 0:
                    cur.execute("UPDATE gift_inventory SET qty=?, updated_at=? WHERE user_id=? AND gift_code=?", (new_qty, now, int(item["user_id"]), item["gift_code"]))
                else:
                    cur.execute("DELETE FROM gift_inventory WHERE user_id=? AND gift_code=?", (int(item["user_id"]), item["gift_code"]))
            if int(item.get("source_event_id") or 0) > 0:
                cur.execute("UPDATE gift_sync_events SET status='sent' WHERE id=?", (int(item["source_event_id"]),))


def complete_gift_withdrawal_step(request_id, target_peer="", transfer_stars=0, tx_hash="", note="", step_qty=1):
    now = int(time.time())
    step_qty = max(1, int(step_qty or 1))
    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            _db._ensure_gift_withdrawals_schema(cur)
            row = cur.execute(
                "SELECT user_id, gift_code, qty, source_event_id, status, transfer_stars FROM gift_withdrawals WHERE id=?",
                (int(request_id),),
            ).fetchone()
            if not row:
                return None

            item = dict(row)
            current_status = str(item.get("status") or "")
            if current_status not in {"pending", "processing", "waiting_transfer"}:
                return None

            current_qty = max(0, int(item.get("qty") or 0))
            if current_qty <= 0:
                return None

            applied_qty = min(step_qty, current_qty)
            inv = cur.execute(
                "SELECT qty FROM gift_inventory WHERE user_id=? AND gift_code=?",
                (int(item["user_id"]), item["gift_code"]),
            ).fetchone()
            if inv:
                new_inv_qty = int(inv["qty"] or 0) - applied_qty
                if new_inv_qty > 0:
                    cur.execute(
                        "UPDATE gift_inventory SET qty=?, updated_at=? WHERE user_id=? AND gift_code=?",
                        (new_inv_qty, now, int(item["user_id"]), item["gift_code"]),
                    )
                else:
                    cur.execute(
                        "DELETE FROM gift_inventory WHERE user_id=? AND gift_code=?",
                        (int(item["user_id"]), item["gift_code"]),
                    )

            remaining_qty = max(0, current_qty - applied_qty)
            total_transfer_stars = int(item.get("transfer_stars") or 0) + int(transfer_stars or 0)
            if remaining_qty > 0:
                cur.execute(
                    "UPDATE gift_withdrawals SET qty=?, status='processing', processed_at=0, target_peer=?, transfer_stars=?, tx_hash=?, note=?, error='', retry_after_ts=0, retry_after_seconds=0 WHERE id=?",
                    (
                        remaining_qty,
                        str(target_peer or ""),
                        total_transfer_stars,
                        str(tx_hash or ""),
                        str(note or ""),
                        int(request_id),
                    ),
                )
                return {
                    "status": "processing",
                    "remaining_qty": remaining_qty,
                    "applied_qty": applied_qty,
                }

            cur.execute(
                "UPDATE gift_withdrawals SET qty=0, status='done', processed_at=?, target_peer=?, transfer_stars=?, tx_hash=?, note=?, error='', retry_after_ts=0, retry_after_seconds=0 WHERE id=?",
                (
                    now,
                    str(target_peer or ""),
                    total_transfer_stars,
                    str(tx_hash or ""),
                    str(note or ""),
                    int(request_id),
                ),
            )
            if int(item.get("source_event_id") or 0) > 0:
                cur.execute("UPDATE gift_sync_events SET status='sent' WHERE id=?", (int(item["source_event_id"]),))
            return {
                "status": "done",
                "remaining_qty": 0,
                "applied_qty": applied_qty,
            }


def requeue_gift_withdrawal(request_id, error="", note=""):
    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            _db._ensure_gift_withdrawals_schema(cur)
            cur.execute(
                "UPDATE gift_withdrawals SET status='pending', processed_at=0, error=?, note=? WHERE id=?",
                (str(error or ""), str(note or ""), int(request_id)),
            )


def mark_gift_withdrawal_waiting(request_id, wait_seconds=0, error="", note=""):
    now = int(time.time())
    wait_seconds = max(0, int(wait_seconds or 0))
    retry_after_ts = now + wait_seconds if wait_seconds > 0 else now
    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            _db._ensure_gift_withdrawals_schema(cur)
            row = cur.execute("SELECT id, source_event_id FROM gift_withdrawals WHERE id=?", (int(request_id),)).fetchone()
            if not row:
                return False
            cur.execute(
                "UPDATE gift_withdrawals SET status='waiting_transfer', processed_at=0, error=?, note=?, retry_after_ts=?, retry_after_seconds=? WHERE id=?",
                (str(error or ""), str(note or ""), int(retry_after_ts), int(wait_seconds), int(request_id)),
            )
            source_event_id = int(row["source_event_id"] or 0)
            if source_event_id > 0:
                cur.execute("UPDATE gift_sync_events SET status='reserved' WHERE id=?", (source_event_id,))
            return True


def fail_gift_withdrawal(request_id, error=""):
    now = int(time.time())
    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            _db._ensure_gift_withdrawals_schema(cur)
            row = cur.execute(
                "SELECT user_id, gift_code, gift_name, qty, fee_stars, status, source_event_id FROM gift_withdrawals WHERE id=?",
                (int(request_id),),
            ).fetchone()
            if not row:
                return
            item = dict(row)
            current_status = str(item.get("status") or "")
            if current_status not in {"pending", "processing", "waiting_transfer"}:
                return

            if int(item.get("source_event_id") or 0) > 0:
                cur.execute(
                    "UPDATE gift_sync_events SET status='credited' WHERE id=? AND status='reserved'",
                    (int(item["source_event_id"]),),
                )

            refund = int(item["fee_stars"] or 0) * int(item["qty"] or 1)
            cur.execute("UPDATE users SET balance = balance + ? WHERE id=?", (refund, int(item["user_id"])))
            cur.execute(
                "INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)",
                (int(item["user_id"]), "gift_withdraw_refund", refund, "done", f"request_id={request_id};error={str(error or '')}", now),
            )
            cur.execute(
                "UPDATE gift_withdrawals SET status='failed', processed_at=?, error=?, retry_after_ts=0, retry_after_seconds=0 WHERE id=?",
                (now, str(error or ""), int(request_id)),
            )


def get_gift_withdrawals(user_id, limit=20):
    user_id = _db.ensure_user(user_id)
    with closing(_db.connect()) as conn:
        cur = conn.cursor()
        _db._ensure_gift_withdrawals_schema(cur)
        rows = conn.execute(
            "SELECT id, user_id, gift_code, gift_name, qty, fee_stars, status, transfer_stars, target_peer, note, created_at, processed_at, tx_hash, error, retry_after_ts, retry_after_seconds, user_message FROM gift_withdrawals WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (user_id, int(limit)),
        ).fetchall()
        return [dict(row) for row in rows]


def get_active_gift_withdrawal(user_id, gift_code):
    user_id = _db.ensure_user(user_id)
    gift_code = str(gift_code or "").strip()
    with closing(_db.connect()) as conn:
        cur = conn.cursor()
        _db._ensure_gift_withdrawals_schema(cur)
        row = conn.execute(
            "SELECT id, user_id, gift_code, gift_name, qty, fee_stars, status, transfer_stars, target_peer, note, created_at, processed_at, tx_hash, error, retry_after_ts, retry_after_seconds, user_message FROM gift_withdrawals WHERE user_id=? AND gift_code=? AND status IN ('pending','processing','waiting_transfer') ORDER BY id DESC LIMIT 1",
            (user_id, gift_code),
        ).fetchone()
        return dict(row) if row else None


__all__ = [
    "create_gift_request",
    "get_gift_requests",
    "get_pending_gift_requests",
    "get_active_gift_withdrawals_map",
    "get_gift_inventory",
    "update_gift_inventory",
    "set_gift_request_status",
    "get_gift_request",
    "create_gift_withdrawal",
    "create_gift_withdraw_payment_intent",
    "get_gift_withdraw_payment_intent",
    "mark_gift_withdraw_payment_intent_paid",
    "get_pending_gift_withdrawals",
    "set_gift_withdrawal_processing",
    "complete_gift_withdrawal",
    "complete_gift_withdrawal_step",
    "requeue_gift_withdrawal",
    "mark_gift_withdrawal_waiting",
    "fail_gift_withdrawal",
    "get_gift_withdrawals",
    "get_active_gift_withdrawal",
]
