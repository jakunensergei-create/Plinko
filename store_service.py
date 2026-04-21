import json
import logging
import time
from contextlib import closing

from config import (
    NFT_STORE_ALLOW_STARS,
    NFT_STORE_AUTO_LIST_ON_LOSS,
    NFT_STORE_ENABLED,
    NFT_STORE_MAX_ITEMS,
    NFT_STORE_MIN_PRICE_TON,
    NFT_STORE_PRICE_MULTIPLIER,
    get_stars_per_ton,
)
from database import connect, ensure_user
from db_ddl import ddl_auto_pk
from db_runtime import get_database_runtime
from db_schema import table_exists as schema_table_exists
from db_sql import sql_in_list, sql_upsert
from db_tx import immediate_transaction
from nft_market import (
    build_proxy_image_url as _build_proxy_image_url,
    _is_low_confidence_gift_image_url,
    extract_image_from_raw_payload as _payload_image_url,
    extract_nft_page_url as _payload_nft_url,
    extract_payload_dict as _extract_payload_dict,
)


logger = logging.getLogger("nft-store")


def _db():
    import database as database_module

    return database_module


def _safe_int(value, default=0):
    return _db()._safe_int(value, default)


def _safe_float(value, default=0.0):
    return _db()._safe_float(value, default)


def _round_ton(value):
    return round(max(0.0, _safe_float(value, 0.0)), 6)


def _is_postgresql_runtime():
    return str(get_database_runtime().engine or "sqlite").strip().lower() == "postgresql"


def _invalidate_user_caches(user_id):
    try:
        from database_users import _invalidate_user_caches as invalidate
    except Exception:
        return
    invalidate(user_id)


def _normalize_game(value):
    raw = str(value or "").strip().lower()
    if raw in {"plinko", "lucky", "crash", "pvp"}:
        return raw
    return "unknown"


def _normalize_currency(value):
    raw = str(value or "ton").strip().lower()
    if raw == "stars" and bool(NFT_STORE_ALLOW_STARS):
        return "stars"
    return "ton"


def _cached_market_image_url(gift_code="", gift_name=""):
    try:
        from fragment_prices import build_fragment_slug_candidates, get_gift_price_cache
    except Exception:
        return ""
    for cache_key in build_fragment_slug_candidates(gift_name, gift_code):
        cached = get_gift_price_cache(cache_key) or {}
        image = _payload_image_url((cached or {}).get("raw_payload") or "")
        if image and not _is_low_confidence_gift_image_url(image):
            return image
    return ""


def _ensure_store_schema(cur):
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS nft_store_items(
            id {ddl_auto_pk()},
            status TEXT NOT NULL DEFAULT 'active',
            source_game TEXT NOT NULL DEFAULT '',
            source_user_id BIGINT NOT NULL DEFAULT 0,
            buyer_user_id BIGINT NOT NULL DEFAULT 0,
            gift_code TEXT NOT NULL,
            gift_name TEXT NOT NULL,
            stars_value INTEGER NOT NULL DEFAULT 0,
            price_ton REAL NOT NULL DEFAULT 0,
            price_stars INTEGER NOT NULL DEFAULT 0,
            image_url TEXT DEFAULT '',
            nft_page_url TEXT DEFAULT '',
            event_payload_raw TEXT DEFAULT '',
            source_ref TEXT DEFAULT '',
            source_meta TEXT DEFAULT '',
            created_at INTEGER NOT NULL,
            sold_at INTEGER NOT NULL DEFAULT 0,
            sold_currency TEXT DEFAULT ''
        )
        """
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_nft_store_items_status_created_at ON nft_store_items(status, created_at DESC)"
    )


def _ensure_store_purchase_schema(cur):
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS gift_inventory(
            id {ddl_auto_pk()},
            user_id BIGINT NOT NULL,
            gift_code TEXT NOT NULL,
            gift_name TEXT NOT NULL,
            qty INTEGER NOT NULL DEFAULT 0,
            stars_value INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(user_id, gift_code)
        )
        """
    )
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS transactions(
            id {ddl_auto_pk()},
            user_id BIGINT NOT NULL,
            type TEXT NOT NULL,
            amount INTEGER NOT NULL,
            status TEXT NOT NULL,
            meta TEXT DEFAULT '',
            created_at INTEGER NOT NULL
        )
        """
    )


def _table_exists(cur, table_name):
    return schema_table_exists(cur, table_name)


def _resolve_source_payload(cur, source_user_id, gift_code, raw_payload="", image_url="", nft_page_url=""):
    payload_text = str(raw_payload or "").strip()
    image = str(image_url or "").strip()
    nft_url = str(nft_page_url or "").strip()
    if payload_text and image and nft_url:
        return payload_text, image, nft_url

    row = None
    if int(source_user_id or 0) > 0 and str(gift_code or "").strip():
        try:
            if _table_exists(cur, "gift_sync_events"):
                row = cur.execute(
                    """
                    SELECT event_payload
                    FROM gift_sync_events
                    WHERE user_id=? AND gift_code=?
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (int(source_user_id), str(gift_code or "").strip()),
                ).fetchone()
        except Exception as exc:
            logger.warning(
                "NFT store payload lookup failed for user_id=%s gift_code=%s: %s",
                int(source_user_id or 0),
                str(gift_code or "").strip(),
                exc,
            )

    if row and not payload_text:
        payload_text = str(row["event_payload"] or "").strip()
    if not image:
        image = _payload_image_url(payload_text)
    if not nft_url:
        nft_url = _payload_nft_url(payload_text)
    return payload_text, image, nft_url


