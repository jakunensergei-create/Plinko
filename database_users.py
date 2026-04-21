import time
from contextlib import closing

from db_sql import sql_in_list, sql_insert_or_ignore
from db_tx import immediate_transaction

def _db():
    import database as database_module
    return database_module


def connect():
    return _db().connect()


def _generate_ref_code():
    return _db()._generate_ref_code()


def display_ton_wallet(wallet):
    return _db().display_ton_wallet(wallet)


def _round_ton(value):
    return _db()._round_ton(value)


def _ensure_gift_withdrawals_schema(cur):
    return _db()._ensure_gift_withdrawals_schema(cur)


def _parse_meta_pairs(meta):
    return _db()._parse_meta_pairs(meta)


def _safe_float(value, default=0.0):
    return _db()._safe_float(value, default)


def _referral_activity_tx_types():
    return _db()._REFERRAL_ACTIVITY_TX_TYPES

import threading

_CACHE_LOCK = threading.RLock()
_BALANCE_CACHE_TTL_SECONDS = 1.0
_PROFILE_CACHE_TTL_SECONDS = 15.0
_PUBLIC_PROFILE_CACHE_TTL_SECONDS = 30.0
_BALANCE_CACHE = {}
_PROFILE_CACHE = {}
_PUBLIC_PROFILE_CACHE = {}


def _cache_get(store, key):
    now = time.time()
    with _CACHE_LOCK:
        entry = store.get(key)
        if not entry:
            return None
        if float(entry.get('expires_at') or 0) <= now:
            store.pop(key, None)
            return None
        return entry.get('value')


def _cache_set(store, key, value, ttl_seconds):
    with _CACHE_LOCK:
        store[key] = {
            'value': value,
            'expires_at': time.time() + max(0.1, float(ttl_seconds or 0)),
        }


def _invalidate_user_caches(user_id):
    uid = int(user_id or 0)
    if uid <= 0:
        return
    with _CACHE_LOCK:
        _BALANCE_CACHE.pop(uid, None)
        _PROFILE_CACHE.pop(uid, None)
        _PUBLIC_PROFILE_CACHE.pop(uid, None)

def ensure_user(user_id):
    user_id = int(user_id)
    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            referral_code = _generate_ref_code()
            cur.execute(
                sql_insert_or_ignore(
                    "users",
                    ("id", "balance", "balance_ton", "last_daily", "total_win", "created_at", "referral_code", "ton_wallet"),
                ),
                (user_id, 0, 0.0, 0, 0, int(time.time()), referral_code, ""),
            )
            cur.execute("SELECT id, referral_code FROM users WHERE id=?", (user_id,))
            row = cur.fetchone()
            if row and not row["referral_code"]:
                cur.execute("UPDATE users SET referral_code=? WHERE id=?", (_generate_ref_code(), user_id))

    return user_id


def mask_user(user_id):
    s = str(int(user_id))
    if len(s) <= 4:
        return f"Игрок • {s[0]}***"
    return f"Игрок • {s[:2]}***{s[-2:]}"


def _clean_tg_value(value, limit=255):
    return str(value or '').strip()[:limit]


def _build_public_user_profile(row_or_dict, user_id=None):
    row = dict(row_or_dict or {})
    uid = int(row.get('id') or row.get('user_id') or user_id or 0)
    username = _clean_tg_value(row.get('username'))
    first_name = _clean_tg_value(row.get('first_name'))
    last_name = _clean_tg_value(row.get('last_name'))
    photo_url = _clean_tg_value(row.get('photo_url'), 1024)
    if username:
        label = f"@{username.lstrip('@')}"
    else:
        full_name = ' '.join(part for part in [first_name, last_name] if part).strip()
        label = full_name or mask_user(uid)
    return {
        'user_id': uid,
        'label': label,
        'username': username,
        'first_name': first_name,
        'last_name': last_name,
        'photo_url': photo_url,
    }


