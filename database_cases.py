import json
import hashlib
import math
import random
import re
import secrets
import time
from contextlib import closing

from db_runtime import get_database_runtime, is_sqlite_runtime
from nft_market import hydrate_inventory_items


class _DbProxy:
    def __getattr__(self, name):
        import database as database_module
        return getattr(database_module, name)


_db = _DbProxy()


def _safe_float(value, default=0.0):
    return _db._safe_float(value, default)


def _safe_int(value, default=0):
    return _db._safe_int(value, default)


def _round_ton(value):
    return _db._round_ton(value)


def _round_ton_to_stars(ton_amount, stars_rate):
    return _db._round_ton_to_stars(ton_amount, stars_rate)


def _case_open_fee_percent():
    return _db._case_open_fee_percent()


def _case_open_fee_stars(price_stars, fee_percent=None):
    return _db._case_open_fee_stars(price_stars, fee_percent)


def _case_open_fee_ton(price_ton, fee_percent=None):
    return _db._case_open_fee_ton(price_ton, fee_percent)


def _ensure_case_open_schema(cur):
    return _db._ensure_case_open_schema(cur)


def _ensure_double_entry_ledger_schema(cur):
    return _db._ensure_double_entry_ledger_schema(cur)


def record_double_entry_transfer(cur, **kwargs):
    return _db.record_double_entry_transfer(cur, **kwargs)


def _parse_json(value, default=None):
    return _db._parse_json(value, default)


def _gift_code_from_name(name):
    return _db._gift_code_from_name(name)


def _insert_gift_inventory_row(cur, *args, **kwargs):
    return _db._insert_gift_inventory_row(cur, *args, **kwargs)


def ensure_user(user_id):
    return _db.ensure_user(user_id)


def connect():
    return _db.connect()


def get_gift_inventory(user_id):
    return _db.get_gift_inventory(user_id)


def get_user_balances(user_id):
    return _db.get_user_balances(user_id)


def award_referral_loss_ton(*args, **kwargs):
    return _db.award_referral_loss_ton(*args, **kwargs)


def process_referral_milestone_rewards_for_referred(*args, **kwargs):
    return _db.process_referral_milestone_rewards_for_referred(*args, **kwargs)


def _begin_write(cur):
    runtime = get_database_runtime()
    if is_sqlite_runtime(runtime):
        cur.execute('BEGIN IMMEDIATE')
    else:
        cur.execute('BEGIN')


def _is_postgresql_runtime():
    return str(get_database_runtime().engine or '').strip().lower() == 'postgresql'


def _invalidate_user_caches(user_id):
    try:
        from database_users import _invalidate_user_caches as invalidate
    except Exception:
        return
    invalidate(user_id)


def _case_fair_commit(case_id, opener_user_id, seed, nonce):
    payload = f"case:{int(case_id)}:opener:{int(opener_user_id)}:seed:{str(seed)}:nonce:{str(nonce)}"
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _pick_case_winner_deterministic(items, weights, seed, nonce):
    if not items:
        raise ValueError('items_required')
    digest = hashlib.sha256(f"{seed}:{nonce}".encode('utf-8')).digest()
    roll_int = int.from_bytes(digest, byteorder='big', signed=False)
    roll_unit = roll_int / float((1 << 256) - 1)
    safe_weights = [max(0.000001, _safe_float(value, 1.0)) for value in (weights or [])]
    total_weight = sum(safe_weights)
    target = roll_unit * total_weight
    cumulative = 0.0
    winner_index = len(items) - 1
    for idx, weight in enumerate(safe_weights):
        cumulative += weight
        if target <= cumulative:
            winner_index = idx
            break
    return {
        'winner': items[winner_index],
        'winner_index': int(winner_index),
        'roll_unit': round(float(roll_unit), 12),
        'roll_hash': digest.hex(),
        'total_weight': round(float(total_weight), 12),
    }

def hydrate_case_inventory(items, stars_per_ton=88.0):
    stars_per_ton = _safe_float(stars_per_ton, 88.0) or 88.0
    hydrated = []
    resolved_items = hydrate_inventory_items(items or [], stars_per_ton=stars_per_ton)
    for raw_item in list(resolved_items or []):
        item = dict(raw_item)
        stars_value = max(0, _safe_int(item.get('stars_value'), 0))
        ton_value = _round_ton(_safe_float(item.get('ton_value'), 0.0))
        if ton_value <= 0 and stars_value > 0 and stars_per_ton > 0:
            ton_value = _round_ton(stars_value / stars_per_ton)
        hydrated.append({
            'gift_code': str(item.get('gift_code') or ''),
            'gift_name': str(item.get('gift_name') or item.get('display_name') or ''),
            'display_name': str(item.get('display_name') or item.get('gift_name') or item.get('gift_code') or 'NFT'),
            'qty': int(item.get('qty') or 0),
            'stars_value': stars_value,
            'ton_value': ton_value,
            'gift_image_url': str(item.get('gift_image_url') or item.get('image_url') or ''),
            'image_url': str(item.get('gift_image_url') or item.get('image_url') or ''),
        })
    return hydrated


def _clean_case_channel(value: str) -> str:
    value = str(value or '').strip()
    if value.startswith('https://t.me/'):
        value = '@' + value.rsplit('/', 1)[-1]
    if value and not value.startswith('@'):
        value = '@' + value.lstrip('@')
    return value