def _upsert_inventory_gift(cur, user_id, gift_code, gift_name, stars_value, qty_delta):
    user_id = int(user_id or 0)
    gift_code = str(gift_code or "").strip()
    gift_name = str(gift_name or gift_code).strip() or gift_code or "NFT"
    stars_value = max(0, _safe_int(stars_value, 0))
    qty_delta = int(qty_delta or 0)
    now = int(time.time())
    if user_id <= 0 or not gift_code or qty_delta == 0:
        return False

    row = cur.execute(
        "SELECT id, qty, stars_value, gift_name FROM gift_inventory WHERE user_id=? AND gift_code=?",
        (int(user_id), gift_code),
    ).fetchone()
    if row:
        next_qty = int(row["qty"] or 0) + qty_delta
        if next_qty < 0:
            return False
        next_stars = stars_value if stars_value > 0 else int(row["stars_value"] or 0)
        cur.execute(
            "UPDATE gift_inventory SET qty=?, gift_name=?, stars_value=?, updated_at=? WHERE id=?",
            (next_qty, gift_name or row["gift_name"], next_stars, now, int(row["id"])),
        )
        return True

    if qty_delta < 0:
        return False

    cur.execute(
        """
        INSERT INTO gift_inventory(user_id, gift_code, gift_name, qty, stars_value, created_at, updated_at)
        VALUES(?,?,?,?,?,?,?)
        """,
        (int(user_id), gift_code, gift_name, qty_delta, stars_value, now, now),
    )
    return True


def _insert_store_sync_event(cur, user_id, listing_id, item, created_at):
    if not _table_exists(cur, "gift_sync_events"):
        return
    payload_text = str(item.get("event_payload_raw") or "").strip()
    if not payload_text:
        payload_text = json.dumps(
            {
                "image_url": str(item.get("image_url") or ""),
                "gift_image_url": str(item.get("image_url") or ""),
                "preview_local_url": str(item.get("image_url") or ""),
                "nft_url": str(item.get("nft_page_url") or ""),
            },
            ensure_ascii=False,
        )
    cur.execute(
        sql_upsert(
            "gift_sync_events",
            (
                "event_key",
                "user_id",
                "sender_peer",
                "gift_code",
                "gift_name",
                "qty",
                "stars_value",
                "source_bot",
                "fragment_url",
                "fragment_slug",
                "event_payload",
                "status",
                "created_at",
            ),
            ("event_key",),
            (
                "user_id",
                "sender_peer",
                "gift_code",
                "gift_name",
                "qty",
                "stars_value",
                "source_bot",
                "fragment_url",
                "fragment_slug",
                "event_payload",
                "status",
                "created_at",
            ),
        ),
        (
            f"store:{int(listing_id)}:{int(user_id)}:{int(created_at)}",
            int(user_id),
            "nft_store",
            str(item.get("gift_code") or ""),
            str(item.get("gift_name") or item.get("display_name") or "NFT"),
            1,
            int(item.get("stars_value") or 0),
            "@nft_store",
            "",
            "",
            payload_text,
            "credited",
            int(created_at),
        ),
    )


def _debit_user_balance(cur, user_id, amount, currency="ton"):
    if str(currency or "").lower() == "stars":
        stars_amount = max(1, _safe_int(amount, 0))
        cur.execute(
            "UPDATE users SET balance = balance - ? WHERE id=? AND balance >= ?",
            (stars_amount, int(user_id), stars_amount),
        )
        return cur.rowcount > 0

    ton_amount = _round_ton(amount)
    if ton_amount <= 0:
        return False
    cur.execute(
        "UPDATE users SET balance_ton = ROUND(balance_ton - ?, 6) WHERE id=? AND balance_ton >= ?",
        (ton_amount, int(user_id), ton_amount),
    )
    return cur.rowcount > 0


