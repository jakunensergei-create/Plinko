import json
import time
import threading

import database as _db
from db_runtime import get_database_runtime

_SCHEMA_LOCK = threading.RLock()
_SCHEMA_READY = False


def _is_postgresql_runtime():
    return str(get_database_runtime().engine or "sqlite").strip().lower() == "postgresql"


def _safe_int(value, default=0):
    try:
        return int(value)
    except Exception:
        return int(default)


def _safe_float(value, default=0.0):
    try:
        return float(value)
    except Exception:
        return float(default)


def _json_dump(value):
    try:
        return json.dumps(value or [], ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return "[]"


def _json_load(value):
    raw = str(value or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    return data if isinstance(data, list) else []


def _ensure_mines_schema(cur):
    auto_pk = _db.ddl_auto_pk()
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS mines_sessions(
            user_id BIGINT PRIMARY KEY,
            state TEXT NOT NULL DEFAULT 'active',
            currency TEXT NOT NULL DEFAULT 'stars',
            bet_stars INTEGER NOT NULL DEFAULT 0,
            bet_ton REAL NOT NULL DEFAULT 0,
            bombs_count INTEGER NOT NULL DEFAULT 1,
            board_size INTEGER NOT NULL DEFAULT 25,
            bombs_json TEXT NOT NULL DEFAULT '[]',
            revealed_json TEXT NOT NULL DEFAULT '[]',
            safe_revealed INTEGER NOT NULL DEFAULT 0,
            current_multiplier REAL NOT NULL DEFAULT 1,
            potential_payout_stars INTEGER NOT NULL DEFAULT 0,
            potential_payout_ton REAL NOT NULL DEFAULT 0,
            gift_code TEXT NOT NULL DEFAULT '',
            gift_name TEXT NOT NULL DEFAULT '',
            gift_image_url TEXT NOT NULL DEFAULT '',
            event_payload_raw TEXT NOT NULL DEFAULT '',
            stars_value INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS mines_history(
            id {auto_pk},
            user_id BIGINT NOT NULL,
            state TEXT NOT NULL DEFAULT 'finished',
            result TEXT NOT NULL DEFAULT 'lost',
            currency TEXT NOT NULL DEFAULT 'stars',
            bet_stars INTEGER NOT NULL DEFAULT 0,
            bet_ton REAL NOT NULL DEFAULT 0,
            payout_stars INTEGER NOT NULL DEFAULT 0,
            payout_ton REAL NOT NULL DEFAULT 0,
            profit_stars INTEGER NOT NULL DEFAULT 0,
            profit_ton REAL NOT NULL DEFAULT 0,
            bombs_count INTEGER NOT NULL DEFAULT 1,
            board_size INTEGER NOT NULL DEFAULT 25,
            safe_revealed INTEGER NOT NULL DEFAULT 0,
            multiplier REAL NOT NULL DEFAULT 0,
            revealed_json TEXT NOT NULL DEFAULT '[]',
            bombs_json TEXT NOT NULL DEFAULT '[]',
            bomb_hit_index INTEGER NOT NULL DEFAULT -1,
            gift_code TEXT NOT NULL DEFAULT '',
            gift_name TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_mines_history_user_created ON mines_history(user_id, created_at DESC)")


def _ensure_mines_schema_once(cur):
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with _SCHEMA_LOCK:
        if _SCHEMA_READY:
            return
        _ensure_mines_schema(cur)
        _SCHEMA_READY = True


def _row_to_session(row):
    if not row:
        return None
    return {
        "user_id": _safe_int(row["user_id"]),
        "state": str(row["state"] or "active"),
        "currency": str(row["currency"] or "stars"),
        "bet_stars": _safe_int(row["bet_stars"]),
        "bet_ton": round(_safe_float(row["bet_ton"]), 6),
        "bombs_count": _safe_int(row["bombs_count"], 1),
        "board_size": _safe_int(row["board_size"], 25),
        "bombs": [_safe_int(x) for x in _json_load(row["bombs_json"])],
        "revealed": [_safe_int(x) for x in _json_load(row["revealed_json"])],
        "safe_revealed": _safe_int(row["safe_revealed"]),
        "current_multiplier": round(_safe_float(row["current_multiplier"], 1.0), 6),
        "potential_payout_stars": _safe_int(row["potential_payout_stars"]),
        "potential_payout_ton": round(_safe_float(row["potential_payout_ton"]), 6),
        "gift_code": str(row["gift_code"] or ""),
        "gift_name": str(row["gift_name"] or ""),
        "gift_image_url": str(row["gift_image_url"] or ""),
        "event_payload_raw": str(row["event_payload_raw"] or ""),
        "stars_value": _safe_int(row["stars_value"]),
        "created_at": _safe_int(row["created_at"]),
        "updated_at": _safe_int(row["updated_at"]),
    }


def _row_to_history_item(row):
    if not row:
        return None
    user_id = _safe_int(row["user_id"])
    username = str(row["username"] or "").strip()
    first_name = str(row["first_name"] or "").strip()
    photo_url = str(row["photo_url"] or "").strip()
    display_name = f"@{username.lstrip('@')}" if username else (first_name or _db.mask_user(user_id))
    return {
        "id": _safe_int(row["id"]),
        "user_id": user_id,
        "state": str(row["state"] or "finished"),
        "result": str(row["result"] or "lost"),
        "currency": str(row["currency"] or "stars"),
        "bet_stars": _safe_int(row["bet_stars"]),
        "bet_ton": round(_safe_float(row["bet_ton"]), 6),
        "payout_stars": _safe_int(row["payout_stars"]),
        "payout_ton": round(_safe_float(row["payout_ton"]), 6),
        "profit_stars": _safe_int(row["profit_stars"]),
        "profit_ton": round(_safe_float(row["profit_ton"]), 6),
        "bombs_count": _safe_int(row["bombs_count"], 1),
        "board_size": _safe_int(row["board_size"], 25),
        "safe_revealed": _safe_int(row["safe_revealed"]),
        "multiplier": round(_safe_float(row["multiplier"]), 6),
        "revealed": [_safe_int(x) for x in _json_load(row["revealed_json"])],
        "bombs": [_safe_int(x) for x in _json_load(row["bombs_json"])],
        "bomb_hit_index": _safe_int(row["bomb_hit_index"], -1),
        "gift_code": str(row["gift_code"] or ""),
        "gift_name": str(row["gift_name"] or ""),
        "username": username,
        "first_name": first_name,
        "photo_url": photo_url,
        "display_name": display_name,
        "created_at": _safe_int(row["created_at"]),
    }


def get_mines_session(user_id):
    conn = _db.connect()
    try:
        cur = conn.cursor()
        _ensure_mines_schema_once(cur)
        row = cur.execute("SELECT * FROM mines_sessions WHERE user_id=?", (_safe_int(user_id),)).fetchone()
        return _row_to_session(row)
    finally:
        conn.close()


def acquire_mines_start_lock(user_id):
    user_id = _safe_int(user_id)
    now = int(time.time())
    conn = _db.connect()
    try:
        cur = conn.cursor()
        _ensure_mines_schema_once(cur)
        try:
            cur.execute(
                "INSERT INTO mines_sessions(user_id, state, created_at, updated_at) VALUES(?,?,?,?)",
                (user_id, "starting", now, now),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
        row = cur.execute("SELECT state FROM mines_sessions WHERE user_id=?", (user_id,)).fetchone()
        state = str((row or {}).get("state") or "").strip().lower()
        if state in {"active", "starting", "resolving"}:
            return False
        cur.execute(
            "UPDATE mines_sessions SET state='starting', updated_at=? WHERE user_id=? AND state NOT IN ('active','starting','resolving')",
            (now, user_id),
        )
        if cur.rowcount > 0:
            conn.commit()
            return True
        conn.rollback()
        return False
    finally:
        conn.close()


def release_mines_start_lock(user_id):
    conn = _db.connect()
    try:
        cur = conn.cursor()
        _ensure_mines_schema_once(cur)
        cur.execute("DELETE FROM mines_sessions WHERE user_id=? AND state='starting'", (_safe_int(user_id),))
        conn.commit()
    finally:
        conn.close()


def claim_active_mines_session(user_id):
    user_id = _safe_int(user_id)
    now = int(time.time())
    conn = _db.connect()
    try:
        cur = conn.cursor()
        _ensure_mines_schema_once(cur)
        row = cur.execute("SELECT * FROM mines_sessions WHERE user_id=? AND state='active'", (user_id,)).fetchone()
        if not row:
            return None
        cur.execute(
            "UPDATE mines_sessions SET state='resolving', updated_at=? WHERE user_id=? AND state='active'",
            (now, user_id),
        )
        if cur.rowcount <= 0:
            conn.rollback()
            return None
        conn.commit()
        session = _row_to_session(row)
        session["state"] = "resolving"
        session["updated_at"] = now
        return session
    finally:
        conn.close()


def save_mines_session(user_id, payload):
    user_id = _safe_int(user_id)
    payload = dict(payload or {})
    now = int(time.time())
    conn = _db.connect()
    try:
        cur = conn.cursor()
        _ensure_mines_schema_once(cur)
        existing = cur.execute("SELECT created_at FROM mines_sessions WHERE user_id=?", (user_id,)).fetchone()
        created_at = _safe_int(existing["created_at"], now) if existing else now
        values = (
            user_id,
            str(payload.get("state") or "active"),
            str(payload.get("currency") or "stars"),
            _safe_int(payload.get("bet_stars")),
            round(_safe_float(payload.get("bet_ton")), 6),
            _safe_int(payload.get("bombs_count"), 1),
            _safe_int(payload.get("board_size"), 25),
            _json_dump(payload.get("bombs")),
            _json_dump(payload.get("revealed")),
            _safe_int(payload.get("safe_revealed")),
            round(_safe_float(payload.get("current_multiplier"), 1.0), 6),
            _safe_int(payload.get("potential_payout_stars")),
            round(_safe_float(payload.get("potential_payout_ton")), 6),
            str(payload.get("gift_code") or ""),
            str(payload.get("gift_name") or ""),
            str(payload.get("gift_image_url") or ""),
            str(payload.get("event_payload_raw") or ""),
            _safe_int(payload.get("stars_value")),
            created_at,
            now,
        )
        if _is_postgresql_runtime():
            cur.execute(
                """
                INSERT INTO mines_sessions(
                    user_id, state, currency, bet_stars, bet_ton, bombs_count, board_size, bombs_json, revealed_json,
                    safe_revealed, current_multiplier, potential_payout_stars, potential_payout_ton,
                    gift_code, gift_name, gift_image_url, event_payload_raw, stars_value, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (user_id) DO UPDATE SET
                    state=EXCLUDED.state,
                    currency=EXCLUDED.currency,
                    bet_stars=EXCLUDED.bet_stars,
                    bet_ton=EXCLUDED.bet_ton,
                    bombs_count=EXCLUDED.bombs_count,
                    board_size=EXCLUDED.board_size,
                    bombs_json=EXCLUDED.bombs_json,
                    revealed_json=EXCLUDED.revealed_json,
                    safe_revealed=EXCLUDED.safe_revealed,
                    current_multiplier=EXCLUDED.current_multiplier,
                    potential_payout_stars=EXCLUDED.potential_payout_stars,
                    potential_payout_ton=EXCLUDED.potential_payout_ton,
                    gift_code=EXCLUDED.gift_code,
                    gift_name=EXCLUDED.gift_name,
                    gift_image_url=EXCLUDED.gift_image_url,
                    event_payload_raw=EXCLUDED.event_payload_raw,
                    stars_value=EXCLUDED.stars_value,
                    created_at=EXCLUDED.created_at,
                    updated_at=EXCLUDED.updated_at
                """,
                values,
            )
        else:
            cur.execute(
                """
                INSERT OR REPLACE INTO mines_sessions(
                    user_id, state, currency, bet_stars, bet_ton, bombs_count, board_size, bombs_json, revealed_json,
                    safe_revealed, current_multiplier, potential_payout_stars, potential_payout_ton,
                    gift_code, gift_name, gift_image_url, event_payload_raw, stars_value, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                values,
            )
        conn.commit()
        return get_mines_session(user_id)
    finally:
        conn.close()


def delete_mines_session(user_id):
    conn = _db.connect()
    try:
        cur = conn.cursor()
        _ensure_mines_schema_once(cur)
        cur.execute("DELETE FROM mines_sessions WHERE user_id=?", (_safe_int(user_id),))
        conn.commit()
    finally:
        conn.close()


def add_mines_history(user_id, payload):
    user_id = _safe_int(user_id)
    payload = dict(payload or {})
    now = int(time.time())
    conn = _db.connect()
    try:
        cur = conn.cursor()
        _ensure_mines_schema_once(cur)
        cur.execute(
            """
            INSERT INTO mines_history(
                user_id, state, result, currency, bet_stars, bet_ton, payout_stars, payout_ton,
                profit_stars, profit_ton, bombs_count, board_size, safe_revealed, multiplier,
                revealed_json, bombs_json, bomb_hit_index, gift_code, gift_name, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                user_id,
                str(payload.get("state") or "finished"),
                str(payload.get("result") or "lost"),
                str(payload.get("currency") or "stars"),
                _safe_int(payload.get("bet_stars")),
                round(_safe_float(payload.get("bet_ton")), 6),
                _safe_int(payload.get("payout_stars")),
                round(_safe_float(payload.get("payout_ton")), 6),
                _safe_int(payload.get("profit_stars")),
                round(_safe_float(payload.get("profit_ton")), 6),
                _safe_int(payload.get("bombs_count"), 1),
                _safe_int(payload.get("board_size"), 25),
                _safe_int(payload.get("safe_revealed")),
                round(_safe_float(payload.get("multiplier")), 6),
                _json_dump(payload.get("revealed")),
                _json_dump(payload.get("bombs")),
                _safe_int(payload.get("bomb_hit_index"), -1),
                str(payload.get("gift_code") or ""),
                str(payload.get("gift_name") or ""),
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def list_mines_history(user_id=None, limit=20, offset=0):
    conn = _db.connect()
    try:
        cur = conn.cursor()
        _ensure_mines_schema_once(cur)
        limit_value = max(1, _safe_int(limit, 20))
        offset_value = max(0, _safe_int(offset, 0))
        params = [limit_value, offset_value]
        where_sql = ""
        if user_id is not None:
            where_sql = "WHERE h.user_id=?"
            params = [_safe_int(user_id), limit_value, offset_value]
        rows = cur.execute(
            f"""
            SELECT
                h.*,
                COALESCE(u.username, '') AS username,
                COALESCE(u.first_name, '') AS first_name,
                COALESCE(u.photo_url, '') AS photo_url
            FROM mines_history h
            LEFT JOIN users u ON u.id = h.user_id
            {where_sql}
            ORDER BY h.created_at DESC, h.id DESC
            LIMIT ? OFFSET ?
            """,
            tuple(params),
        ).fetchall()
        return [_row_to_history_item(row) for row in rows]
    finally:
        conn.close()
