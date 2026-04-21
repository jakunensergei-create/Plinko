import copy
import json
import time
import hashlib
from contextlib import closing
from secrets import SystemRandom, token_hex

from config import (
    PVP_FEE_PERCENT,
    PVP_MIN_PLAYERS,
    PVP_ROUND_DURATION_SECONDS,
    PVP_UI_COUNTDOWN_INTERVAL_MS,
    PVP_UI_HISTORY_CACHE_TTL_MS,
    PVP_UI_HISTORY_LIMIT,
    PVP_UI_INVENTORY_CACHE_TTL_MS,
    PVP_UI_INVENTORY_SYNC_DELAY_MS,
    PVP_UI_POLL_MS,
    PVP_UI_RESULT_RESET_MS,
    PVP_UI_SPIN_START_DELAY_MS,
    PVP_UI_STATE_REFRESH_MIN_GAP_MS,
    PVP_UI_WIN_MODAL_DELAY_MS,
    get_stars_per_ton,
)
from db_ddl import ddl_auto_pk
from db_runtime import get_database_runtime
from database import (
    add_abuse_event,
    connect,
    ensure_user,
    mask_user,
    get_public_user_profiles,
    get_user_balances,
    has_recent_abuse_event,
    award_referral_loss_ton,
    record_double_entry_transfer,
    record_pvp_fee_ledger,
    process_referral_milestone_rewards_for_referred,
)
from database_staking import credit_pvp_fee_to_staking_bank
from store_service import create_store_listing

_rng = SystemRandom()
_PVP_PLAYERS_CACHE = {
    'signature': None,
    'players': None,
}
_PVP_FINISHED_ROUND_CACHE = {
    'signature': None,
    'result': None,
}


def _pvp_parse_result_meta(value):
    parsed = _parse_json(value, {})
    return parsed if isinstance(parsed, dict) else {}


def _pvp_seed_commit(seed):
    return hashlib.sha256(f"pvp_seed:{str(seed or '')}".encode("utf-8")).hexdigest()


def _pvp_pick_ticket(round_id, total_tickets, seed):
    total_tickets = max(1, int(total_tickets or 1))
    payload = f"pvp_ticket:{int(round_id)}:{total_tickets}:{str(seed or '')}"
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    number = int.from_bytes(digest, "big", signed=False)
    return int(number % total_tickets) + 1


def _now() -> int:
    return int(time.time())


def _begin_write(cur):
    engine = str(get_database_runtime().engine or "sqlite").strip().lower()
    cur.execute("BEGIN IMMEDIATE" if engine == "sqlite" else "BEGIN")


def _invalidate_user_caches(user_id):
    try:
        from database_users import _invalidate_user_caches as invalidate
    except Exception:
        return
    invalidate(user_id)