def _insert_tx(cur, user_id, tx_type, amount, currency="ton", meta=""):
    now = int(time.time())
    currency = "stars" if str(currency or "").strip().lower() == "stars" else "ton"
    meta_text = str(meta or "").strip()
    stored_amount = 0
    if currency == "stars":
        stored_amount = int(round(_safe_float(amount, 0)))
        meta_text = (meta_text + ";" if meta_text else "") + "currency=stars"
    else:
        ton_amount = _round_ton(amount)
        meta_text = (meta_text + ";" if meta_text else "") + f"currency=ton;amount_ton={ton_amount}"
    cur.execute(
        "INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)",
        (int(user_id), str(tx_type or ""), int(stored_amount), "done", meta_text, now),
    )


def _listing_prices(ton_value=0.0, stars_value=0):
    stars_rate = max(1.0, float(get_stars_per_ton() or 0) or 1.0)
    base_ton = _round_ton(ton_value)
    priced_ton = _round_ton(max(float(NFT_STORE_MIN_PRICE_TON or 0), base_ton * max(0.0, float(NFT_STORE_PRICE_MULTIPLIER or 0))))
    price_stars = max(1, int(round(priced_ton * stars_rate))) if priced_ton > 0 else max(1, int(stars_value or 1))
    return priced_ton, price_stars


def _row_to_item(row):
    item = dict(row or {})
    item["id"] = int(item.get("id") or 0)
    item["source_user_id"] = int(item.get("source_user_id") or 0)
    item["buyer_user_id"] = int(item.get("buyer_user_id") or 0)
    item["stars_value"] = int(item.get("stars_value") or 0)
    item["price_stars"] = int(item.get("price_stars") or 0)
    item["price_ton"] = _round_ton(item.get("price_ton") or 0.0)
    item["created_at"] = int(item.get("created_at") or 0)
    item["sold_at"] = int(item.get("sold_at") or 0)
    item["display_name"] = str(item.get("gift_name") or item.get("gift_code") or "NFT")
    item["image_url"] = str(item.get("image_url") or "").strip()
    item["nft_page_url"] = str(item.get("nft_page_url") or "").strip()
    if _is_low_confidence_gift_image_url(item["image_url"]):
        item["image_url"] = ""
    if not item["image_url"]:
        payload_image = _payload_image_url(item.get("event_payload_raw") or "")
        if not _is_low_confidence_gift_image_url(payload_image):
            item["image_url"] = payload_image
    if not item["image_url"]:
        item["image_url"] = _cached_market_image_url(item.get("gift_code") or "", item.get("gift_name") or "")
    if not item["image_url"]:
        item["image_url"] = _build_proxy_image_url(item.get("gift_code") or "", item.get("gift_name") or "")
    return item