def preview_case_payload(user_id, items, price_ton, title='', channel_username='', *, min_items=6, max_items=0, max_ton_items=6, min_price_ton=0.1, max_price_ton=100.0, min_prizes=1, min_empty_slots=2, empty_slot_label='Respect', empty_slot_weight=1.0, target_rtp=0.70, stars_per_ton=None):
    user_id = ensure_user(user_id)
    if stars_per_ton is None:
        try:
            from config import get_stars_per_ton
            stars_per_ton = _safe_float(get_stars_per_ton(), 88.0)
        except Exception:
            stars_per_ton = 88.0
    stars_per_ton = stars_per_ton or 88.0
    normalized = []
    gift_needs = {}
    total_ton_items = 0.0
    total_value_ton = 0.0
    total_value_stars = 0
    price_ton = _round_ton(price_ton)
    channel_username = _clean_case_channel(channel_username)
    title = str(title or '').strip()
    empty_slot_label = str(empty_slot_label or 'Respect').strip() or 'Respect'
    target_rtp = max(0.01, _safe_float(target_rtp, 0.70))
    empty_slot_weight = max(0.000001, _safe_float(empty_slot_weight, 1.0))

    if not title or len(title) < 3:
        return {'ok': False, 'error': 'case_title_invalid', 'message': 'Название кейса должно быть не короче 3 символов'}
    if not channel_username or not re.match(r'^@[A-Za-z0-9_]{4,}$', channel_username):
        return {'ok': False, 'error': 'case_channel_invalid', 'message': 'Укажи канал в формате @channel'}
    if price_ton < float(min_price_ton):
        return {'ok': False, 'error': 'case_price_too_small', 'message': f'Минимальная цена кейса {min_price_ton} TON'}
    if price_ton > float(max_price_ton):
        return {'ok': False, 'error': 'case_price_too_large', 'message': f'Максимальная цена кейса {max_price_ton} TON'}

    items_list = list(items or [])
    inv_map = {str(item.get('gift_code') or ''): item for item in hydrate_case_inventory(get_gift_inventory(user_id), stars_per_ton)}
    balances = get_user_balances(user_id)

    ton_items_count = 0
    prize_items_count = 0
    manual_empty_slots = 0
    for idx, raw in enumerate(items_list):
        raw = raw or {}
        item_type = str(raw.get('item_type') or '').strip().lower()
        if item_type in {'empty', 'respect', 'miss', 'blank', 'none'}:
            manual_empty_slots += 1
            normalized.append({
                'item_type': 'empty',
                'sort_order': idx,
                'amount_ton': 0.0,
                'ton_value': 0.0,
                'stars_value': 0,
                'gift_code': '',
                'gift_name': empty_slot_label,
                'display_name': empty_slot_label,
                'image_url': '',
                'rarity_weight': empty_slot_weight,
            })
            continue
        if item_type == 'ton':
            amount_ton = _round_ton(raw.get('amount_ton') or raw.get('ton_value') or 0)
            if amount_ton <= 0:
                return {'ok': False, 'error': 'case_ton_item_invalid', 'message': 'TON приз должен быть больше 0'}
            stars_value = max(1, _round_ton_to_stars(amount_ton, stars_per_ton))
            ton_items_count += 1
            prize_items_count += 1
            if int(max_ton_items or 0) > 0 and ton_items_count > int(max_ton_items):
                return {'ok': False, 'error': 'case_ton_items_limit', 'message': f'TON призов может быть максимум {max_ton_items}'}
            total_ton_items += amount_ton
            total_value_ton += amount_ton
            total_value_stars += stars_value
            normalized.append({'item_type': 'ton', 'sort_order': idx, 'amount_ton': amount_ton, 'ton_value': amount_ton, 'stars_value': stars_value, 'gift_code': '', 'gift_name': '', 'display_name': f'{amount_ton:.3f} TON', 'image_url': ''})
            continue
        if item_type != 'nft':
            return {'ok': False, 'error': 'case_item_type_invalid', 'message': 'Разрешены только TON, NFT и пустые слоты Respect'}
        gift_code = str(raw.get('gift_code') or '').strip()
        inv_item = inv_map.get(gift_code)
        if not gift_code or not inv_item:
            return {'ok': False, 'error': 'case_nft_not_found', 'message': 'Один из NFT больше недоступен в инвентаре'}
        gift_needs[gift_code] = gift_needs.get(gift_code, 0) + 1
        if gift_needs[gift_code] > int(inv_item.get('qty') or 0):
            return {'ok': False, 'error': 'case_nft_not_enough', 'message': 'Недостаточно количества одного из NFT в инвентаре'}
        ton_value = _round_ton(inv_item.get('ton_value') or 0.0)
        stars_value = max(0, _safe_int(inv_item.get('stars_value'), 0))
        prize_items_count += 1
        total_value_ton += ton_value
        total_value_stars += stars_value
        normalized.append({'item_type': 'nft', 'sort_order': idx, 'amount_ton': 0.0, 'ton_value': ton_value, 'stars_value': stars_value, 'gift_code': gift_code, 'gift_name': str(inv_item.get('gift_name') or ''), 'display_name': str(inv_item.get('display_name') or inv_item.get('gift_name') or gift_code), 'image_url': str(inv_item.get('image_url') or inv_item.get('gift_image_url') or '')})

    if prize_items_count < int(min_prizes or 1):
        return {'ok': False, 'error': 'case_prizes_count_invalid', 'message': f'В кейсе должен быть минимум {int(min_prizes or 1)} приз'}

    if total_ton_items > _safe_float(balances.get('ton'), 0.0) + 1e-9:
        return {'ok': False, 'error': 'case_insufficient_ton', 'message': 'Недостаточно TON на балансе для призов'}

    total_value_ton = _round_ton(total_value_ton)
    current_empty_slots = manual_empty_slots
    target_total_slots = max(int(min_items or 0), prize_items_count + int(min_empty_slots or 0), len(normalized))
    if total_value_ton > 0 and price_ton > 0 and target_rtp > 0:
        target_total_slots = max(target_total_slots, int(math.ceil(total_value_ton / max(price_ton * target_rtp, 0.000001))))
    if int(max_items or 0) > 0 and target_total_slots > int(max_items):
        return {'ok': False, 'error': 'case_items_count_invalid', 'message': f'Для такой цены и состава нужно минимум {target_total_slots} слотов. Увеличь цену открытия или уменьши стоимость призов'}

    auto_empty_slots = max(0, target_total_slots - len(normalized))
    next_sort = len(normalized)
    for _ in range(auto_empty_slots):
        normalized.append({
            'item_type': 'empty',
            'sort_order': next_sort,
            'amount_ton': 0.0,
            'ton_value': 0.0,
            'stars_value': 0,
            'gift_code': '',
            'gift_name': empty_slot_label,
            'display_name': empty_slot_label,
            'image_url': '',
            'rarity_weight': empty_slot_weight,
        })
        next_sort += 1

    empty_items_count = current_empty_slots + auto_empty_slots
    price_stars = max(1, _round_ton_to_stars(price_ton, stars_per_ton))
    rtp = round(total_value_ton / max(price_ton * len(normalized), 0.000001), 4)

    return {
        'ok': True,
        'title': title,
        'channel_username': channel_username,
        'price_ton': price_ton,
        'items_count': len(normalized),
        'prize_items_count': prize_items_count,
        'empty_items_count': empty_items_count,
        'auto_empty_slots_added': auto_empty_slots,
        'empty_slot_label': empty_slot_label,
        'target_rtp': target_rtp,
        'price_stars': price_stars,
        'total_value_ton': total_value_ton,
        'total_value_stars': total_value_stars,
        'rtp': rtp,
        'normalized_items': normalized,
    }


def create_case_create_intent(user_id, title, channel_username, price_ton, price_stars, items, fee_stars=50, preview=None):
    user_id = ensure_user(user_id)
    token = secrets.token_hex(16)
    now = int(time.time())
    with closing(connect()) as conn:
        conn.execute(
            "INSERT INTO user_case_create_intents(token, user_id, title, channel_username, price_ton, price_stars, items_json, preview_json, fee_stars, status, error, created_at, paid_at, payment_payload, case_id) VALUES(?,?,?,?,?,?,?,?,?,'pending','',?,0,'',0)",
            (token, user_id, str(title), _clean_case_channel(channel_username), float(price_ton), int(price_stars), json.dumps(items, ensure_ascii=False), json.dumps(preview or {}, ensure_ascii=False), int(fee_stars), now),
        )
        conn.commit()
    return token