def save_telegram_profile(user_id, tg_user):
    user_id = ensure_user(user_id)
    tg_user = tg_user or {}
    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            cur.execute(
                "UPDATE users SET username=?, first_name=?, last_name=?, photo_url=?, tg_updated_at=? WHERE id=?",
                (
                    _clean_tg_value(tg_user.get('username')),
                    _clean_tg_value(tg_user.get('first_name')),
                    _clean_tg_value(tg_user.get('last_name')),
                    _clean_tg_value(tg_user.get('photo_url'), 1024),
                    int(time.time()),
                    int(user_id),
                ),
            )
    _invalidate_user_caches(user_id)
    return get_public_user_profile(user_id)


def get_public_user_profile(user_id):
    user_id = ensure_user(user_id)
    cached = _cache_get(_PUBLIC_PROFILE_CACHE, int(user_id))
    if cached is not None:
        return dict(cached)
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT id, username, first_name, last_name, photo_url FROM users WHERE id=?",
            (int(user_id),),
        ).fetchone()
    profile = _build_public_user_profile(row, user_id)
    _cache_set(_PUBLIC_PROFILE_CACHE, int(user_id), dict(profile), _PUBLIC_PROFILE_CACHE_TTL_SECONDS)
    return profile


def get_public_user_profiles(user_ids):
    ids = []
    seen = set()
    for value in user_ids or []:
        try:
            uid = int(value)
        except Exception:
            continue
        if uid <= 0 or uid in seen:
            continue
        seen.add(uid)
        ids.append(uid)
    if not ids:
        return {}
    cached_map = {}
    missed_ids = []
    for uid in ids:
        cached = _cache_get(_PUBLIC_PROFILE_CACHE, int(uid))
        if cached is None:
            missed_ids.append(uid)
        else:
            cached_map[int(uid)] = dict(cached)
    if not missed_ids:
        return cached_map
    with closing(connect()) as conn:
        rows = conn.execute(
            f"SELECT id, username, first_name, last_name, photo_url FROM users WHERE {sql_in_list('id', len(missed_ids))}",
            missed_ids,
        ).fetchall()
    for row in rows:
        profile = _build_public_user_profile(row)
        uid = int(row['id'])
        cached_map[uid] = profile
        _cache_set(_PUBLIC_PROFILE_CACHE, uid, dict(profile), _PUBLIC_PROFILE_CACHE_TTL_SECONDS)
    return cached_map


def get_user(user_id):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        row = conn.execute("SELECT balance FROM users WHERE id=?", (user_id,)).fetchone()
        return int(row["balance"]) if row else 0


def should_send_start_welcome(user_id):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        row = conn.execute("SELECT welcome_sent FROM users WHERE id=?", (int(user_id),)).fetchone()
        already_sent = int(row["welcome_sent"] or 0) if row else 0
        return not bool(already_sent)


def mark_start_welcome_sent(user_id):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            cur.execute("UPDATE users SET welcome_sent=1 WHERE id=?", (int(user_id),))
    return True


def get_user_ton_balance(user_id):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        row = conn.execute("SELECT balance_ton FROM users WHERE id=?", (user_id,)).fetchone()
        return _round_ton(row["balance_ton"] if row else 0.0)


def get_user_balances(user_id):
    user_id = ensure_user(user_id)
    cached = _cache_get(_BALANCE_CACHE, int(user_id))
    if cached is not None:
        return dict(cached)
    with closing(connect()) as conn:
        row = conn.execute("SELECT balance, balance_ton FROM users WHERE id=?", (user_id,)).fetchone()
        balances = {
            'stars': int(row['balance']) if row else 0,
            'ton': _round_ton(row['balance_ton'] if row else 0.0),
        }
    _cache_set(_BALANCE_CACHE, int(user_id), dict(balances), _BALANCE_CACHE_TTL_SECONDS)
    return balances