def create_store_listing(
    *,
    gift_code,
    gift_name,
    stars_value=0,
    ton_value=0.0,
    source_game="unknown",
    source_user_id=0,
    raw_payload="",
    image_url="",
    nft_page_url="",
    source_ref="",
    source_meta="",
    cur=None,
):
    if not bool(NFT_STORE_ENABLED) or not bool(NFT_STORE_AUTO_LIST_ON_LOSS):
        return None

    gift_code = str(gift_code or "").strip()
    gift_name = str(gift_name or gift_code).strip() or gift_code or "NFT"
    if not gift_code:
        return None

    own_conn = cur is None
    conn = None
    now = int(time.time())
    try:
        if own_conn:
            conn = connect()
            with immediate_transaction(conn) as tx_cur:
                _ensure_store_schema(tx_cur)
                payload_text, resolved_image, resolved_nft_url = _resolve_source_payload(
                    tx_cur,
                    source_user_id=source_user_id,
                    gift_code=gift_code,
                    raw_payload=raw_payload,
                    image_url=image_url,
                    nft_page_url=nft_page_url,
                )
                price_ton, price_stars = _listing_prices(ton_value=ton_value, stars_value=stars_value)
                insert_sql = """
                    INSERT INTO nft_store_items(
                        status, source_game, source_user_id, gift_code, gift_name, stars_value,
                        price_ton, price_stars, image_url, nft_page_url, event_payload_raw,
                        source_ref, source_meta, created_at, sold_at, sold_currency, buyer_user_id
                    ) VALUES('active',?,?,?,?,?,?,?,?,?,?,?,?,?,0,'',0)
                    """
                insert_params = (
                    _normalize_game(source_game),
                    int(source_user_id or 0),
                    gift_code,
                    gift_name,
                    max(0, _safe_int(stars_value, 0)),
                    price_ton,
                    price_stars,
                    resolved_image,
                    resolved_nft_url,
                    payload_text,
                    str(source_ref or "").strip(),
                    str(source_meta or "").strip(),
                    now,
                )
                if _is_postgresql_runtime():
                    inserted = tx_cur.execute(insert_sql + " RETURNING id", insert_params).fetchone()
                    listing_id = int(inserted[0] if inserted else 0)
                else:
                    tx_cur.execute(insert_sql, insert_params)
                    listing_id = int(tx_cur.lastrowid or 0)
                row = tx_cur.execute("SELECT * FROM nft_store_items WHERE id=?", (listing_id,)).fetchone()
        else:
            _ensure_store_schema(cur)
            payload_text, resolved_image, resolved_nft_url = _resolve_source_payload(
                cur,
                source_user_id=source_user_id,
                gift_code=gift_code,
                raw_payload=raw_payload,
                image_url=image_url,
                nft_page_url=nft_page_url,
            )
            price_ton, price_stars = _listing_prices(ton_value=ton_value, stars_value=stars_value)
            insert_sql = """
                INSERT INTO nft_store_items(
                    status, source_game, source_user_id, gift_code, gift_name, stars_value,
                    price_ton, price_stars, image_url, nft_page_url, event_payload_raw,
                    source_ref, source_meta, created_at, sold_at, sold_currency, buyer_user_id
                ) VALUES('active',?,?,?,?,?,?,?,?,?,?,?,?,?,0,'',0)
                """
            insert_params = (
                _normalize_game(source_game),
                int(source_user_id or 0),
                gift_code,
                gift_name,
                max(0, _safe_int(stars_value, 0)),
                price_ton,
                price_stars,
                resolved_image,
                resolved_nft_url,
                payload_text,
                str(source_ref or "").strip(),
                str(source_meta or "").strip(),
                now,
            )
            if _is_postgresql_runtime():
                inserted = cur.execute(insert_sql + " RETURNING id", insert_params).fetchone()
                listing_id = int(inserted[0] if inserted else 0)
            else:
                cur.execute(insert_sql, insert_params)
                listing_id = int(cur.lastrowid or 0)
            row = cur.execute("SELECT * FROM nft_store_items WHERE id=?", (listing_id,)).fetchone()
        return _row_to_item(row)
    except Exception:
        if own_conn and conn is not None:
            conn.rollback()
        raise
    finally:
        if own_conn and conn is not None:
            conn.close()