def get_case_create_intent(token):
    with closing(connect()) as conn:
        row = conn.execute('SELECT * FROM user_case_create_intents WHERE token=?', (str(token or '').strip(),)).fetchone()
        return dict(row) if row else None


def mark_case_create_intent_paid(token, payment_payload=''):
    now = int(time.time())
    with closing(connect()) as conn:
        cur = conn.cursor()
        row = cur.execute('SELECT * FROM user_case_create_intents WHERE token=?', (str(token or '').strip(),)).fetchone()
        if not row:
            return None
        if str(row['status']) == 'paid':
            return dict(row)
        cur.execute("UPDATE user_case_create_intents SET status='paid', paid_at=?, payment_payload=? WHERE token=?", (now, str(payment_payload or ''), str(token or '').strip()))
        conn.commit()
        row = cur.execute('SELECT * FROM user_case_create_intents WHERE token=?', (str(token or '').strip(),)).fetchone()
        return dict(row) if row else None


def finalize_case_create_intent(token, *, rarity_exp=1.15):
    token = str(token or '').strip()
    with closing(connect()) as conn:
        cur = conn.cursor()
        _begin_write(cur)
        row = cur.execute('SELECT * FROM user_case_create_intents WHERE token=?', (token,)).fetchone()
        if not row:
            conn.rollback()
            return {'ok': False, 'error': 'case_intent_not_found'}
        item = dict(row)
        if str(item.get('status') or '') == 'completed' and int(item.get('case_id') or 0) > 0:
            conn.rollback()
            return {'ok': True, 'case_id': int(item.get('case_id') or 0), 'already_done': True}
        items = json.loads(item.get('items_json') or '[]')
        user_id = int(item['user_id'])
        title = str(item.get('title') or '').strip()
        ton_need = sum(_safe_float(x.get('amount_ton'), 0.0) for x in items if str(x.get('item_type')) == 'ton')
        nft_reserved = {}
        if ton_need > 0:
            cur.execute('UPDATE users SET balance_ton = ROUND(balance_ton - ?, 6) WHERE id=? AND balance_ton >= ?', (_round_ton(ton_need), user_id, _round_ton(ton_need)))
            if cur.rowcount == 0:
                conn.rollback()
                return {'ok': False, 'error': 'case_insufficient_ton'}
        for entry in items:
            if str(entry.get('item_type')) != 'nft':
                continue
            gift_code = str(entry.get('gift_code') or '')
            gift_name = str(entry.get('gift_name') or gift_code)
            cur.execute('UPDATE gift_inventory SET qty = qty - 1, updated_at=? WHERE user_id=? AND gift_code=? AND qty >= 1', (int(time.time()), user_id, gift_code))
            if cur.rowcount == 0:
                conn.rollback()
                return {'ok': False, 'error': 'case_nft_not_enough'}
            bucket = nft_reserved.setdefault(gift_code, {
                'gift_name': gift_name,
                'qty': 0,
                'stars_value': max(0, _safe_int(entry.get('stars_value'), 0)),
                'ton_value': max(0.0, _safe_float(entry.get('ton_value'), 0.0)),
            })
            bucket['qty'] += 1
        now = int(time.time())
        total_value_ton = _round_ton(sum(_safe_float(x.get('ton_value'), 0.0) for x in items))
        total_value_stars = sum(_safe_int(x.get('stars_value'), 0) for x in items)
        rtp = round(total_value_ton / max(_safe_float(item.get('price_ton'), 0.0) * max(len(items), 1), 0.000001), 4)
        case_insert_params = (
            user_id,
            str(item.get('title') or ''),
            _clean_case_channel(item.get('channel_username') or ''),
            _safe_float(item.get('price_ton'), 0.0),
            _safe_int(item.get('price_stars'), 0),
            len(items),
            len(items),
            total_value_ton,
            total_value_stars,
            rtp,
            now,
        )
        if _is_postgresql_runtime():
            case_row = cur.execute(
                "INSERT INTO user_cases(user_id, title, channel_username, price_ton, price_stars, total_item_count, remaining_item_count, total_value_ton, total_value_stars, rtp, status, post_status, post_error, post_message_id, created_at, published_at, last_opened_at) VALUES(?,?,?,?,?,?,?,?,?,?, 'active', 'pending', '', 0, ?, 0, 0) RETURNING id",
                case_insert_params,
            ).fetchone()
            case_id = int((case_row[0] if case_row else 0) or 0)
        else:
            cur.execute(
                "INSERT INTO user_cases(user_id, title, channel_username, price_ton, price_stars, total_item_count, remaining_item_count, total_value_ton, total_value_stars, rtp, status, post_status, post_error, post_message_id, created_at, published_at, last_opened_at) VALUES(?,?,?,?,?,?,?,?,?,?, 'active', 'pending', '', 0, ?, 0, 0)",
                case_insert_params,
            )
            case_id = int(cur.lastrowid)
        for entry in items:
            item_type = str(entry.get('item_type') or '').strip().lower()
            ton_value = max(0.0, _safe_float(entry.get('ton_value'), 0.0))
            if item_type == 'empty':
                rarity_weight = max(0.000001, _safe_float(entry.get('rarity_weight'), 1.0))
            else:
                rarity_weight = round(1.0 / max(math.pow(max(ton_value, 0.000001), float(rarity_exp or 1.15)), 0.000001), 8)
            cur.execute(
                "INSERT INTO user_case_items(case_id, item_type, sort_order, gift_code, gift_name, amount_ton, ton_value, stars_value, image_url, display_name, rarity_weight, status, won_by, won_at) VALUES(?,?,?,?,?,?,?,?,?,?,?, 'available', 0, 0)",
                (case_id, item_type, _safe_int(entry.get('sort_order'), 0), str(entry.get('gift_code') or ''), str(entry.get('gift_name') or ''), _safe_float(entry.get('amount_ton'), 0.0), ton_value, _safe_int(entry.get('stars_value'), 0), str(entry.get('image_url') or ''), str(entry.get('display_name') or entry.get('gift_name') or ''), rarity_weight),
            )
        if ton_need > 0:
            cur.execute(
                "INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)",
                (user_id, 'case_create_lock_ton', 0, 'done', f'case_id={case_id};title={title};currency=ton;amount_ton={-_round_ton(ton_need)}', now),
            )
        for gift_code, reserved in nft_reserved.items():
            nft_meta = (
                f'case_id={case_id};title={title};gift_code={gift_code};'
                f'gift_name={reserved["gift_name"]};qty={reserved["qty"]};'
                f'stars_value={reserved["stars_value"]};ton_value={reserved["ton_value"]}'
            )
            cur.execute(
                "INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)",
                (
                    user_id,
                    'case_create_lock_nft',
                    0,
                    'done',
                    nft_meta,
                    now,
                ),
            )
        cur.execute("UPDATE user_case_create_intents SET status='completed', case_id=?, error='' WHERE token=?", (case_id, token))
        conn.commit()
        _invalidate_user_caches(user_id)
        return {'ok': True, 'case_id': case_id}


