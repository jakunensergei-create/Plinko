import math
import os
import random
import time
from contextlib import closing

from db_tx import immediate_transaction


class _DbProxy:
    def __getattr__(self, name):
        import database as database_module
        return getattr(database_module, name)


_db = _DbProxy()


def connect():
    return _db.connect()


def ensure_user(user_id):
    return _db.ensure_user(user_id)


def mask_user(user_id):
    return _db.mask_user(user_id)


def get_public_user_profiles(user_ids):
    return _db.get_public_user_profiles(user_ids)


def _ensure_gift_withdrawals_schema(cur):
    return _db._ensure_gift_withdrawals_schema(cur)


def _round_ton(value):
    return _db._round_ton(value)

def add_feed(user_id, multiplier, win):
    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            _ensure_gift_withdrawals_schema(cur)
            cur.execute(
                "INSERT INTO feed(user_id, multiplier, win, created) VALUES(?,?,?,?)",
                (int(user_id), float(multiplier), int(win), int(time.time())),
            )


def get_feed_data(limit=12):
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_gift_withdrawals_schema(cur)
        rows = conn.execute(
            "SELECT user_id, multiplier, win FROM feed ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        profiles = get_public_user_profiles([row['user_id'] for row in rows])
        return [
            {
                "user_mask": (profiles.get(int(row["user_id"])) or {}).get("label") or mask_user(row["user_id"]),
                "username": (profiles.get(int(row["user_id"])) or {}).get("label") or mask_user(row["user_id"]),
                "photo_url": (profiles.get(int(row["user_id"])) or {}).get("photo_url", ""),
                "user_id": int(row["user_id"]),
                "multiplier": row["multiplier"],
                "win": row["win"],
            }
            for row in rows
        ]


def top_users(limit=10):
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_gift_withdrawals_schema(cur)
        rows = conn.execute(
            "SELECT id, balance FROM users ORDER BY balance DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        profiles = get_public_user_profiles([row['id'] for row in rows])
        return [
            {
                "user_mask": (profiles.get(int(row["id"])) or {}).get("label") or mask_user(row["id"]),
                "username": (profiles.get(int(row["id"])) or {}).get("label") or mask_user(row["id"]),
                "photo_url": (profiles.get(int(row["id"])) or {}).get("photo_url", ""),
                "user_id": int(row["id"]),
                "balance": row["balance"],
            }
            for row in rows
        ]




_DEFAULT_DAILY_BONUS_SECTORS = (0, 1, 0, 3, 0, 5, 0, 7, 0, 10, 0)


def _daily_bonus_currency() -> str:
    return 'ton' if str(os.getenv("DAILY_BONUS_CURRENCY", "stars") or "").strip().lower() == 'ton' else 'stars'


def _daily_bonus_sectors():
    raw = str(os.getenv("DAILY_BONUS_SECTORS", "") or "").strip()
    if not raw:
        return list(_DEFAULT_DAILY_BONUS_SECTORS)
    items = []
    for chunk in raw.split(','):
        chunk = str(chunk or '').strip()
        if not chunk:
            continue
        try:
            value = float(chunk)
        except Exception:
            continue
        items.append(_round_ton(value) if _daily_bonus_currency() == 'ton' else int(round(value)))
    return items or list(_DEFAULT_DAILY_BONUS_SECTORS)


def _daily_bonus_target_rtp() -> float:
    raw = os.getenv("DAILY_BONUS_RTP", os.getenv("RTP", "0.5"))
    try:
        value = float(str(raw).strip())
    except Exception:
        value = 0.5
    if value > 1:
        value = value / 100.0
    return max(0.0, min(1.0, value))


def _daily_bonus_expected_reward() -> float:
    rewards = list(_daily_bonus_sectors())
    if not rewards:
        return 0.0
    top_reward = max(float(value or 0) for value in rewards)
    if top_reward <= 0:
        return 0.0
    return _round_ton(_daily_bonus_target_rtp() * top_reward)


def _daily_bonus_weights_for_target(target: float):
    rewards = list(_daily_bonus_sectors())
    if not rewards:
        return [1.0]
    base = [1.0 for _ in rewards]
    min_reward = float(min(rewards))
    max_reward = float(max(rewards))
    if target <= min_reward:
        return [1.0 if float(reward) == min_reward else 0.0 for reward in rewards]
    if target >= max_reward:
        return [1.0 if float(reward) == max_reward else 0.0 for reward in rewards]

    def expected(alpha: float) -> float:
        weighted = [base[i] * math.exp(alpha * rewards[i]) for i in range(len(rewards))]
        total = sum(weighted) or 1.0
        return sum(weighted[i] * rewards[i] for i in range(len(rewards))) / total

    lo, hi = -5.0, 5.0
    for _ in range(80):
        mid = (lo + hi) / 2.0
        if expected(mid) < target:
            lo = mid
        else:
            hi = mid
    alpha = (lo + hi) / 2.0
    return [base[i] * math.exp(alpha * rewards[i]) for i in range(len(rewards))]


def roll_daily_bonus():
    rewards = list(_daily_bonus_sectors())
    weights = _daily_bonus_weights_for_target(_daily_bonus_expected_reward())
    reward = random.choices(rewards, weights=weights, k=1)[0]
    return _round_ton(reward) if _daily_bonus_currency() == 'ton' else int(round(reward))


def get_daily_bonus_config():
    rewards = list(_daily_bonus_sectors())
    currency = _daily_bonus_currency()
    weights = _daily_bonus_weights_for_target(_daily_bonus_expected_reward())
    total = float(sum(weights) or 1.0)
    items = []
    for reward, weight in zip(rewards, weights):
        items.append({
            "value": _round_ton(reward) if currency == 'ton' else int(round(reward)),
            "chance": round((float(weight) / total) * 100.0, 4),
        })
    return {
        "currency": currency,
        "sectors": [_round_ton(value) if currency == 'ton' else int(round(value)) for value in rewards],
        "rtp": round(_daily_bonus_target_rtp(), 6),
        "expected_reward": round(_daily_bonus_expected_reward(), 4),
        "weights": items,
    }


def get_next_daily_claim_at(user_id):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        row = conn.execute("SELECT last_daily FROM users WHERE id=?", (user_id,)).fetchone()
        last_daily = int(row["last_daily"]) if row and row["last_daily"] else 0
    if not last_daily:
        return 0
    return int(last_daily + 86400)


def claim_daily(user_id, amount=None):
    user_id = ensure_user(user_id)
    now = int(time.time())
    currency = _daily_bonus_currency()
    amount = roll_daily_bonus() if amount is None else amount
    if currency == 'ton':
        amount = _round_ton(amount)
    else:
        amount = int(round(amount))

    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            row = cur.execute("SELECT last_daily FROM users WHERE id=?", (user_id,)).fetchone()
            last_daily = int(row["last_daily"]) if row and row["last_daily"] else 0

            if now - last_daily < 86400:
                return False

            if currency == 'ton':
                cur.execute(
                    """
                    UPDATE users
                    SET last_daily=?, balance_ton=ROUND(balance_ton + ?, 6)
                    WHERE id=?
                    """,
                    (now, amount, user_id),
                )
                cur.execute("UPDATE users SET total_win = ROUND(total_win + ?, 6) WHERE id=?", (amount, user_id))
            else:
                cur.execute(
                    """
                    UPDATE users
                    SET last_daily=?, balance=balance+?
                    WHERE id=?
                    """,
                    (now, int(amount), user_id),
                )
                cur.execute("UPDATE users SET total_win = total_win + ? WHERE id=?", (int(amount), user_id))

            cur.execute(
                """
                INSERT INTO transactions(user_id, type, amount, status, meta, created_at)
                VALUES(?,?,?,?,?,?)
                """,
                (
                    user_id,
                    "daily",
                    0 if currency == 'ton' else int(amount),
                    "done",
                    f"daily bonus;currency=ton;reward={amount};amount_ton={amount}" if currency == 'ton' else f"daily bonus;currency=stars;reward={int(amount)}",
                    now,
                ),
            )
            return amount


def set_user_timestamp(user_id, field):
    ensure_user(user_id)
    allowed = {"last_spin_at", "last_invoice_at", "last_withdraw_at"}
    if field not in allowed:
        raise ValueError("invalid field")

    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            cur.execute(f"UPDATE users SET {field}=? WHERE id=?", (int(time.time()), int(user_id)))


def get_user_timestamps(user_id):
    ensure_user(user_id)
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT last_spin_at, last_invoice_at, last_withdraw_at FROM users WHERE id=?",
            (int(user_id),),
        ).fetchone()
        return dict(row) if row else {
            "last_spin_at": 0,
            "last_invoice_at": 0,
            "last_withdraw_at": 0,
        }



__all__ = [
    'add_feed',
    'get_feed_data',
    'top_users',
    'roll_daily_bonus',
    'get_daily_bonus_config',
    'get_next_daily_claim_at',
    'claim_daily',
    'set_user_timestamp',
    'get_user_timestamps',
]