def list_store_items(limit=None):
    if not bool(NFT_STORE_ENABLED):
        return []
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_store_schema(cur)
        rows = cur.execute(
            """
            SELECT *
            FROM nft_store_items
            WHERE status='active'
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (max(1, int(limit or NFT_STORE_MAX_ITEMS or 50)),),
        ).fetchall()
        return [_row_to_item(row) for row in rows]


def get_store_stats():
    if not bool(NFT_STORE_ENABLED):
        return {"active_count": 0, "total_price_ton": 0.0, "total_price_stars": 0}
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_store_schema(cur)
        row = cur.execute(
            """
            SELECT COUNT(*) AS active_count,
                   COALESCE(SUM(price_ton), 0) AS total_price_ton,
                   COALESCE(SUM(price_stars), 0) AS total_price_stars
            FROM nft_store_items
            WHERE status='active'
            """
        ).fetchone()
        row_dict = dict(row) if row else {}
        return {
            "active_count": int(row_dict.get("active_count") or 0),
            "total_price_ton": _round_ton(row_dict.get("total_price_ton") or 0.0),
            "total_price_stars": int(row_dict.get("total_price_stars") or 0),
        }


def buy_store_item(*, buyer_user_id, listing_id, currency="ton"):
    result = buy_store_items(buyer_user_id=buyer_user_id, listing_ids=[listing_id], currency=currency)
    if result.get("ok"):
        first_item = (result.get("items") or [{}])[0]
        result["item"] = first_item
    return result


def buy_store_items(*, buyer_user_id, listing_ids, currency="ton"):
    if not bool(NFT_STORE_ENABLED):
        return {"ok": False, "error": "nft_store_disabled"}

    buyer_user_id = ensure_user(buyer_user_id)
    raw_ids = []
    for value in list(listing_ids or []):
        try:
            listing_id = int(value or 0)
        except Exception:
            listing_id = 0
        if listing_id > 0 and listing_id not in raw_ids:
            raw_ids.append(listing_id)
    raw_currency = str(currency or "ton").strip().lower()
    if raw_currency != "ton":
        return {"ok": False, "error": "store_currency_not_supported"}
    currency = "ton"
    if not raw_ids:
        return {"ok": False, "error": "store_item_not_found"}

    conn = None
    try:
        with closing(connect()) as conn:
            with immediate_transaction(conn) as cur:
                _ensure_store_schema(cur)
                _ensure_store_purchase_schema(cur)
                in_sql = sql_in_list("id", len(raw_ids))
                rows = cur.execute(
                    f"SELECT * FROM nft_store_items WHERE {in_sql}",
                    tuple(raw_ids),
                ).fetchall()
                if not rows:
                    return {"ok": False, "error": "store_item_not_found"}
                items_by_id = {int(row["id"] or 0): _row_to_item(row) for row in rows}
                if len(items_by_id) != len(raw_ids):
                    return {"ok": False, "error": "store_item_not_found"}
                items = [items_by_id[item_id] for item_id in raw_ids]
                if any(str(item.get("status") or "") != "active" for item in items):
                    return {"ok": False, "error": "store_item_unavailable"}

                debit_amount = _round_ton(sum(float(item["price_ton"] or 0.0) for item in items))
                if not _debit_user_balance(cur, buyer_user_id, debit_amount, currency=currency):
                    return {"ok": False, "error": "insufficient_balance"}

                sold_at = int(time.time())
                for item in items:
                    if not _upsert_inventory_gift(
                        cur,
                        user_id=buyer_user_id,
                        gift_code=item["gift_code"],
                        gift_name=item["gift_name"],
                        stars_value=item["stars_value"],
                        qty_delta=1,
                    ):
                        return {"ok": False, "error": "gift_inventory_error"}
                    try:
                        _insert_store_sync_event(cur, buyer_user_id, int(item["id"] or 0), item, sold_at)
                    except Exception as exc:
                        logger.warning(
                            "NFT store sync event skipped for listing_id=%s buyer_user_id=%s: %s",
                            int(item["id"] or 0),
                            int(buyer_user_id),
                            exc,
                        )
                    cur.execute(
                        """
                        UPDATE nft_store_items
                        SET status='sold', buyer_user_id=?, sold_at=?, sold_currency=?
                        WHERE id=? AND status='active'
                        """,
                        (int(buyer_user_id), sold_at, currency, int(item["id"] or 0)),
                    )
                    if cur.rowcount <= 0:
                        return {"ok": False, "error": "store_item_unavailable"}
                    item["status"] = "sold"
                    item["buyer_user_id"] = int(buyer_user_id)
                    item["sold_at"] = int(sold_at)
                    item["sold_currency"] = currency

                _insert_tx(
                    cur,
                    buyer_user_id,
                    "nft_store_buy",
                    -debit_amount,
                    currency=currency,
                    meta=(
                        f"listing_ids={','.join(str(item['id']) for item in items)};"
                        f"gift_codes={','.join(str(item['gift_code']) for item in items)};"
                        f"items_count={len(items)}"
                    ),
                )

        _invalidate_user_caches(int(buyer_user_id))
        with closing(connect()) as conn:
            balances_row = conn.execute(
                "SELECT balance, balance_ton FROM users WHERE id=?",
                (int(buyer_user_id),),
            ).fetchone()
        balances_dict = dict(balances_row) if balances_row else {}
        balances = {
            "stars": int(balances_dict.get("balance") or 0),
            "ton": _round_ton(balances_dict.get("balance_ton") or 0.0),
        }
        return {
            "ok": True,
            "items": items,
            "bought_count": len(items),
            "total_price_ton": _round_ton(sum(float(item["price_ton"] or 0.0) for item in items)),
            "currency": currency,
            "balance_stars": balances["stars"],
            "balance_ton": balances["ton"],
        }
    except Exception:
        try:
            if conn is not None:
                conn.rollback()
        except Exception:
            pass
        logger.exception(
            "NFT store buy failed: buyer_user_id=%s listing_ids=%s currency=%s",
            int(buyer_user_id),
            ",".join(str(item_id) for item_id in raw_ids),
            currency,
        )
        return {
            "ok": False,
            "error": "store_buy_failed",
            "message": "Не удалось купить NFT",
        }