def set_case_intent_error(token, error=''):
    with closing(connect()) as conn:
        conn.execute("UPDATE user_case_create_intents SET status='failed', error=? WHERE token=?", (str(error or ''), str(token or '').strip()))
        conn.commit()


def create_case_open_intent(case_id, opener_user_id, currency='stars'):
    opener_user_id = ensure_user(opener_user_id)
    currency = 'stars' if str(currency or '').strip().lower() == 'stars' else 'ton'
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_case_open_schema(cur)
        case_row = cur.execute('SELECT * FROM user_cases WHERE id=?', (int(case_id),)).fetchone()
        if not case_row:
            return {'ok': False, 'error': 'case_not_found'}
        case = dict(case_row)
        if str(case.get('status') or '') != 'active' or int(case.get('remaining_item_count') or 0) <= 0:
            return {'ok': False, 'error': 'case_empty', 'message': 'В кейсе закончились призы'}
        owner_user_id = int(case.get('user_id') or 0)
        if owner_user_id == opener_user_id:
            return {'ok': False, 'error': 'case_self_open_forbidden', 'message': 'Нельзя открывать собственный кейс'}

        price_ton = _round_ton(case.get('price_ton') or 0.0)
        price_stars = max(0, _safe_int(case.get('price_stars'), 0))
        fee_percent = _case_open_fee_percent()
        fee_stars = _case_open_fee_stars(price_stars, fee_percent)
        fee_ton = _case_open_fee_ton(price_ton, fee_percent)
        owner_net_stars = max(0, price_stars - fee_stars)
        owner_net_ton = max(0.0, _round_ton(price_ton - fee_ton))
        token = secrets.token_hex(16)
        now = int(time.time())

        cur.execute(
            """
            INSERT INTO user_case_open_intents(
                token, case_id, opener_user_id, owner_user_id, currency, price_ton, price_stars,
                fee_percent, fee_stars, fee_ton, owner_net_stars, owner_net_ton,
                status, error, created_at, paid_at, payment_payload, open_id, result_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'pending', '', ?, 0, '', 0, '{}')
            """,
            (
                token,
                int(case_id),
                opener_user_id,
                owner_user_id,
                currency,
                price_ton,
                price_stars,
                fee_percent,
                fee_stars,
                fee_ton,
                owner_net_stars,
                owner_net_ton,
                now,
            ),
        )
        conn.commit()
        return {
            'ok': True,
            'token': token,
            'case_id': int(case_id),
            'title': str(case.get('title') or ''),
            'owner_user_id': owner_user_id,
            'price_ton': price_ton,
            'price_stars': price_stars,
            'fee_percent': fee_percent,
            'fee_stars': fee_stars,
            'fee_ton': fee_ton,
            'owner_net_stars': owner_net_stars,
            'owner_net_ton': owner_net_ton,
        }


def _case_open_intent_from_row(row):
    if not row:
        return None
    item = dict(row)
    item['result_json'] = _parse_json(item.get('result_json') or '{}', {})
    return item


def get_case_open_intent(token):
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_case_open_schema(cur)
        row = conn.execute('SELECT * FROM user_case_open_intents WHERE token=?', (str(token or '').strip(),)).fetchone()
        return _case_open_intent_from_row(row)


def mark_case_open_intent_paid(token, payment_payload=''):
    now = int(time.time())
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_case_open_schema(cur)
        row = cur.execute('SELECT * FROM user_case_open_intents WHERE token=?', (str(token or '').strip(),)).fetchone()
        if not row:
            return None
        if str(row['status']) in {'paid', 'completed', 'failed'}:
            return _case_open_intent_from_row(row)
        cur.execute(
            "UPDATE user_case_open_intents SET status='paid', paid_at=?, payment_payload=? WHERE token=?",
            (now, str(payment_payload or ''), str(token or '').strip()),
        )
        conn.commit()
        row = cur.execute('SELECT * FROM user_case_open_intents WHERE token=?', (str(token or '').strip(),)).fetchone()
        return _case_open_intent_from_row(row)


def set_case_open_intent_error(token, error=''):
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_case_open_schema(cur)
        conn.execute(
            "UPDATE user_case_open_intents SET status='failed', error=? WHERE token=?",
            (str(error or ''), str(token or '').strip()),
        )
        conn.commit()


def _row_to_case(conn, row, viewer_user_id=0):
    case = dict(row)
    owner_row = conn.execute(
        "SELECT username, first_name FROM users WHERE id=?",
        (int(case.get('user_id') or 0),),
    ).fetchone()
    owner = dict(owner_row) if owner_row else {}
    case['owner_name'] = owner.get('username') or owner.get('first_name') or f"User {case.get('user_id')}"
    items = conn.execute('SELECT id, item_type, sort_order, gift_code, gift_name, amount_ton, ton_value, stars_value, image_url, display_name, rarity_weight, status, won_by, won_at FROM user_case_items WHERE case_id=? ORDER BY sort_order ASC, id ASC', (int(case['id']),)).fetchall()
    all_items = [dict(item) for item in items]
    case['items'] = all_items if int(viewer_user_id or 0) == int(case.get('user_id') or 0) else [dict(item) for item in all_items if str(item.get('status')) == 'available']
    case['items_preview'] = case['items'][:6]
    return case