def _ensure_pvp_schema(cur):
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS pvp_rounds(
            id {ddl_auto_pk()},
            status TEXT NOT NULL DEFAULT 'waiting',
            total_tickets INTEGER NOT NULL DEFAULT 0,
            total_stars INTEGER NOT NULL DEFAULT 0,
            fee_percent REAL NOT NULL DEFAULT 0.05,
            min_players INTEGER NOT NULL DEFAULT 2,
            winner_user_id BIGINT DEFAULT 0,
            winner_entry_id INTEGER DEFAULT 0,
            winner_ticket INTEGER DEFAULT 0,
            prize_stars INTEGER NOT NULL DEFAULT 0,
            fee_stars INTEGER NOT NULL DEFAULT 0,
            started_at INTEGER NOT NULL DEFAULT 0,
            expires_at INTEGER NOT NULL DEFAULT 0,
            spin_started_at INTEGER NOT NULL DEFAULT 0,
            finished_at INTEGER NOT NULL DEFAULT 0,
            result_meta TEXT DEFAULT ''
        )
        """
    )
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS pvp_entries(
            id {ddl_auto_pk()},
            round_id INTEGER NOT NULL,
            user_id BIGINT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'stars',
            amount_stars INTEGER NOT NULL DEFAULT 0,
            amount_ton REAL NOT NULL DEFAULT 0,
            gift_code TEXT DEFAULT '',
            gift_name TEXT DEFAULT '',
            gift_stars_value INTEGER NOT NULL DEFAULT 0,
            gift_image_url TEXT DEFAULT '',
            event_payload_raw TEXT DEFAULT '',
            tickets INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active',
            created_at INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    engine = str(get_database_runtime().engine or "sqlite").strip().lower()
    for name, ddl in (("gift_image_url", "TEXT DEFAULT ''"), ("event_payload_raw", "TEXT DEFAULT ''")):
        try:
            if engine == "postgresql":
                cur.execute(f"ALTER TABLE pvp_entries ADD COLUMN IF NOT EXISTS {name} {ddl}")
            else:
                cur.execute(f"ALTER TABLE pvp_entries ADD COLUMN {name} {ddl}")
        except Exception:
            pass
    cur.execute("CREATE INDEX IF NOT EXISTS idx_pvp_rounds_status_expires ON pvp_rounds(status, expires_at)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_pvp_entries_round_id ON pvp_entries(round_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_pvp_entries_user_id ON pvp_entries(user_id)")


def _round_row_to_dict(row):
    return dict(row) if row else {}


def _parse_json(value, default):
    raw = str(value or '').strip()
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _get_open_round(cur):
    return cur.execute(
        "SELECT * FROM pvp_rounds WHERE status='waiting' ORDER BY id DESC LIMIT 1"
    ).fetchone()



def _create_round(cur, *, fee_percent=None, min_players=None, duration_seconds=None):
    fee_percent = float(PVP_FEE_PERCENT if fee_percent is None else fee_percent)
    min_players = int(PVP_MIN_PLAYERS if min_players is None else min_players)
    insert_sql = """
        INSERT INTO pvp_rounds(status, total_tickets, total_stars, fee_percent, min_players, started_at, expires_at)
        VALUES('waiting', 0, 0, ?, ?, 0, 0)
        """
    params = (fee_percent, min_players)
    if str(get_database_runtime().engine or "sqlite").strip().lower() == "postgresql":
        row = cur.execute(insert_sql + " RETURNING id", params).fetchone()
        round_id = int(row[0] if row else 0)
    else:
        cur.execute(insert_sql, params)
        round_id = int(cur.lastrowid or 0)
    return cur.execute("SELECT * FROM pvp_rounds WHERE id=?", (round_id,)).fetchone()



def _get_or_create_open_round(cur):
    row = _get_open_round(cur)
    return row if row else _create_round(cur)



def _list_round_entries(cur, round_id):
    rows = cur.execute(
        "SELECT * FROM pvp_entries WHERE round_id=? ORDER BY id ASC",
        (int(round_id),),
    ).fetchall()
    return [dict(row) for row in rows]


def _find_linked_user_ids_in_round(cur, user_id, other_user_ids, *, seconds=2592000):
    user_id = int(user_id or 0)
    candidate_ids = sorted({int(item or 0) for item in (other_user_ids or []) if int(item or 0) > 0 and int(item or 0) != user_id})
    if user_id <= 0 or not candidate_ids:
        return set()
    placeholders = ",".join("?" for _ in candidate_ids)
    threshold = max(0, int(_now()) - max(0, int(seconds or 0)))
    rows = cur.execute(
        f"""
        SELECT DISTINCT d2.user_id
        FROM device_links d1
        JOIN device_links d2 ON d1.fingerprint = d2.fingerprint
        WHERE d1.user_id=?
          AND d2.user_id IN ({placeholders})
          AND d1.last_seen>=?
          AND d2.last_seen>=?
        """,
        (user_id, *candidate_ids, threshold, threshold),
    ).fetchall()
    return {int(row[0] if not isinstance(row, dict) else row["user_id"]) for row in (rows or [])}


def _count_recent_head_to_head_rounds(cur, user_a, user_b, *, seconds=86400):
    user_a = int(user_a or 0)
    user_b = int(user_b or 0)
    if user_a <= 0 or user_b <= 0 or user_a == user_b:
        return 0
    threshold = max(0, int(_now()) - max(0, int(seconds or 0)))
    rows = cur.execute(
        """
        SELECT round_id, COUNT(DISTINCT user_id) AS players_count
        FROM pvp_entries
        WHERE created_at>=?
          AND user_id IN (?, ?)
          AND round_id IN (
              SELECT id
              FROM pvp_rounds
              WHERE status='finished' AND finished_at>=?
          )
        GROUP BY round_id
        HAVING COUNT(DISTINCT user_id)=2
        """,
        (threshold, user_a, user_b, threshold),
    ).fetchall()
    return len(rows or [])


def _flag_repeated_pvp_pair(cur, user_ids, *, round_id, threshold_rounds=5, window_seconds=86400):
    participants = sorted({int(item or 0) for item in (user_ids or []) if int(item or 0) > 0})
    if len(participants) != 2:
        return
    user_a, user_b = participants
    rounds_count = _count_recent_head_to_head_rounds(cur, user_a, user_b, seconds=window_seconds)
    if rounds_count < max(2, int(threshold_rounds or 5)):
        return
    meta = f"round_id={int(round_id)};pair={user_a},{user_b};rounds_24h={int(rounds_count)}"
    for user_id in participants:
        if has_recent_abuse_event(user_id, "pvp_pair_repeat", seconds=3600):
            continue
        add_abuse_event(user_id, "pvp_pair_repeat", 12, meta=meta)



def _increment_gift(cur, user_id, gift_code, gift_name, stars_value, qty_delta):
    user_id = int(user_id)
    gift_code = str(gift_code or '').strip()
    gift_name = str(gift_name or gift_code).strip() or gift_code or 'NFT'
    stars_value = max(0, int(stars_value or 0))
    qty_delta = int(qty_delta or 0)
    if not gift_code or qty_delta == 0:
        return False
    now = _now()
    row = cur.execute(
        'SELECT id, qty FROM gift_inventory WHERE user_id=? AND gift_code=?',
        (user_id, gift_code),
    ).fetchone()
    if row:
        next_qty = int(row['qty'] or 0) + qty_delta
        if next_qty < 0:
            return False
        cur.execute(
            'UPDATE gift_inventory SET qty=?, gift_name=?, stars_value=?, updated_at=? WHERE id=?',
            (next_qty, gift_name, stars_value, now, int(row['id'])),
        )
        return True
    if qty_delta < 0:
        return False
    cur.execute(
        'INSERT INTO gift_inventory(user_id, gift_code, gift_name, qty, stars_value, created_at, updated_at) VALUES(?,?,?,?,?,?,?)',
        (user_id, gift_code, gift_name, qty_delta, stars_value, now, now),
    )
    return True



def _credit_stars(cur, user_id, amount):
    amount = int(amount or 0)
    if amount <= 0:
        return
    cur.execute('UPDATE users SET balance = balance + ?, total_win = total_win + ? WHERE id=?', (amount, amount, int(user_id)))
    _invalidate_user_caches(user_id)



def _credit_ton(cur, user_id, amount):
    amount = round(float(amount or 0), 6)
    if amount <= 0:
        return
    cur.execute('UPDATE users SET balance_ton = ROUND(balance_ton + ?, 6) WHERE id=?', (amount, int(user_id)))
    _invalidate_user_caches(user_id)



def _debit_stars(cur, user_id, amount):
    amount = int(amount or 0)
    if amount <= 0:
        return False
    cur.execute(
        'UPDATE users SET balance = balance - ? WHERE id=? AND balance >= ?',
        (amount, int(user_id), amount),
    )
    success = cur.rowcount > 0
    if success:
        _invalidate_user_caches(user_id)
    return success



def _debit_ton(cur, user_id, amount):
    amount = round(float(amount or 0), 6)
    if amount <= 0:
        return False
    cur.execute(
        'UPDATE users SET balance_ton = ROUND(balance_ton - ?, 6) WHERE id=? AND balance_ton >= ?',
        (amount, int(user_id), amount),
    )
    success = cur.rowcount > 0
    if success:
        _invalidate_user_caches(user_id)
    return success



def _add_tx(cur, user_id, tx_type, amount, meta='', currency='stars'):
    currency = 'ton' if str(currency or '').lower() == 'ton' else 'stars'
    stored_amount = 0 if currency == 'ton' else int(round(float(amount or 0)))
    meta = str(meta or '')
    if currency == 'ton':
        meta = (meta + ';' if meta else '') + f'currency=ton;amount_ton={round(float(amount or 0), 6)}'
    cur.execute(
        'INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)',
        (int(user_id), str(tx_type), stored_amount, 'done', meta, _now()),
    )



def _add_feed(cur, user_id, multiplier, win):
    cur.execute(
        'INSERT INTO feed(user_id, multiplier, win, created) VALUES(?,?,?,?)',
        (int(user_id), float(multiplier), int(win), _now()),
    )



def _entry_stars_equiv(item):
    currency = str((item or {}).get('currency') or 'stars').lower()
    amount_stars = int((item or {}).get('amount_stars') or 0)
    if currency == 'ton':
        amount_ton = float((item or {}).get('amount_ton') or 0.0)
        if amount_stars > 0:
            return amount_stars
        try:
            rate = float(get_stars_per_ton() or 0)
        except Exception:
            rate = 0.0
        if rate > 0 and amount_ton > 0:
            return max(1, int(round(amount_ton * rate)))
        return max(1, int((item or {}).get('tickets') or 0)) if amount_ton > 0 else 0
    return amount_stars


def _stars_rate_value():
    try:
        return max(1.0, float(get_stars_per_ton() or 0.0))
    except Exception:
        return 1.0


def _stars_to_ton_amount(stars_value):
    stars = max(0, int(stars_value or 0))
    rate = _stars_rate_value()
    if stars <= 0 or rate <= 0:
        return 0.0
    return round(stars / rate, 6)


def _nft_entry_ton_value(item):
    ton_value = round(float((item or {}).get('amount_ton') or 0.0), 6)
    if ton_value > 0:
        return ton_value
    return _stars_to_ton_amount((item or {}).get('gift_stars_value') or (item or {}).get('amount_stars') or 0)


def _nft_payload_from_entry(item):
    payload = {
        'gift_code': str((item or {}).get('gift_code') or ''),
        'gift_name': str((item or {}).get('gift_name') or (item or {}).get('gift_code') or 'NFT'),
        'stars_value': int((item or {}).get('gift_stars_value') or 0),
        'ton_value': _nft_entry_ton_value(item),
        'gift_image_url': str((item or {}).get('gift_image_url') or ''),
        'event_payload_raw': str((item or {}).get('event_payload_raw') or ''),
    }
    return payload


def _entry_tickets(item):
    tickets = int((item or {}).get('tickets') or 0)
    if tickets > 0:
        return tickets
    stars_equiv = _entry_stars_equiv(item)
    return max(1, stars_equiv) if stars_equiv > 0 else 0


def _count_unique_players(entries):
    return len({int(row.get('user_id') or 0) for row in entries if _entry_tickets(row) > 0})



def _ensure_round_timer(cur, round_row, entries, *, duration_seconds=None):
    duration_seconds = int(PVP_ROUND_DURATION_SECONDS if duration_seconds is None else duration_seconds)
    round_id = int(round_row['id'])
    unique_players = _count_unique_players(entries)
    min_players = int(round_row['min_players'] or PVP_MIN_PLAYERS)
    started_at = int(round_row['started_at'] or 0)
    expires_at = int(round_row['expires_at'] or 0)
    now = _now()

    if unique_players >= min_players:
        if started_at <= 0:
            fair_seed = token_hex(16)
            fair_commit = _pvp_seed_commit(fair_seed)
            current_meta = _pvp_parse_result_meta(round_row.get('result_meta'))
            fair_meta = {
                'seed': fair_seed,
                'commit': fair_commit,
            }
            current_meta['fair'] = fair_meta
            cur.execute(
                'UPDATE pvp_rounds SET started_at=?, expires_at=?, result_meta=? WHERE id=?',
                (now, now + max(5, duration_seconds), json.dumps(current_meta, ensure_ascii=False), round_id),
            )
    else:
        if started_at != 0 or expires_at != 0:
            cur.execute(
                'UPDATE pvp_rounds SET started_at=0, expires_at=0, result_meta=? WHERE id=?',
                (json.dumps({}, ensure_ascii=False), round_id),
            )



def _describe_player_item(item):
    currency = str(item.get('currency') or 'stars')
    if currency == 'nft':
        amount_ton = round(float(item.get('amount_ton') or 0.0), 6)
        if amount_ton > 0:
            return f"{item.get('gift_name') or 'NFT'} ({amount_ton:.3f} TON)"
        return f"{item.get('gift_name') or 'NFT'} ({int(item.get('gift_stars_value') or 0)} Stars)"
    if currency == 'ton':
        return f"{float(item.get('amount_ton') or 0):.3f}".rstrip('0').rstrip('.') + ' TON'
    return f"{int(item.get('amount_stars') or 0)} Stars"



def _describe_player_group(group):
    items = list(group.get('items') or [])
    if not items:
        return 'Без ставок'
    merged = []
    merged_index = {}
    for item in items:
        currency = str(item.get('currency') or 'stars')
        if currency == 'nft':
            key = ('nft', str(item.get('gift_code') or ''), str(item.get('gift_name') or 'NFT'))
        elif currency == 'ton':
            key = ('ton',)
        else:
            key = ('stars',)
        if key not in merged_index:
            clone = dict(item)
            merged_index[key] = len(merged)
            merged.append(clone)
            continue
        target = merged[merged_index[key]]
        target['amount_stars'] = int(target.get('amount_stars') or 0) + int(item.get('amount_stars') or 0)
        target['amount_ton'] = round(float(target.get('amount_ton') or 0.0) + float(item.get('amount_ton') or 0.0), 6)
        target['gift_stars_value'] = int(target.get('gift_stars_value') or 0) + int(item.get('gift_stars_value') or 0)
        target['tickets'] = int(target.get('tickets') or 0) + int(item.get('tickets') or 0)
    parts = [_describe_player_item(item) for item in merged]
    return ' + '.join(parts) if parts else 'Без ставок'



def _build_player_groups(entries, viewer_user_id=0, profiles=None):
    viewer_user_id = int(viewer_user_id or 0)
    groups = {}
    order = []
    profiles = profiles or get_public_user_profiles([int((row or {}).get('user_id') or 0) for row in entries])
    for row in entries:
        user_id = int(row.get('user_id') or 0)
        if user_id not in groups:
            profile = profiles.get(user_id) or {}
            groups[user_id] = {
                'id': user_id,
                'user_id': user_id,
                'label': 'Вы' if viewer_user_id and user_id == viewer_user_id else (profile.get('label') or mask_user(user_id)),
                'display_name': profile.get('label') or mask_user(user_id),
                'username': profile.get('username') or '',
                'first_name': profile.get('first_name') or '',
                'last_name': profile.get('last_name') or '',
                'photo_url': profile.get('photo_url') or '',
                'tickets': 0,
                'amount_stars': 0,
                'amount_ton': 0.0,
                'nft_count': 0,
                'entries_count': 0,
                'currencies': [],
                'items': [],
                'is_self': bool(viewer_user_id and user_id == viewer_user_id),
            }
            order.append(user_id)
        group = groups[user_id]
        currency = str(row.get('currency') or 'stars')
        group['tickets'] += _entry_tickets(row)
        group['amount_stars'] += _entry_stars_equiv(row)
        group['amount_ton'] += float(row.get('amount_ton') or 0)
        group['entries_count'] += 1
        if currency == 'nft':
            group['nft_count'] += 1
        if currency not in group['currencies']:
            group['currencies'].append(currency)
        group['items'].append({
            'id': int(row.get('id') or 0),
            'currency': currency,
            'amount_stars': _entry_stars_equiv(row),
            'amount_ton': float(row.get('amount_ton') or 0),
            'gift_code': str(row.get('gift_code') or ''),
            'gift_name': str(row.get('gift_name') or ''),
            'gift_stars_value': int(row.get('gift_stars_value') or 0),
            'tickets': _entry_tickets(row),
            'created_at': int(row.get('created_at') or 0),
        })

    result = [groups[user_id] for user_id in order]
    total = sum(int(item['tickets']) for item in result) or 1
    for group in result:
        group['chance'] = round((int(group['tickets']) / total) * 100, 4)
        group['description'] = _describe_player_group(group)
    return result


def _players_signature(entries, viewer_user_id=0):
    return (
        int(viewer_user_id or 0),
        tuple(
            (
                int(row.get('id') or 0),
                int(row.get('user_id') or 0),
                str(row.get('currency') or 'stars'),
                int(row.get('amount_stars') or 0),
                round(float(row.get('amount_ton') or 0.0), 6),
                str(row.get('gift_code') or ''),
                str(row.get('gift_name') or ''),
                int(row.get('gift_stars_value') or 0),
                int(row.get('tickets') or 0),
                int(row.get('created_at') or 0),
            )
            for row in (entries or [])
        ),
    )


def _build_player_groups_cached(entries, viewer_user_id=0):
    signature = _players_signature(entries, viewer_user_id)
    if _PVP_PLAYERS_CACHE.get('signature') == signature and _PVP_PLAYERS_CACHE.get('players') is not None:
        return [dict(player) for player in (_PVP_PLAYERS_CACHE.get('players') or [])]
    players = _build_player_groups(entries, viewer_user_id)
    _PVP_PLAYERS_CACHE['signature'] = signature
    _PVP_PLAYERS_CACHE['players'] = [dict(player) for player in players]
    return players


def _viewer_group_from_players(player_groups, viewer_user_id=0):
    viewer_user_id = int(viewer_user_id or 0)
    if viewer_user_id <= 0:
        return None
    for player in player_groups or []:
        if int((player or {}).get('user_id') or 0) == viewer_user_id:
            return player
    return None


def _finished_round_signature(round_row, entries):
    row = _round_row_to_dict(round_row)
    return (
        int(row.get('id') or 0),
        int(row.get('finished_at') or 0),
        int(row.get('winner_user_id') or 0),
        str(row.get('result_meta') or ''),
        _players_signature(entries, 0),
    )


def _decorate_finished_round_base(round_row, entries):
    result = _round_row_to_dict(round_row)
    result['result_meta'] = _parse_json(result.get('result_meta'), {})
    result['players'] = _build_player_groups(entries, 0)
    summary = _summarize_entries(entries, 0, player_groups=result['players'])
    result['summary'] = {
        'bank_type': summary['bank_type'],
        'total_stars_equiv': summary['total_stars_equiv'],
        'total_stars_only': summary['total_stars_only'],
        'total_ton': summary['total_ton'],
        'total_nft': summary['total_nft'],
        'currencies': summary['currencies'],
    }
    result['viewer_bet'] = None
    result['is_winner'] = False
    return result


def _get_finished_round_base_cached(round_row, entries):
    signature = _finished_round_signature(round_row, entries)
    if _PVP_FINISHED_ROUND_CACHE.get('signature') == signature and _PVP_FINISHED_ROUND_CACHE.get('result') is not None:
        return copy.deepcopy(_PVP_FINISHED_ROUND_CACHE['result'])
    result = _decorate_finished_round_base(round_row, entries)
    _PVP_FINISHED_ROUND_CACHE['signature'] = signature
    _PVP_FINISHED_ROUND_CACHE['result'] = copy.deepcopy(result)
    return result



def _summarize_entries(entries, viewer_user_id=0, player_groups=None):
    entries = [dict(item) for item in (entries or [])]
    total_tickets = sum(_entry_tickets(item) for item in entries)
    total_stars_equiv = sum(_entry_stars_equiv(item) for item in entries)
    total_stars_only = sum(int(item.get('amount_stars') or 0) for item in entries if str(item.get('currency') or '') == 'stars')
    total_ton = round(sum(float(item.get('amount_ton') or 0) for item in entries if str(item.get('currency') or '') == 'ton'), 6)
    nft_count = sum(1 for item in entries if str(item.get('currency') or '') == 'nft')
    currencies = []
    for item in entries:
        cur = str(item.get('currency') or 'stars')
        if cur not in currencies:
            currencies.append(cur)
    bank_type = currencies[0] if len(currencies) == 1 else ('mixed' if currencies else 'stars')
    viewer_group = _viewer_group_from_players(player_groups, viewer_user_id)
    if viewer_group is None and int(viewer_user_id or 0) > 0:
        viewer_items = [item for item in entries if int(item.get('user_id') or 0) == int(viewer_user_id or 0)]
        viewer_group = _build_player_groups(viewer_items, viewer_user_id)[0] if viewer_items else None
    return {
        'total_tickets': int(total_tickets),
        'total_stars_equiv': int(total_stars_equiv),
        'total_stars_only': int(total_stars_only),
        'total_ton': float(total_ton),
        'total_nft': int(nft_count),
        'bank_type': bank_type,
        'currencies': currencies,
        'viewer_bet': viewer_group,
    }



def _finish_round(cur, round_row):
    round_id = int(round_row['id'])
    entries = _list_round_entries(cur, round_id)
    active_entries = [row for row in entries if int(row.get('tickets') or 0) > 0]
    unique_players = _count_unique_players(active_entries)
    if unique_players < int(round_row['min_players'] or PVP_MIN_PLAYERS):
        return None
    participant_user_ids = {int(row.get('user_id') or 0) for row in active_entries if int(row.get('user_id') or 0) > 0}

    summary = _summarize_entries(active_entries)
    total_tickets = int(summary['total_tickets'])
    total_stars_equiv = int(summary['total_stars_equiv'])
    if total_tickets <= 0:
        return None

    round_meta = _pvp_parse_result_meta(round_row.get('result_meta'))
    fair_meta = round_meta.get('fair') if isinstance(round_meta.get('fair'), dict) else {}
    fair_seed = str(fair_meta.get('seed') or token_hex(16))
    fair_commit = str(fair_meta.get('commit') or _pvp_seed_commit(fair_seed))
    ticket = _pvp_pick_ticket(round_id, total_tickets, fair_seed)
    cursor = 0
    winner_entry = active_entries[-1]
    for row in active_entries:
        cursor += _entry_tickets(row)
        if ticket <= cursor:
            winner_entry = row
            break

    winner_user_id = int(winner_entry['user_id'])
    profiles = get_public_user_profiles([int(row.get('user_id') or 0) for row in active_entries])
    grouped_players = _build_player_groups(active_entries, profiles=profiles)
    winner_group = next((item for item in grouped_players if int(item['user_id']) == winner_user_id), None) or grouped_players[0]

    winner_group_stars = int(winner_group.get('amount_stars') or 0)
    winner_group_ton = round(float(winner_group.get('amount_ton') or 0), 6)
    winner_star_entries = [item for item in active_entries if int(item.get('user_id') or 0) == winner_user_id and str(item.get('currency') or '') == 'stars']
    winner_ton_entries = [item for item in active_entries if int(item.get('user_id') or 0) == winner_user_id and str(item.get('currency') or '') == 'ton']
    total_stars_only_pool = sum(int(item.get('amount_stars') or 0) for item in active_entries if str(item.get('currency') or '') == 'stars')
    total_ton_only_pool = round(sum(float(item.get('amount_ton') or 0) for item in active_entries if str(item.get('currency') or '') == 'ton'), 6)
    winner_own_stars = sum(int(item.get('amount_stars') or 0) for item in winner_star_entries)
    winner_own_ton = round(sum(float(item.get('amount_ton') or 0) for item in winner_ton_entries), 6)
    fee_percent = float(round_row['fee_percent'] or PVP_FEE_PERCENT)
    bank_type = str(summary.get('bank_type') or 'stars')

    stars_rate = _stars_rate_value()
    prize_stars = 0
    payout_stars = 0
    fee_stars = 0
    prize_ton = 0.0
    payout_ton = 0.0
    fee_ton = 0.0
    payout_currency = 'stars'

    losers_stars = max(0, total_stars_only_pool - winner_own_stars)
    fee_stars = int(round(losers_stars * fee_percent))
    prize_stars = max(0, losers_stars - fee_stars)
    payout_stars = max(0, winner_own_stars + prize_stars)
    if payout_stars > 0:
        _credit_stars(cur, winner_user_id, payout_stars)
        record_double_entry_transfer(
            cur,
            from_user_id=0,
            to_user_id=winner_user_id,
            amount=payout_stars,
            currency='stars',
            entry_group='pvp_win',
            reference_type='pvp_round',
            reference_id=round_id,
            meta=f'entry_id={int(winner_entry["id"])};prize_stars={prize_stars};fee_stars={fee_stars};winner_own_stars={winner_own_stars};bank_type={bank_type};payout_currency=stars',
            created_at=_now(),
        )
        _add_tx(cur, winner_user_id, 'pvp_win', payout_stars, meta=f'round_id={round_id};entry_id={int(winner_entry["id"])};prize_stars={prize_stars};fee_stars={fee_stars};winner_own_stars={winner_own_stars};bank_type={bank_type};payout_currency=stars', currency='stars')

    losers_ton = max(0.0, round(total_ton_only_pool - winner_own_ton, 6))
    fee_ton = round(losers_ton * fee_percent, 6)
    prize_ton = max(0.0, round(losers_ton - fee_ton, 6))
    payout_ton = round(winner_own_ton + prize_ton, 6)
    if payout_ton > 0:
        _credit_ton(cur, winner_user_id, payout_ton)
        record_double_entry_transfer(
            cur,
            from_user_id=0,
            to_user_id=winner_user_id,
            amount=payout_ton,
            currency='ton',
            entry_group='pvp_win',
            reference_type='pvp_round',
            reference_id=round_id,
            meta=f'entry_id={int(winner_entry["id"])};prize_ton={prize_ton};fee_ton={fee_ton};winner_own_ton={winner_own_ton};bank_type={bank_type};payout_currency=ton',
            created_at=_now(),
        )
        _add_tx(cur, winner_user_id, 'pvp_win', payout_ton, meta=f'round_id={round_id};entry_id={int(winner_entry["id"])};prize_ton={prize_ton};fee_ton={fee_ton};winner_own_ton={winner_own_ton};bank_type={bank_type};payout_currency=ton', currency='ton')

    if payout_stars > 0 and payout_ton > 0:
        payout_currency = 'mixed'
    elif payout_ton > 0:
        payout_currency = 'ton'

    for item in active_entries:
        if int(item.get('user_id') or 0) == winner_user_id:
            continue
        if str(item.get('currency') or '') == 'ton':
            loss_ton = round(float(item.get('amount_ton') or 0), 6)
            if loss_ton > 0:
                award_referral_loss_ton(int(item.get('user_id') or 0), loss_ton, source='pvp', extra_meta=f'round_id={round_id};winner_user_id={winner_user_id}', cur=cur)

    returned_nft_items = []
    won_nft_items = []
    store_nft_items = []
    nft_fee_ton = 0.0
    nft_credit_ton = 0.0
    winner_nft_entries = []
    loser_nft_entries = []
    for item in active_entries:
        if str(item.get('currency') or '') != 'nft':
            continue
        payload = _nft_payload_from_entry(item)
        bucket = winner_nft_entries if int(item.get('user_id') or 0) == winner_user_id else loser_nft_entries
        bucket.append({'entry': item, 'payload': payload, 'ton_value': float(payload['ton_value'])})

    for nft in winner_nft_entries:
        payload = nft['payload']
        if _increment_gift(cur, winner_user_id, payload['gift_code'], payload['gift_name'], payload['stars_value'], 1):
            returned_nft_items.append(payload)
            _add_tx(
                cur,
                winner_user_id,
                'pvp_nft_return',
                0,
                meta=f"round_id={round_id};gift_code={payload['gift_code']};gift_name={payload['gift_name']};stars_value={payload['stars_value']};ton_value={payload['ton_value']}",
            )

    nft_prize_pool_ton = round(sum(float(item['ton_value']) for item in loser_nft_entries), 6)
    nft_fee_ton = round(nft_prize_pool_ton * fee_percent, 6)
    remaining_nft_fee_ton = nft_fee_ton
    remaining_loser_nfts = list(loser_nft_entries)

    while remaining_loser_nfts and remaining_nft_fee_ton > 0:
        sufficient = [item for item in remaining_loser_nfts if float(item['ton_value']) + 1e-9 >= remaining_nft_fee_ton]
        chosen = None
        if sufficient:
            chosen = min(
                sufficient,
                key=lambda item: (
                    float(item['ton_value']),
                    int(item['payload'].get('stars_value') or 0),
                    str(item['payload'].get('gift_code') or ''),
                ),
            )
        else:
            chosen = min(
                remaining_loser_nfts,
                key=lambda item: (
                    float(item['ton_value']),
                    int(item['payload'].get('stars_value') or 0),
                    str(item['payload'].get('gift_code') or ''),
                ),
            )
        remaining_loser_nfts.remove(chosen)
        payload = chosen['payload']
        listing = create_store_listing(
            gift_code=payload['gift_code'],
            gift_name=payload['gift_name'],
            stars_value=payload['stars_value'],
            ton_value=float(payload['ton_value']),
            raw_payload=str(payload.get('event_payload_raw') or ''),
            image_url=str(payload.get('gift_image_url') or ''),
            source_game='pvp',
            source_user_id=int(chosen['entry'].get('user_id') or 0),
            source_ref=f'round_id={round_id}',
            source_meta=f'winner_user_id={winner_user_id};fee_cover=1',
            cur=cur,
        )
        if listing:
            store_nft_items.append(listing)
            _add_tx(
                cur,
                int(chosen['entry'].get('user_id') or 0),
                'pvp_nft_store',
                0,
                meta=f"round_id={round_id};gift_code={payload['gift_code']};gift_name={payload['gift_name']};stars_value={payload['stars_value']};ton_value={payload['ton_value']};fee_cover=1",
            )
        if float(chosen['ton_value']) + 1e-9 >= remaining_nft_fee_ton:
            leftover_ton = round(max(0.0, float(chosen['ton_value']) - remaining_nft_fee_ton), 6)
            if leftover_ton > 0:
                _credit_ton(cur, winner_user_id, leftover_ton)
                nft_credit_ton = round(nft_credit_ton + leftover_ton, 6)
                _add_tx(
                    cur,
                    winner_user_id,
                    'pvp_nft_win',
                    leftover_ton,
                    meta=f"round_id={round_id};gift_code={payload['gift_code']};gift_name={payload['gift_name']};leftover_ton={leftover_ton};fee_part_ton={remaining_nft_fee_ton}",
                    currency='ton',
                )
            remaining_nft_fee_ton = 0.0
            break
        remaining_nft_fee_ton = round(max(0.0, remaining_nft_fee_ton - float(chosen['ton_value'])), 6)

    for nft in remaining_loser_nfts:
        payload = nft['payload']
        if _increment_gift(cur, winner_user_id, payload['gift_code'], payload['gift_name'], payload['stars_value'], 1):
            won_nft_items.append(payload)
            _add_tx(
                cur,
                winner_user_id,
                'pvp_nft_win',
                0,
                meta=f"round_id={round_id};gift_code={payload['gift_code']};gift_name={payload['gift_name']};stars_value={payload['stars_value']};ton_value={payload['ton_value']}",
            )

    payout_ton = round(payout_ton + nft_credit_ton, 6)
    fee_ton = round(fee_ton + nft_fee_ton, 6)
    if payout_stars > 0 and payout_ton > 0:
        payout_currency = 'mixed'
    elif payout_ton > 0:
        payout_currency = 'ton'
    elif payout_stars > 0:
        payout_currency = 'stars'
    elif won_nft_items:
        payout_currency = 'nft'

    prize_nft_value_stars = sum(int(item.get('stars_value') or 0) for item in won_nft_items)
    winner_base_value = max(1.0, float(winner_own_stars) + float(winner_own_ton * stars_rate))
    total_prize_value = float(prize_stars) + float(payout_ton * stars_rate - winner_own_ton * stars_rate) + float(prize_nft_value_stars)
    if payout_stars > 0 or payout_ton > winner_own_ton or won_nft_items:
        mult = round((winner_base_value + total_prize_value) / max(1.0, winner_base_value), 4)
        feed_win = int(round(float(payout_stars) + float(payout_ton * stars_rate) + float(prize_nft_value_stars)))
        _add_feed(cur, winner_user_id, mult, feed_win)

    result_meta = {
        'winner_user_id': winner_user_id,
        'winner_entry_id': int(winner_entry['id']),
        'winner_name': (profiles.get(winner_user_id) or {}).get('label') or mask_user(winner_user_id),
        'winner_photo_url': (profiles.get(winner_user_id) or {}).get('photo_url') or '',
        'winner_ticket': int(ticket),
        'fair_reveal': {
            'algorithm': 'sha256(pvp_ticket:round_id:total_tickets:server_seed_hex) % total_tickets + 1',
            'server_seed': fair_seed,
            'commit': fair_commit,
            'round_id': int(round_id),
            'total_tickets': int(total_tickets),
            'ticket': int(ticket),
            'payload': f"pvp_ticket:{int(round_id)}:{int(total_tickets)}:{fair_seed}",
        },
        'winner_chance': float(winner_group.get('chance') or 0),
        'winner_description': _describe_player_group(winner_group),
        'winner_total_stars_equiv': int(winner_group_stars),
        'winner_total_ton': float(winner_group_ton),
        'winner_total_nft': int(winner_group.get('nft_count') or 0),
        'prize_stars': int(prize_stars),
        'payout_stars': int(payout_stars),
        'fee_stars': int(fee_stars),
        'prize_ton': float(prize_ton),
        'payout_ton': float(payout_ton),
        'fee_ton': float(fee_ton),
        'nft_fee_ton': float(nft_fee_ton),
        'nft_credit_ton': float(nft_credit_ton),
        'payout_currency': payout_currency,
        'total_stars_equiv': int(total_stars_equiv),
        'total_stars_only': int(summary['total_stars_only']),
        'total_ton': float(summary['total_ton']),
        'total_nft': int(summary['total_nft']),
        'bank_type': summary['bank_type'],
        'currencies': summary['currencies'],
        'unique_players': int(unique_players),
        'nft_items': won_nft_items,
        'returned_nft_items': returned_nft_items,
        'store_nft_items': store_nft_items,
        'credited_stars_balance': int(payout_stars),
        'credited_ton_balance': float(payout_ton),
        'display_payout': {
            'stars': int(payout_stars),
            'ton': float(payout_ton),
            'nft_count': int(len(won_nft_items)),
        },
    }

    now = _now()
    cur.execute(
        """
        UPDATE pvp_rounds
        SET status='finished', winner_user_id=?, winner_entry_id=?, winner_ticket=?, prize_stars=?, fee_stars=?, spin_started_at=?, finished_at=?, result_meta=?
        WHERE id=?
        """,
        (
            winner_user_id,
            int(winner_entry['id']),
            int(ticket),
            int(prize_stars),
            int(fee_stars),
            now,
            now,
            json.dumps(result_meta, ensure_ascii=False),
            round_id,
        ),
    )
    record_pvp_fee_ledger(
        cur,
        round_id=round_id,
        winner_user_id=winner_user_id,
        fee_percent=fee_percent,
        fee_stars=fee_stars,
        fee_ton=fee_ton,
        bank_type=summary['bank_type'],
        unique_players=unique_players,
        created_at=now,
        meta=f"source=pvp_round_finish;round_id={round_id};payout_currency={payout_currency}",
    )
    credit_pvp_fee_to_staking_bank(
        cur,
        round_id=round_id,
        fee_stars=fee_stars,
        fee_ton=fee_ton,
        created_at=now,
        payout_currency=payout_currency,
    )
    _flag_repeated_pvp_pair(cur, participant_user_ids, round_id=round_id, threshold_rounds=5, window_seconds=86400)
    cur.execute('UPDATE pvp_entries SET status=? WHERE round_id=?', ('finished', round_id))
    return result_meta



def _ensure_progress(cur):
    open_round = _get_or_create_open_round(cur)
    entries = _list_round_entries(cur, int(open_round['id']))
    _ensure_round_timer(cur, open_round, entries)
    open_round = cur.execute('SELECT * FROM pvp_rounds WHERE id=?', (int(open_round['id']),)).fetchone()
    now = _now()
    if int(open_round['started_at'] or 0) > 0 and int(open_round['expires_at'] or 0) <= now:
        _finish_round(cur, open_round)
        open_round = _get_open_round(cur)
        if not open_round:
            open_round = _create_round(cur)
    return open_round



def _decorate_finished_round(round_row, entries, viewer_user_id=0):
    result = _get_finished_round_base_cached(round_row, entries)
    viewer_bet = None
    viewer_user_id = int(viewer_user_id or 0)
    if viewer_user_id > 0:
        for player in result.get('players') or []:
            is_self = int(player.get('user_id') or 0) == viewer_user_id
            player['is_self'] = is_self
            if is_self:
                player['label'] = 'Вы'
                viewer_bet = player
    result['viewer_bet'] = viewer_bet
    result['is_winner'] = bool(int(result.get('winner_user_id') or 0) == int(viewer_user_id or 0))
    return result



def get_pvp_state(user_id=0, *, fee_percent=None, min_players=None, duration_seconds=None):
    viewer_user_id = int(user_id or 0)
    if viewer_user_id:
        ensure_user(viewer_user_id)
    with closing(connect()) as conn:
        cur = conn.cursor()
        _begin_write(cur)
        _ensure_pvp_schema(cur)
        open_round = _ensure_progress(cur)
        entries = _list_round_entries(cur, int(open_round['id']))
        players = _build_player_groups_cached(entries, viewer_user_id)
        open_round = cur.execute('SELECT * FROM pvp_rounds WHERE id=?', (int(open_round['id']),)).fetchone()
        last_finished = cur.execute('SELECT * FROM pvp_rounds WHERE status=? ORDER BY id DESC LIMIT 1', ('finished',)).fetchone()
        last_finished_entries = _list_round_entries(cur, int(last_finished['id'])) if last_finished else []
        conn.commit()

    now = _now()
    started_at = int(open_round['started_at'] or 0)
    expires_at = int(open_round['expires_at'] or 0)
    summary = _summarize_entries(entries, viewer_user_id, player_groups=players)
    open_round_meta = _pvp_parse_result_meta(open_round.get('result_meta'))
    open_round_fair = open_round_meta.get('fair') if isinstance(open_round_meta.get('fair'), dict) else {}
    round_data = {
        'id': int(open_round['id']),
        'status': 'waiting',
        'started_at': started_at,
        'expires_at': expires_at,
        'seconds_left': max(0, expires_at - now) if started_at > 0 else int(duration_seconds or PVP_ROUND_DURATION_SECONDS),
        'timer_active': bool(started_at > 0 and expires_at > now),
        'fee_percent': float(open_round['fee_percent'] or PVP_FEE_PERCENT),
        'min_players': int(open_round['min_players'] or PVP_MIN_PLAYERS),
        'total_tickets': int(summary['total_tickets']),
        'total_stars': int(summary['total_stars_equiv']),
        'total_stars_only': int(summary['total_stars_only']),
        'total_ton': float(summary['total_ton']),
        'total_nft': int(summary['total_nft']),
        'bank_type': summary['bank_type'],
        'currencies': summary['currencies'],
        'entries_count': len(entries),
        'players_count': len(players),
        'fair_commit': str(open_round_fair.get('commit') or ''),
        'players': players,
        'viewer_bet': summary['viewer_bet'],
    }
    result = _decorate_finished_round(last_finished, last_finished_entries, viewer_user_id) if last_finished else None
    balances = get_user_balances(viewer_user_id) if viewer_user_id else {'stars': 0, 'ton': 0.0}
    return {
        'status': 'success',
        'round': round_data,
        'last_result': result,
        'balance_stars': balances['stars'],
        'balance_ton': balances['ton'],
        'ui_config': {
            'history_limit': int(PVP_UI_HISTORY_LIMIT),
            'inventory_cache_ttl_ms': int(PVP_UI_INVENTORY_CACHE_TTL_MS),
            'state_refresh_min_gap_ms': int(PVP_UI_STATE_REFRESH_MIN_GAP_MS),
            'history_cache_ttl_ms': int(PVP_UI_HISTORY_CACHE_TTL_MS),
            'countdown_interval_ms': int(PVP_UI_COUNTDOWN_INTERVAL_MS),
            'poll_ms': int(PVP_UI_POLL_MS),
            'spin_start_delay_ms': int(PVP_UI_SPIN_START_DELAY_MS),
            'win_modal_delay_ms': int(PVP_UI_WIN_MODAL_DELAY_MS),
            'result_reset_ms': int(PVP_UI_RESULT_RESET_MS),
            'inventory_sync_delay_ms': int(PVP_UI_INVENTORY_SYNC_DELAY_MS),
        },
    }



def get_pvp_history(user_id=0, limit=20):
    viewer_user_id = int(user_id or 0)
    limit = max(1, min(50, int(limit or PVP_UI_HISTORY_LIMIT)))
    if viewer_user_id:
        ensure_user(viewer_user_id)
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_pvp_schema(cur)
        rows = cur.execute(
            'SELECT * FROM pvp_rounds WHERE status=? ORDER BY id DESC LIMIT ?',
            ('finished', limit),
        ).fetchall()
        result = []
        for row in rows:
            entries = _list_round_entries(cur, int(row['id']))
            result.append(_decorate_finished_round(row, entries, viewer_user_id))
    return {'status': 'success', 'items': result}



def join_pvp_round(*, user_id, currency='stars', bet=None, bet_ton=None, gift_code='', gift_name='', gift_stars_value=0, gift_ton_value=0.0, gift_image_url='', event_payload_raw='', fee_percent=None, min_players=None, duration_seconds=None):
    user_id = int(user_id)
    ensure_user(user_id)
    currency = str(currency or 'stars').strip().lower()
    provided_gift_name = str(gift_name or '')
    provided_gift_stars_value = max(0, int(gift_stars_value or 0))
    provided_gift_ton_value = round(float(gift_ton_value or 0.0), 6)
    provided_gift_image_url = str(gift_image_url or '')
    provided_event_payload_raw = str(event_payload_raw or '')
    with closing(connect()) as conn:
        cur = conn.cursor()
        _begin_write(cur)
        _ensure_pvp_schema(cur)
        open_round = _ensure_progress(cur)
        current_entries = _list_round_entries(cur, int(open_round['id']))
        current_round_user_ids = {int(item.get('user_id') or 0) for item in current_entries if int(item.get('user_id') or 0) > 0}
        linked_user_ids = _find_linked_user_ids_in_round(cur, user_id, current_round_user_ids)
        if linked_user_ids:
            linked_ids_text = ",".join(str(item) for item in sorted(linked_user_ids))
            if not has_recent_abuse_event(user_id, "pvp_linked_accounts_round", seconds=3600):
                add_abuse_event(
                    user_id,
                    "pvp_linked_accounts_round",
                    25,
                    meta=f"round_id={int(open_round['id'])};linked_user_ids={linked_ids_text}",
                )
            conn.rollback()
            return {
                'error': 'linked_accounts_not_allowed',
                'message': 'Связанные аккаунты не могут участвовать в одном PvP-раунде.',
            }
        if not current_entries and (fee_percent is not None or min_players is not None or duration_seconds is not None):
            cur.execute(
                'UPDATE pvp_rounds SET fee_percent=?, min_players=?, started_at=0, expires_at=0 WHERE id=?',
                (
                    float(PVP_FEE_PERCENT if fee_percent is None else fee_percent),
                    int(PVP_MIN_PLAYERS if min_players is None else min_players),
                    int(open_round['id']),
                ),
            )
            open_round = cur.execute('SELECT * FROM pvp_rounds WHERE id=?', (int(open_round['id']),)).fetchone()

        stars_amount = 0
        ton_amount = 0.0
        gift_name = ''
        gift_stars_value = 0
        gift_image_url = ''
        event_payload_raw = ''
        tickets = 0

        if currency == 'nft':
            gift_code = str(gift_code or '').strip()
            if not gift_code:
                conn.rollback()
                return {'error': 'gift_code_required'}
            gift = cur.execute(
                'SELECT gift_code, gift_name, qty, stars_value FROM gift_inventory WHERE user_id=? AND gift_code=?',
                (user_id, gift_code),
            ).fetchone()
            if not gift or int(gift['qty'] or 0) <= 0:
                conn.rollback()
                return {'error': 'gift_not_found'}
            gift_name = str(provided_gift_name or gift['gift_name'] or gift_code)
            gift_stars_value = max(1, int(provided_gift_stars_value or gift['stars_value'] or 0))
            ton_amount = provided_gift_ton_value
            gift_image_url = provided_gift_image_url
            event_payload_raw = provided_event_payload_raw
            stars_amount = gift_stars_value
            tickets = gift_stars_value
            if not _increment_gift(cur, user_id, gift_code, gift_name, gift_stars_value, -1):
                conn.rollback()
                return {'error': 'gift_inventory_error'}
            _add_tx(cur, user_id, 'pvp_join_nft', 0, meta=f'round_id={int(open_round["id"])};gift_code={gift_code};gift_name={gift_name};stars_value={gift_stars_value}')
        else:
            stars_amount = max(0, int(bet or 0))
            ton_amount = float(bet_ton or 0)
            if currency == 'ton':
                if stars_amount <= 0 and ton_amount > 0:
                    stars_amount = _entry_stars_equiv({'currency': 'ton', 'amount_ton': ton_amount, 'amount_stars': 0, 'tickets': 0})
                tickets = max(1, stars_amount) if ton_amount > 0 else max(1, stars_amount)
                if not _debit_ton(cur, user_id, ton_amount):
                    conn.rollback()
                    return {'error': 'insufficient_balance'}
                record_double_entry_transfer(
                    cur,
                    from_user_id=user_id,
                    to_user_id=0,
                    amount=ton_amount,
                    currency='ton',
                    entry_group='pvp_join',
                    reference_type='pvp_round',
                    reference_id=int(open_round["id"]),
                    meta=f'currency=ton;bet_stars={stars_amount};bet_ton={ton_amount}',
                    created_at=_now(),
                )
                _add_tx(cur, user_id, 'pvp_join', -ton_amount, meta=f'round_id={int(open_round["id"])};currency=ton;bet_stars={stars_amount};bet_ton={ton_amount}', currency='ton')
            else:
                tickets = max(1, stars_amount)
                if not _debit_stars(cur, user_id, stars_amount):
                    conn.rollback()
                    return {'error': 'insufficient_balance'}
                record_double_entry_transfer(
                    cur,
                    from_user_id=user_id,
                    to_user_id=0,
                    amount=stars_amount,
                    currency='stars',
                    entry_group='pvp_join',
                    reference_type='pvp_round',
                    reference_id=int(open_round["id"]),
                    meta=f'currency=stars;bet_stars={stars_amount};bet_ton={ton_amount}',
                    created_at=_now(),
                )
                _add_tx(cur, user_id, 'pvp_join', -stars_amount, meta=f'round_id={int(open_round["id"])};currency=stars;bet_stars={stars_amount};bet_ton={ton_amount}', currency='stars')

        now = _now()
        cur.execute(
            """
            INSERT INTO pvp_entries(round_id, user_id, currency, amount_stars, amount_ton, gift_code, gift_name, gift_stars_value, gift_image_url, event_payload_raw, tickets, status, created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (int(open_round['id']), user_id, currency, stars_amount, ton_amount, gift_code, gift_name, gift_stars_value, gift_image_url, event_payload_raw, tickets, 'active', now),
        )
        cur.execute(
            'UPDATE pvp_rounds SET total_tickets = total_tickets + ?, total_stars = total_stars + ? WHERE id=?',
            (tickets, stars_amount, int(open_round['id'])),
        )
        updated_round = cur.execute('SELECT * FROM pvp_rounds WHERE id=?', (int(open_round['id']),)).fetchone()
        updated_entries = _list_round_entries(cur, int(open_round['id']))
        _ensure_round_timer(cur, updated_round, updated_entries, duration_seconds=duration_seconds)
        conn.commit()
    try:
        process_referral_milestone_rewards_for_referred(user_id)
    except Exception:
        pass
    return get_pvp_state(user_id, fee_percent=fee_percent, min_players=min_players, duration_seconds=duration_seconds)