def get_user_profile(user_id):
    user_id = ensure_user(user_id)
    cached = _cache_get(_PROFILE_CACHE, int(user_id))
    if cached is not None:
        return dict(cached)
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT id, balance, balance_ton, referral_code, referrer_id, referral_earnings, referrals_count, ton_wallet, username, first_name, last_name, photo_url
            FROM users
            WHERE id=?
            """,
            (user_id,),
        ).fetchone()
        if not row:
            return None
        profile = dict(row)
        profile["balance_ton"] = _round_ton(profile.get("balance_ton", 0.0))
        profile["ton_wallet"] = display_ton_wallet(profile.get("ton_wallet", ""))
    _cache_set(_PROFILE_CACHE, int(user_id), dict(profile), _PROFILE_CACHE_TTL_SECONDS)
    return profile


def get_user_ton_wallet(user_id):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        row = conn.execute("SELECT ton_wallet FROM users WHERE id=?", (user_id,)).fetchone()
        return display_ton_wallet(row["ton_wallet"] if row else "")


def set_user_ton_wallet(user_id, wallet):
    user_id = ensure_user(user_id)
    wallet = display_ton_wallet(wallet)

    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            cur.execute("UPDATE users SET ton_wallet=? WHERE id=?", (wallet, user_id))
    _invalidate_user_caches(user_id)

    try:
        _db().refresh_referral_statuses_for_user(user_id)
    except Exception:
        pass

    return wallet


def update_balance(user_id, amount, currency='stars'):
    user_id = ensure_user(user_id)
    currency = 'ton' if str(currency or '').lower() == 'ton' else 'stars'

    if currency == 'ton':
        amount = _round_ton(amount)
    else:
        amount = int(amount)

    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            if currency == 'ton':
                if amount < 0:
                    cur.execute(
                        """
                        UPDATE users
                        SET balance_ton = ROUND(balance_ton + ?, 6)
                        WHERE id=? AND balance_ton >= ?
                        """,
                        (amount, user_id, abs(amount)),
                    )
                    if cur.rowcount == 0:
                        return False
                else:
                    cur.execute("UPDATE users SET balance_ton = ROUND(balance_ton + ?, 6) WHERE id=?", (amount, user_id))
                _invalidate_user_caches(user_id)
                return True

            if amount < 0:
                cur.execute(
                    """
                    UPDATE users
                    SET balance = balance + ?
                    WHERE id=? AND balance >= ?
                    """,
                    (amount, user_id, abs(amount)),
                )
                if cur.rowcount == 0:
                    return False
            else:
                cur.execute("UPDATE users SET balance = balance + ? WHERE id=?", (amount, user_id))

            if amount > 0:
                cur.execute("UPDATE users SET total_win = total_win + ? WHERE id=?", (amount, user_id))

            _invalidate_user_caches(user_id)
            return True


def add_transaction(user_id, tx_type, amount, status="done", meta="", currency='stars'):
    user_id = ensure_user(user_id)
    tx_type = str(tx_type or '')
    currency = 'ton' if str(currency or '').lower() == 'ton' else 'stars'
    amount_ton = _round_ton(amount) if currency == 'ton' else 0.0
    amount_stars = int(amount) if currency != 'ton' else 0
    legacy_amount = int(amount_stars if currency != 'ton' else 0)
    meta_text = str(meta or '')
    if currency == 'ton' and 'amount_ton=' not in meta_text:
        meta_text = (meta_text + ';' if meta_text else '') + f'currency=ton;amount_ton={amount_ton}'
    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            _ensure_gift_withdrawals_schema(cur)
            cur.execute(
                "INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)",
                (int(user_id), tx_type, legacy_amount, str(status), meta_text, int(time.time())),
            )

        if str(status) == "done" and tx_type in _referral_activity_tx_types():
            try:
                process_referral_milestone_rewards_for_referred(user_id)
            except Exception:
                pass


def apply_atomic_balance_tx_ledger(
    user_id,
    *,
    balance_amount,
    balance_currency='stars',
    tx_type='',
    tx_amount=None,
    tx_status='done',
    tx_meta='',
    tx_currency=None,
    ledger_from_user_id=None,
    ledger_to_user_id=None,
    ledger_amount=0,
    ledger_currency='stars',
    ledger_entry_group='',
    ledger_reference_type='',
    ledger_reference_id=0,
    ledger_meta='',
    gift_code='',
    gift_name='',
    gift_qty_delta=0,
    gift_stars_value=0,
    gift_id='',
    created_at=None,
):
    user_id = ensure_user(user_id)
    db_module = _db()
    balance_currency = 'ton' if str(balance_currency or '').lower() == 'ton' else 'stars'
    tx_currency = 'ton' if str(tx_currency or balance_currency).lower() == 'ton' else 'stars'
    tx_type = str(tx_type or '')
    now = int(created_at or 0) or int(time.time())

    if balance_currency == 'ton':
        normalized_balance_amount = _round_ton(balance_amount)
    else:
        normalized_balance_amount = int(balance_amount)

    if tx_amount is None:
        tx_amount = normalized_balance_amount
    if tx_currency == 'ton':
        tx_amount_ton = _round_ton(tx_amount)
        tx_amount_stars = 0
        tx_legacy_amount = 0
    else:
        tx_amount_ton = 0.0
        tx_amount_stars = int(tx_amount)
        tx_legacy_amount = int(tx_amount_stars)

    tx_meta_text = str(tx_meta or '')
    if tx_currency == 'ton' and 'amount_ton=' not in tx_meta_text:
        tx_meta_text = (tx_meta_text + ';' if tx_meta_text else '') + f'currency=ton;amount_ton={tx_amount_ton}'

    ledger_value = _round_ton(ledger_amount) if str(ledger_currency or '').lower() == 'ton' else int(ledger_amount or 0)
    ledger_from = int(user_id if ledger_from_user_id is None else ledger_from_user_id)
    ledger_to = int(ledger_to_user_id if ledger_to_user_id is not None else 0)
    gift_code = str(gift_code or '').strip()
    gift_name = str(gift_name or '').strip()
    gift_qty_delta = int(gift_qty_delta or 0)
    gift_stars_value = max(0, int(gift_stars_value or 0))
    gift_id = str(gift_id or '').strip()
    if gift_qty_delta != 0 and not gift_code:
        gift_code = db_module._gift_code_from_name(gift_name)
    if gift_qty_delta != 0 and not gift_name:
        gift_name = gift_code

    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            _ensure_gift_withdrawals_schema(cur)
            if normalized_balance_amount != 0:
                if balance_currency == 'ton':
                    if normalized_balance_amount < 0:
                        cur.execute(
                            """
                            UPDATE users
                            SET balance_ton = ROUND(balance_ton + ?, 6)
                            WHERE id=? AND balance_ton >= ?
                            """,
                            (normalized_balance_amount, user_id, abs(normalized_balance_amount)),
                        )
                        if cur.rowcount == 0:
                            return False
                    else:
                        cur.execute("UPDATE users SET balance_ton = ROUND(balance_ton + ?, 6) WHERE id=?", (normalized_balance_amount, user_id))
                else:
                    if normalized_balance_amount < 0:
                        cur.execute(
                            """
                            UPDATE users
                            SET balance = balance + ?
                            WHERE id=? AND balance >= ?
                            """,
                            (normalized_balance_amount, user_id, abs(normalized_balance_amount)),
                        )
                        if cur.rowcount == 0:
                            return False
                    else:
                        cur.execute("UPDATE users SET balance = balance + ? WHERE id=?", (normalized_balance_amount, user_id))
                    if normalized_balance_amount > 0:
                        cur.execute("UPDATE users SET total_win = total_win + ? WHERE id=?", (normalized_balance_amount, user_id))

            if gift_qty_delta != 0:
                gift_row = cur.execute(
                    "SELECT id, qty, stars_value, gift_name FROM gift_inventory WHERE user_id=? AND gift_code=?",
                    (int(user_id), gift_code),
                ).fetchone()
                if gift_row:
                    new_qty = int(gift_row["qty"] or 0) + gift_qty_delta
                    if new_qty < 0:
                        return False
                    next_stars_value = gift_stars_value if gift_stars_value > 0 else int(gift_row["stars_value"] or 0)
                    if db_module._has_column(cur, "gift_inventory", "title"):
                        cur.execute(
                            "UPDATE gift_inventory SET qty=?, gift_name=?, title=?, stars_value=?, updated_at=? WHERE id=?",
                            (
                                new_qty,
                                gift_name or str(gift_row["gift_name"] or gift_code),
                                db_module._legacy_gift_title(gift_name, gift_code),
                                next_stars_value,
                                now,
                                int(gift_row["id"]),
                            ),
                        )
                    else:
                        cur.execute(
                            "UPDATE gift_inventory SET qty=?, gift_name=?, stars_value=?, updated_at=? WHERE id=?",
                            (
                                new_qty,
                                gift_name or str(gift_row["gift_name"] or gift_code),
                                next_stars_value,
                                now,
                                int(gift_row["id"]),
                            ),
                        )
                else:
                    if gift_qty_delta < 0:
                        return False
                    db_module._insert_gift_inventory_row(
                        cur,
                        int(user_id),
                        gift_code,
                        gift_name or gift_code,
                        int(gift_qty_delta),
                        int(gift_stars_value),
                        now,
                        gift_id=gift_id,
                    )

            cur.execute(
                "INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)",
                (int(user_id), tx_type, tx_legacy_amount, str(tx_status), tx_meta_text, now),
            )

            if float(ledger_value or 0) > 0 and ledger_from != ledger_to:
                db_module.record_double_entry_transfer(
                    cur=cur,
                    from_user_id=ledger_from,
                    to_user_id=ledger_to,
                    amount=ledger_value,
                    currency=ledger_currency,
                    entry_group=str(ledger_entry_group or ''),
                    reference_type=str(ledger_reference_type or ''),
                    reference_id=int(ledger_reference_id or 0),
                    meta=str(ledger_meta or ''),
                    created_at=now,
                )

    _invalidate_user_caches(user_id)
    if str(tx_status) == "done" and tx_type in _referral_activity_tx_types():
        try:
            process_referral_milestone_rewards_for_referred(user_id)
        except Exception:
            pass
    return True


def get_transactions(user_id, limit=20):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_gift_withdrawals_schema(cur)
        rows = conn.execute(
            """
            SELECT type, amount, status, meta, created_at
            FROM transactions
            WHERE user_id=?
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, int(limit)),
        ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            meta = _parse_meta_pairs(item.get('meta'))
            currency = 'ton' if str(meta.get('currency') or '') == 'ton' or 'amount_ton' in meta else 'stars'
            amount_ton = 0.0
            amount_stars = int(item.get('amount') or 0)
            if currency == 'ton':
                amount_ton = _safe_float(meta.get('amount_ton', 0.0))
                if amount_ton == 0.0 and 'payout_ton' in meta and str(item.get('type') or '') in {'crash_cashout', 'crash_result'}:
                    amount_ton = _safe_float(meta.get('payout_ton', 0.0))
                if amount_ton == 0.0 and 'bet_ton' in meta and amount_stars <= 0:
                    amount_ton = -abs(_safe_float(meta.get('bet_ton', 0.0)))
                if amount_ton == 0.0 and str(item.get('type') or '') == 'promo':
                    amount_ton = _safe_float(meta.get('ton', 0.0))
            item['currency'] = currency
            item['amount_stars'] = amount_stars
            item['amount_ton'] = _round_ton(amount_ton)
            items.append(item)
        for item in items:
            item["wallet"] = display_ton_wallet(item.get("wallet", ""))
        return items




__all__ = [
    'ensure_user',
    'mask_user',
    'save_telegram_profile',
    'get_public_user_profile',
    'get_public_user_profiles',
    'get_user',
    'should_send_start_welcome',
    'mark_start_welcome_sent',
    'get_user_ton_balance',
    'get_user_balances',
    'get_user_profile',
    'get_user_ton_wallet',
    'set_user_ton_wallet',
    'update_balance',
    'add_transaction',
    'apply_atomic_balance_tx_ledger',
    'get_transactions',
]