def list_public_cases(viewer_user_id=0, limit=50):
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_case_open_schema(cur)
        rows = conn.execute("SELECT * FROM user_cases WHERE status='active' AND remaining_item_count > 0 ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [_row_to_case(conn, row, viewer_user_id=viewer_user_id) for row in rows]


def list_cases_by_owner(user_id, limit=50):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_case_open_schema(cur)
        rows = conn.execute('SELECT * FROM user_cases WHERE user_id=? ORDER BY id DESC LIMIT ?', (user_id, int(limit))).fetchall()
        return [_row_to_case(conn, row, viewer_user_id=user_id) for row in rows]


def get_case_public(case_id, viewer_user_id=0):
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_case_open_schema(cur)
        row = conn.execute('SELECT * FROM user_cases WHERE id=?', (int(case_id),)).fetchone()
        return _row_to_case(conn, row, viewer_user_id=viewer_user_id) if row else None


def list_all_cases_admin(limit=200):
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_case_open_schema(cur)
        rows = conn.execute('SELECT * FROM user_cases ORDER BY id DESC LIMIT ?', (max(1, int(limit)),)).fetchall()
        items = []
        for row in rows:
            case = _row_to_case(conn, row, viewer_user_id=int(row['user_id'] or 0))
            case['open_count'] = _safe_int((conn.execute('SELECT COUNT(*) FROM user_case_opens WHERE case_id=?', (int(row['id']),)).fetchone() or [0])[0], 0)
            case['won_count'] = _safe_int((conn.execute("SELECT COUNT(*) FROM user_case_items WHERE case_id=? AND status='won'", (int(row['id']),)).fetchone() or [0])[0], 0)
            case['available_count'] = _safe_int((conn.execute("SELECT COUNT(*) FROM user_case_items WHERE case_id=? AND status='available'", (int(row['id']),)).fetchone() or [0])[0], 0)
            items.append(case)
        return items


def delete_case_admin(case_id, admin_user_id=0):
    case_id = _safe_int(case_id, 0)
    admin_user_id = _safe_int(admin_user_id, 0)
    if case_id <= 0:
        return {'ok': False, 'error': 'case_not_found', 'message': 'Кейс не найден'}
    with closing(connect()) as conn:
        cur = conn.cursor()
        _begin_write(cur)
        case_row = cur.execute('SELECT * FROM user_cases WHERE id=?', (case_id,)).fetchone()
        if not case_row:
            conn.rollback()
            return {'ok': False, 'error': 'case_not_found', 'message': 'Кейс не найден'}
        case = dict(case_row)
        if str(case.get('status') or '') == 'deleted':
            conn.rollback()
            return {'ok': False, 'error': 'case_already_deleted', 'message': 'Кейс уже удалён'}

        owner_user_id = _safe_int(case.get('user_id'), 0)
        now = int(time.time())
        available_items = [dict(row) for row in cur.execute("SELECT * FROM user_case_items WHERE case_id=? AND status='available' ORDER BY sort_order ASC, id ASC", (case_id,)).fetchall()]

        returned_ton = 0.0
        returned_nft = 0
        returned_empty = 0

        for item in available_items:
            item_type = str(item.get('item_type') or '')
            if item_type == 'ton':
                amount_ton = round(_safe_float(item.get('amount_ton'), 0.0), 6)
                if amount_ton > 0:
                    cur.execute('UPDATE users SET balance_ton = ROUND(balance_ton + ?, 6) WHERE id=?', (amount_ton, owner_user_id))
                    returned_ton = round(returned_ton + amount_ton, 6)
            elif item_type == 'nft':
                gift_code = str(item.get('gift_code') or '').strip() or _gift_code_from_name(item.get('gift_name'))
                gift_name = str(item.get('gift_name') or item.get('display_name') or gift_code).strip() or gift_code
                stars_value = max(0, _safe_int(item.get('stars_value'), 0))
                if gift_code:
                    gift_row = cur.execute('SELECT id, qty, stars_value, gift_name FROM gift_inventory WHERE user_id=? AND gift_code=?', (owner_user_id, gift_code)).fetchone()
                    if gift_row:
                        cur.execute('UPDATE gift_inventory SET qty = qty + 1, gift_name=?, stars_value=?, updated_at=? WHERE id=?', (gift_name or gift_row['gift_name'], stars_value if stars_value > 0 else int(gift_row['stars_value'] or 0), now, int(gift_row['id'])))
                    else:
                        _insert_gift_inventory_row(cur, owner_user_id, gift_code, gift_name, 1, stars_value, now)
                    returned_nft += 1
            else:
                returned_empty += 1

        cur.execute("UPDATE user_case_items SET status='returned', won_by=0, won_at=? WHERE case_id=? AND status='available'", (now, case_id))
        cur.execute("UPDATE user_cases SET status='deleted', remaining_item_count=0, last_opened_at=? WHERE id=?", (now, case_id))

        meta_base = f'case_id={case_id};title={case.get("title")};admin_id={admin_user_id}'
        if returned_ton > 0:
            cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (owner_user_id, 'case_delete_return_ton', 0, 'done', f'{meta_base};amount_ton={returned_ton}', now))
        if returned_nft > 0:
            cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (owner_user_id, 'case_delete_return_nft', 0, 'done', f'{meta_base};qty={returned_nft}', now))
        cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (owner_user_id, 'case_deleted_admin', 0, 'done', f'{meta_base};returned_ton={returned_ton};returned_nft={returned_nft};returned_empty={returned_empty}', now))
        conn.commit()
        _invalidate_user_caches(owner_user_id)
        return {
            'ok': True,
            'case_id': case_id,
            'owner_user_id': owner_user_id,
            'returned_ton': round(returned_ton, 6),
            'returned_nft': returned_nft,
            'returned_empty': returned_empty,
            'case': get_case_public(case_id, viewer_user_id=owner_user_id),
        }


def get_case_market_stats():
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_case_open_schema(cur)
        active_cases = _safe_int((conn.execute("SELECT COUNT(*) FROM user_cases WHERE status='active' AND remaining_item_count > 0").fetchone() or [0])[0], 0)
        total_opens = _safe_int((conn.execute('SELECT COUNT(*) FROM user_case_opens').fetchone() or [0])[0], 0)
        return {'active_cases': active_cases, 'total_opens': total_opens}


def open_user_case(case_id, opener_user_id, currency='ton'):
    opener_user_id = ensure_user(opener_user_id)
    currency = 'stars' if str(currency or '').lower() == 'stars' else 'ton'
    with closing(connect()) as conn:
        cur = conn.cursor()
        _begin_write(cur)
        case_row = cur.execute('SELECT * FROM user_cases WHERE id=?', (int(case_id),)).fetchone()
        if not case_row:
            conn.rollback()
            return {'ok': False, 'error': 'case_not_found'}
        case = dict(case_row)
        if str(case.get('status') or '') != 'active' or int(case.get('remaining_item_count') or 0) <= 0:
            conn.rollback()
            return {'ok': False, 'error': 'case_empty', 'message': 'В кейсе закончились призы'}
        owner_user_id = int(case.get('user_id') or 0)
        if owner_user_id == opener_user_id:
            conn.rollback()
            return {'ok': False, 'error': 'case_self_open_forbidden', 'message': 'Нельзя открывать собственный кейс'}
        price_ton = _safe_float(case.get('price_ton'), 0.0)
        price_stars = _safe_int(case.get('price_stars'), 0)
        if currency == 'ton':
            cur.execute('UPDATE users SET balance_ton = ROUND(balance_ton - ?, 6) WHERE id=? AND balance_ton >= ?', (price_ton, opener_user_id, price_ton))
            if cur.rowcount == 0:
                conn.rollback()
                return {'ok': False, 'error': 'insufficient_balance', 'message': 'Недостаточно TON для открытия кейса'}
            cur.execute('UPDATE users SET balance_ton = ROUND(balance_ton + ?, 6) WHERE id=?', (price_ton, owner_user_id))
        else:
            cur.execute('UPDATE users SET balance = balance - ? WHERE id=? AND balance >= ?', (price_stars, opener_user_id, price_stars))
            if cur.rowcount == 0:
                conn.rollback()
                return {'ok': False, 'error': 'insufficient_balance', 'message': 'Недостаточно Stars для открытия кейса'}
            cur.execute('UPDATE users SET balance = balance + ? WHERE id=?', (price_stars, owner_user_id))
        items = [dict(row) for row in cur.execute("SELECT * FROM user_case_items WHERE case_id=? AND status='available' ORDER BY sort_order ASC, id ASC", (int(case_id),)).fetchall()]
        if not items:
            conn.rollback()
            return {'ok': False, 'error': 'case_empty', 'message': 'В кейсе закончились призы'}
        weights = [max(0.000001, _safe_float(item.get('rarity_weight'), 1.0)) for item in items]
        winner = random.choices(items, weights=weights, k=1)[0]
        now = int(time.time())
        cur.execute("UPDATE user_case_items SET status='won', won_by=?, won_at=? WHERE id=?", (opener_user_id, now, int(winner['id'])))
        remaining_after = max(0, int(case.get('remaining_item_count') or 0) - 1)
        status_after = 'active' if remaining_after > 0 else 'finished'
        cur.execute("UPDATE user_cases SET remaining_item_count=?, status=?, last_opened_at=? WHERE id=?", (remaining_after, status_after, now, int(case_id)))
        won_item_type = str(winner.get('item_type') or '')
        amount_ton = 0.0
        if won_item_type == 'empty':
            pass
        elif won_item_type == 'ton':
            amount_ton = _safe_float(winner.get('amount_ton'), 0.0)
            cur.execute('UPDATE users SET balance_ton = ROUND(balance_ton + ?, 6) WHERE id=?', (amount_ton, opener_user_id))
        else:
            gift_code = str(winner.get('gift_code') or '').strip() or _gift_code_from_name(winner.get('gift_name'))
            gift_name = str(winner.get('gift_name') or winner.get('display_name') or gift_code).strip() or gift_code
            stars_value = max(0, _safe_int(winner.get('stars_value'), 0))
            gift_row = cur.execute('SELECT id, qty, stars_value, gift_name FROM gift_inventory WHERE user_id=? AND gift_code=?', (opener_user_id, gift_code)).fetchone()
            if gift_row:
                cur.execute('UPDATE gift_inventory SET qty = qty + 1, gift_name=?, stars_value=?, updated_at=? WHERE id=?', (gift_name or gift_row['gift_name'], stars_value if stars_value > 0 else int(gift_row['stars_value'] or 0), now, int(gift_row['id'])))
            else:
                _insert_gift_inventory_row(cur, opener_user_id, gift_code, gift_name, 1, stars_value, now)
        cur.execute("INSERT INTO user_case_opens(case_id, owner_user_id, opener_user_id, currency, price_ton, price_stars, won_item_id, won_item_type, won_gift_code, won_gift_name, won_amount_ton, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (int(case_id), owner_user_id, opener_user_id, currency, price_ton, price_stars, int(winner['id']), won_item_type, str(winner.get('gift_code') or ''), str(winner.get('gift_name') or ''), amount_ton, now))
        if currency == 'ton':
            cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (opener_user_id, 'case_open_ton', 0, 'done', f'currency=ton;amount_ton={price_ton};case_id={case_id};title={case.get("title")}', now))
            cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (owner_user_id, 'case_sale_income_ton', 0, 'done', f'currency=ton;amount_ton={price_ton};case_id={case_id};buyer_id={opener_user_id}', now))
        else:
            cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (opener_user_id, 'case_open_stars', -price_stars, 'done', f'case_id={case_id};title={case.get("title")}', now))
            cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (owner_user_id, 'case_sale_income_stars', price_stars, 'done', f'case_id={case_id};buyer_id={opener_user_id}', now))
        if currency == 'ton':
            loss_ton = round(max(0.0, float(price_ton) - float(amount_ton)), 6)
            if loss_ton > 0:
                award_referral_loss_ton(
                    opener_user_id,
                    loss_ton,
                    source='case',
                    extra_meta=f'case_id={case_id};won_item_type={won_item_type}',
                    cur=cur,
                )
        if won_item_type == 'ton':
            cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (opener_user_id, 'case_win_ton', 0, 'done', f'currency=ton;amount_ton={amount_ton};case_id={case_id}', now))
        elif won_item_type == 'nft':
            cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (opener_user_id, 'case_win_nft', 0, 'done', f'case_id={case_id};gift_code={winner.get("gift_code")};gift_name={winner.get("gift_name")}', now))
        else:
            cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (opener_user_id, 'case_win_empty', 0, 'done', f'case_id={case_id};display_name={winner.get("display_name")}', now))
        process_referral_milestone_rewards_for_referred(opener_user_id, cur=cur)
        conn.commit()
        return {
            'ok': True,
            'case': get_case_public(case_id, viewer_user_id=opener_user_id),
            'result': {
                'item_type': won_item_type,
                'gift_code': str(winner.get('gift_code') or ''),
                'gift_name': str(winner.get('gift_name') or ''),
                'display_name': str(winner.get('display_name') or winner.get('gift_name') or ''),
                'amount_ton': amount_ton,
                'ton_value': _safe_float(winner.get('ton_value'), 0.0),
                'stars_value': _safe_int(winner.get('stars_value'), 0),
                'image_url': str(winner.get('image_url') or ''),
            },
            'remaining_item_count': remaining_after,
            'balances': get_user_balances(opener_user_id),
        }


def _open_user_case_tx(conn, cur, case_id, opener_user_id, currency='ton', *, charge_stars_from_balance=True, payment_payload=''):
    opener_user_id = int(opener_user_id or 0)
    if opener_user_id <= 0:
        return {'ok': False, 'error': 'invalid_user_id', 'message': 'Некорректный пользователь'}
    currency = 'stars' if str(currency or '').lower() == 'stars' else 'ton'
    _ensure_case_open_schema(cur)
    _ensure_double_entry_ledger_schema(cur)
    case_row = cur.execute('SELECT * FROM user_cases WHERE id=?', (int(case_id),)).fetchone()
    if not case_row:
        return {'ok': False, 'error': 'case_not_found'}

    case = dict(case_row)
    if str(case.get('status') or '') != 'active' or int(case.get('remaining_item_count') or 0) <= 0:
        return {'ok': False, 'error': 'case_empty', 'message': 'В кейсе закончились призы'}

    owner_user_id = int(case.get('user_id') or 0)
    if owner_user_id == opener_user_id:
        return {'ok': False, 'error': 'case_self_open_forbidden', 'message': 'Нельзя открывать собственный кейс'}

    price_ton = _round_ton(case.get('price_ton') or 0.0)
    price_stars = _safe_int(case.get('price_stars'), 0)
    fee_percent = _case_open_fee_percent()
    fee_stars = _case_open_fee_stars(price_stars, fee_percent) if currency == 'stars' else 0
    fee_ton = _case_open_fee_ton(price_ton, fee_percent) if currency == 'ton' else 0.0
    owner_net_stars = max(0, price_stars - fee_stars) if currency == 'stars' else 0
    owner_net_ton = max(0.0, _round_ton(price_ton - fee_ton)) if currency == 'ton' else 0.0

    if currency == 'ton':
        cur.execute('UPDATE users SET balance_ton = ROUND(balance_ton - ?, 6) WHERE id=? AND balance_ton >= ?', (price_ton, opener_user_id, price_ton))
        if cur.rowcount == 0:
            return {'ok': False, 'error': 'insufficient_balance', 'message': 'Недостаточно TON для открытия кейса'}
        if owner_net_ton > 0:
            cur.execute('UPDATE users SET balance_ton = ROUND(balance_ton + ?, 6) WHERE id=?', (owner_net_ton, owner_user_id))
    else:
        if charge_stars_from_balance:
            cur.execute('UPDATE users SET balance = balance - ? WHERE id=? AND balance >= ?', (price_stars, opener_user_id, price_stars))
            if cur.rowcount == 0:
                return {'ok': False, 'error': 'insufficient_balance', 'message': 'Недостаточно Stars для открытия кейса'}
        if owner_net_stars > 0:
            cur.execute('UPDATE users SET balance = balance + ? WHERE id=?', (owner_net_stars, owner_user_id))

    items = [dict(row) for row in cur.execute("SELECT * FROM user_case_items WHERE case_id=? AND status='available' ORDER BY sort_order ASC, id ASC", (int(case_id),)).fetchall()]
    if not items:
        return {'ok': False, 'error': 'case_empty', 'message': 'В кейсе закончились призы'}

    weights = [max(0.000001, _safe_float(item.get('rarity_weight'), 1.0)) for item in items]
    fair_seed = secrets.token_hex(16)
    fair_nonce = secrets.token_hex(8)
    fair_commit = _case_fair_commit(case_id, opener_user_id, fair_seed, fair_nonce)
    fair_pick = _pick_case_winner_deterministic(items, weights, fair_seed, fair_nonce)
    winner = dict(fair_pick['winner'])
    fair_roll = float(fair_pick.get('roll_unit') or 0.0)
    now = int(time.time())
    cur.execute("UPDATE user_case_items SET status='won', won_by=?, won_at=? WHERE id=?", (opener_user_id, now, int(winner['id'])))
    remaining_after = max(0, int(case.get('remaining_item_count') or 0) - 1)
    status_after = 'active' if remaining_after > 0 else 'finished'
    cur.execute("UPDATE user_cases SET remaining_item_count=?, status=?, last_opened_at=? WHERE id=?", (remaining_after, status_after, now, int(case_id)))

    won_item_type = str(winner.get('item_type') or '')
    amount_ton = 0.0
    if won_item_type == 'ton':
        amount_ton = _safe_float(winner.get('amount_ton'), 0.0)
        cur.execute('UPDATE users SET balance_ton = ROUND(balance_ton + ?, 6) WHERE id=?', (amount_ton, opener_user_id))
    elif won_item_type == 'nft':
        gift_code = str(winner.get('gift_code') or '').strip() or _gift_code_from_name(winner.get('gift_name'))
        gift_name = str(winner.get('gift_name') or winner.get('display_name') or gift_code).strip() or gift_code
        stars_value = max(0, _safe_int(winner.get('stars_value'), 0))
        gift_row = cur.execute('SELECT id, qty, stars_value, gift_name FROM gift_inventory WHERE user_id=? AND gift_code=?', (opener_user_id, gift_code)).fetchone()
        if gift_row:
            cur.execute('UPDATE gift_inventory SET qty = qty + 1, gift_name=?, stars_value=?, updated_at=? WHERE id=?', (gift_name or gift_row['gift_name'], stars_value if stars_value > 0 else int(gift_row['stars_value'] or 0), now, int(gift_row['id'])))
        else:
            _insert_gift_inventory_row(cur, opener_user_id, gift_code, gift_name, 1, stars_value, now)

    open_insert_params = (
        int(case_id),
        owner_user_id,
        opener_user_id,
        currency,
        price_ton,
        price_stars,
        int(winner['id']),
        won_item_type,
        str(winner.get('gift_code') or ''),
        str(winner.get('gift_name') or ''),
        amount_ton,
        fee_percent,
        fee_stars,
        fee_ton,
        owner_net_stars,
        owner_net_ton,
        str(payment_payload or ''),
        fair_commit,
        fair_seed,
        fair_nonce,
        fair_roll,
        now,
    )
    if _is_postgresql_runtime():
        open_row = cur.execute(
            """
            INSERT INTO user_case_opens(
                case_id, owner_user_id, opener_user_id, currency, price_ton, price_stars,
                won_item_id, won_item_type, won_gift_code, won_gift_name, won_amount_ton,
                fee_percent, fee_stars, fee_ton, owner_net_stars, owner_net_ton, payment_payload,
                fair_commit, fair_seed, fair_nonce, fair_roll, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id
            """,
            open_insert_params,
        ).fetchone()
        open_id = int((open_row[0] if open_row else 0) or 0)
    else:
        cur.execute(
            """
            INSERT INTO user_case_opens(
                case_id, owner_user_id, opener_user_id, currency, price_ton, price_stars,
                won_item_id, won_item_type, won_gift_code, won_gift_name, won_amount_ton,
                fee_percent, fee_stars, fee_ton, owner_net_stars, owner_net_ton, payment_payload,
                fair_commit, fair_seed, fair_nonce, fair_roll, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            open_insert_params,
        )
        open_id = int(cur.lastrowid or 0)

    buyer_source_user = opener_user_id
    if currency == 'stars' and not charge_stars_from_balance:
        buyer_source_user = -1  # external payment gateway

    if currency == 'ton':
        if owner_net_ton > 0:
            record_double_entry_transfer(
                cur,
                from_user_id=buyer_source_user,
                to_user_id=owner_user_id,
                amount=owner_net_ton,
                currency='ton',
                entry_group='case_open',
                reference_type='user_case_open',
                reference_id=open_id,
                meta=f'case_id={int(case_id)};leg=sale_net;opener_user_id={int(opener_user_id)}',
                created_at=now,
            )
        if fee_ton > 0:
            record_double_entry_transfer(
                cur,
                from_user_id=buyer_source_user,
                to_user_id=0,
                amount=fee_ton,
                currency='ton',
                entry_group='case_open',
                reference_type='user_case_open',
                reference_id=open_id,
                meta=f'case_id={int(case_id)};leg=platform_fee;opener_user_id={int(opener_user_id)}',
                created_at=now,
            )
    else:
        if owner_net_stars > 0:
            record_double_entry_transfer(
                cur,
                from_user_id=buyer_source_user,
                to_user_id=owner_user_id,
                amount=owner_net_stars,
                currency='stars',
                entry_group='case_open',
                reference_type='user_case_open',
                reference_id=open_id,
                meta=f'case_id={int(case_id)};leg=sale_net;opener_user_id={int(opener_user_id)}',
                created_at=now,
            )
        if fee_stars > 0:
            record_double_entry_transfer(
                cur,
                from_user_id=buyer_source_user,
                to_user_id=0,
                amount=fee_stars,
                currency='stars',
                entry_group='case_open',
                reference_type='user_case_open',
                reference_id=open_id,
                meta=f'case_id={int(case_id)};leg=platform_fee;opener_user_id={int(opener_user_id)}',
                created_at=now,
            )

    if currency == 'ton':
        cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (opener_user_id, 'case_open_ton', 0, 'done', f"currency=ton;amount_ton={price_ton};fee_ton={fee_ton};owner_net_ton={owner_net_ton};case_id={case_id};title={case.get('title')}", now))
        cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (owner_user_id, 'case_sale_income_ton', 0, 'done', f'currency=ton;gross_ton={price_ton};net_ton={owner_net_ton};fee_ton={fee_ton};case_id={case_id};buyer_id={opener_user_id}', now))
    else:
        buyer_amount = -price_stars if charge_stars_from_balance else 0
        charge_source = 'balance' if charge_stars_from_balance else 'telegram_invoice'
        cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (opener_user_id, 'case_open_stars', buyer_amount, 'done', f"case_id={case_id};title={case.get('title')};gross_stars={price_stars};charge_source={charge_source};payment_payload={payment_payload}", now))
        cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (owner_user_id, 'case_sale_income_stars', owner_net_stars, 'done', f'case_id={case_id};buyer_id={opener_user_id};gross_stars={price_stars};net_stars={owner_net_stars};fee_stars={fee_stars}', now))

    if currency == 'ton':
        loss_ton = round(max(0.0, float(price_ton) - float(amount_ton)), 6)
        if loss_ton > 0:
            award_referral_loss_ton(opener_user_id, loss_ton, source='case', extra_meta=f'case_id={case_id};won_item_type={won_item_type}', cur=cur)

    if won_item_type == 'ton':
        if amount_ton > 0:
            record_double_entry_transfer(
                cur,
                from_user_id=0,
                to_user_id=opener_user_id,
                amount=amount_ton,
                currency='ton',
                entry_group='case_payout',
                reference_type='user_case_open',
                reference_id=open_id,
                meta=f'case_id={int(case_id)};leg=prize_payout;won_item_type=ton',
                created_at=now,
            )
        cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (opener_user_id, 'case_win_ton', 0, 'done', f'currency=ton;amount_ton={amount_ton};case_id={case_id}', now))
    elif won_item_type == 'nft':
        cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (opener_user_id, 'case_win_nft', 0, 'done', f"case_id={case_id};gift_code={winner.get('gift_code')};gift_name={winner.get('gift_name')}", now))
    else:
        cur.execute("INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)", (opener_user_id, 'case_win_empty', 0, 'done', f"case_id={case_id};display_name={winner.get('display_name')}", now))

    process_referral_milestone_rewards_for_referred(opener_user_id, cur=cur)
    updated_case_row = cur.execute('SELECT * FROM user_cases WHERE id=?', (int(case_id),)).fetchone()
    balance_row = cur.execute('SELECT balance, balance_ton FROM users WHERE id=?', (opener_user_id,)).fetchone()
    case_payload = _row_to_case(conn, updated_case_row, viewer_user_id=opener_user_id) if updated_case_row else None
    return {
        'ok': True,
        'case': case_payload,
        'result': {
            'item_type': won_item_type,
            'gift_code': str(winner.get('gift_code') or ''),
            'gift_name': str(winner.get('gift_name') or ''),
            'display_name': str(winner.get('display_name') or winner.get('gift_name') or ''),
            'amount_ton': amount_ton,
            'ton_value': _safe_float(winner.get('ton_value'), 0.0),
            'stars_value': _safe_int(winner.get('stars_value'), 0),
            'image_url': str(winner.get('image_url') or ''),
            'fair_commit': fair_commit,
            'fair_reveal': {
                'seed': fair_seed,
                'nonce': fair_nonce,
                'roll_unit': fair_roll,
                'roll_hash': str(fair_pick.get('roll_hash') or ''),
                'winner_item_id': int(winner.get('id') or 0),
                'winner_index': int(fair_pick.get('winner_index') or 0),
                'algorithm': 'sha256(seed:nonce)->weighted_roll_v1',
            },
        },
        'open_id': open_id,
        'remaining_item_count': remaining_after,
        'balances': {
            'stars': int((balance_row['balance'] if balance_row else 0) or 0),
            'ton': _round_ton((balance_row['balance_ton'] if balance_row else 0.0) or 0.0),
        },
        'owner_payout': {
            'currency': currency,
            'gross_stars': price_stars,
            'gross_ton': price_ton,
            'fee_percent': fee_percent,
            'fee_stars': fee_stars,
            'fee_ton': fee_ton,
            'net_stars': owner_net_stars,
            'net_ton': owner_net_ton,
        },
    }


def finalize_case_open_intent(token):
    token = str(token or '').strip()
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_case_open_schema(cur)
        _begin_write(cur)
        row = cur.execute('SELECT * FROM user_case_open_intents WHERE token=?', (token,)).fetchone()
        if not row:
            conn.rollback()
            return {'ok': False, 'error': 'case_open_intent_not_found'}

        item = dict(row)
        if str(item.get('status') or '') == 'completed' and int(item.get('open_id') or 0) > 0:
            conn.rollback()
            return _parse_json(item.get('result_json') or '{}', {'ok': True, 'open_id': int(item.get('open_id') or 0)})
        if str(item.get('status') or '') != 'paid':
            conn.rollback()
            return {'ok': False, 'error': 'case_open_payment_pending'}

        result = _open_user_case_tx(conn, cur, int(item.get('case_id') or 0), int(item.get('opener_user_id') or 0), currency='stars', charge_stars_from_balance=False, payment_payload=str(item.get('payment_payload') or ''))
        if not result.get('ok'):
            cur.execute("UPDATE user_case_open_intents SET status='failed', error=? WHERE token=?", (str(result.get('error') or 'case_open_failed'), token))
            conn.commit()
            return result

        cur.execute("UPDATE user_case_open_intents SET status='completed', open_id=?, result_json=?, error='' WHERE token=?", (int(result.get('open_id') or 0), json.dumps(result, ensure_ascii=False), token))
        conn.commit()
        return result


def open_user_case(case_id, opener_user_id, currency='ton', *, charge_stars_from_balance=True, payment_payload=''):
    opener_user_id = ensure_user(opener_user_id)
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_case_open_schema(cur)
        _begin_write(cur)
        result = _open_user_case_tx(conn, cur, case_id, opener_user_id, currency=currency, charge_stars_from_balance=charge_stars_from_balance, payment_payload=payment_payload)
        if not result.get('ok'):
            conn.rollback()
            return result
        conn.commit()
        _invalidate_user_caches(opener_user_id)
        owner_user_id = int(((result.get('case') or {}).get('user_id')) or 0)
        if owner_user_id > 0:
            _invalidate_user_caches(owner_user_id)
        return result


__all__ = [
    'hydrate_case_inventory',
    'preview_case_payload',
    'create_case_create_intent',
    'get_case_create_intent',
    'mark_case_create_intent_paid',
    'finalize_case_create_intent',
    'set_case_intent_error',
    'create_case_open_intent',
    'get_case_open_intent',
    'mark_case_open_intent_paid',
    'set_case_open_intent_error',
    'list_public_cases',
    'list_cases_by_owner',
    'get_case_public',
    'list_all_cases_admin',
    'delete_case_admin',
    'get_case_market_stats',
    'finalize_case_open_intent',
    'open_user_case',
]
