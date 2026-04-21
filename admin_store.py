
import json
import time
import uuid
from pathlib import Path
from threading import RLock
from config import BASE_DIR

_LOCK = RLock()
STORE_FILE = Path(BASE_DIR) / 'admin_runtime_data.json'
DEFAULTS = {
    'promos': [],
    'moderation': [],
    'gifts_log': [],
    'tasks': [],
    'task_claims': [],
    'tournaments': [],
}


def _clone(data):
    return json.loads(json.dumps(data, ensure_ascii=False))


def _normalize(store):
    result = _clone(DEFAULTS)
    if not isinstance(store, dict):
        return result
    for key in result.keys():
        result[key] = list(store.get(key) or [])
    return result


def load_store():
    with _LOCK:
        if not STORE_FILE.exists():
            return _clone(DEFAULTS)
        try:
            return _normalize(json.loads(STORE_FILE.read_text(encoding='utf-8')))
        except Exception:
            return _clone(DEFAULTS)


def save_store(store):
    store = _normalize(store)
    with _LOCK:
        STORE_FILE.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding='utf-8')
    return store


def list_promos():
    return sorted(load_store()['promos'], key=lambda x: int(x.get('created_at') or 0), reverse=True)


def list_moderation():
    return sorted(load_store()['moderation'], key=lambda x: int(x.get('updated_at') or x.get('created_at') or 0), reverse=True)


def list_gift_logs():
    return load_store()['gifts_log']


def create_promo(code, activations, stars, ton, created_by):
    store = load_store()
    code = str(code or '').strip().upper()
    promo = {
        'code': code,
        'activations': max(1, int(activations or 1)),
        'stars': max(0, int(stars or 0)),
        'ton': max(0.0, float(ton or 0)),
        'used': 0,
        'active': True,
        'users': [],
        'created_at': int(time.time()),
        'created_by': int(created_by or 0),
    }
    store['promos'] = [x for x in store['promos'] if str(x.get('code')) != code] + [promo]
    save_store(store)
    return promo


def toggle_promo(code, active):
    store = load_store()
    code = str(code or '').strip().upper()
    for item in store['promos']:
        if str(item.get('code')) == code:
            item['active'] = bool(active)
            save_store(store)
            return item
    return None


def apply_promo(code, user_id):
    code = str(code or '').strip().upper()
    user_id = int(user_id or 0)
    with _LOCK:
        store = _normalize(load_store())
        for item in store['promos']:
            if str(item.get('code')) != code:
                continue
            if not item.get('active'):
                return None, 'promo_inactive'
            users = set(int(x) for x in (item.get('users') or []) if str(x).strip())
            if user_id in users:
                return None, 'promo_already_used'
            if int(item.get('used') or 0) >= int(item.get('activations') or 0):
                return None, 'promo_limit_reached'
            users.add(user_id)
            item['users'] = sorted(users)
            item['used'] = len(users)
            save_store(store)
            return item, None
    return None, 'promo_not_found'


def get_moderation(user_id):
    user_id = int(user_id or 0)
    for item in list_moderation():
        if int(item.get('user_id') or 0) == user_id:
            return item
    return None


def upsert_moderation(user_id, reason='', banned=None, withdraw_blocked=None, auto_withdraw_blocked=None, deposit_blocked=None, play_blocked=None, updated_by=0):
    store = load_store()
    user_id = int(user_id or 0)
    now = int(time.time())
    existing = None
    for item in store['moderation']:
        if int(item.get('user_id') or 0) == user_id:
            existing = item
            break
    if existing is None:
        existing = {'user_id': user_id, 'created_at': now, 'reason': '', 'banned': False, 'withdraw_blocked': False, 'auto_withdraw_blocked': False, 'deposit_blocked': False, 'play_blocked': False}
        store['moderation'].append(existing)
    if reason is not None:
        existing['reason'] = str(reason or '').strip()
    if banned is not None:
        existing['banned'] = bool(banned)
    if withdraw_blocked is not None:
        existing['withdraw_blocked'] = bool(withdraw_blocked)
    if auto_withdraw_blocked is not None:
        existing['auto_withdraw_blocked'] = bool(auto_withdraw_blocked)
    if deposit_blocked is not None:
        existing['deposit_blocked'] = bool(deposit_blocked)
    if play_blocked is not None:
        existing['play_blocked'] = bool(play_blocked)
    existing['updated_at'] = now
    existing['updated_by'] = int(updated_by or 0)
    save_store(store)
    return existing


def add_gift_log(entry):
    store = load_store()
    row = dict(entry or {})
    row['created_at'] = int(time.time())
    store['gifts_log'].insert(0, row)
    store['gifts_log'] = store['gifts_log'][:200]
    save_store(store)
    return row


def _new_id(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def list_tasks(active_only=False):
    items = sorted(load_store()['tasks'], key=lambda x: int(x.get('created_at') or 0), reverse=True)
    if active_only:
        items = [x for x in items if x.get('active')]
    return items


def upsert_task(task_id=None, **payload):
    store = load_store()
    now = int(time.time())
    task_id = str(task_id or payload.get('id') or _new_id('task')).strip()
    existing = next((x for x in store['tasks'] if str(x.get('id')) == task_id), None)
    if existing is None:
        existing = {'id': task_id, 'created_at': now, 'users': []}
        store['tasks'].append(existing)
    existing.update({
        'title': str(payload.get('title') or 'Подписка').strip() or 'Подписка',
        'description': str(payload.get('description') or '').strip(),
        'channel': str(payload.get('channel') or '').strip(),
        'link': str(payload.get('link') or '').strip(),
        'reward_ton': max(0.0, round(float(payload.get('reward_ton') or 0), 6)),
        'active': bool(payload.get('active', True)),
        'type': 'subscription',
        'updated_at': now,
        'updated_by': int(payload.get('updated_by') or 0),
    })
    save_store(store)
    return existing


def toggle_task(task_id, active):
    store = load_store()
    for item in store['tasks']:
        if str(item.get('id')) == str(task_id):
            item['active'] = bool(active)
            item['updated_at'] = int(time.time())
            save_store(store)
            return item
    return None


def has_task_claim(task_id, user_id):
    task_id = str(task_id)
    user_id = int(user_id or 0)
    store = load_store()
    return any(str(x.get('task_id')) == task_id and int(x.get('user_id') or 0) == user_id for x in store['task_claims'])


def add_task_claim(task_id, user_id, reward_ton=0.0, meta=''):
    store = load_store()
    task_id = str(task_id)
    user_id = int(user_id or 0)
    if has_task_claim(task_id, user_id):
        return None
    row = {
        'task_id': task_id,
        'user_id': user_id,
        'reward_ton': max(0.0, round(float(reward_ton or 0), 6)),
        'meta': str(meta or '').strip(),
        'created_at': int(time.time()),
    }
    store['task_claims'].append(row)
    for task in store['tasks']:
        if str(task.get('id')) == task_id:
            users = set(int(x) for x in (task.get('users') or []) if str(x).strip())
            users.add(user_id)
            task['users'] = sorted(users)
            task['completed_count'] = len(users)
            break
    save_store(store)
    return row


def create_task_claim_once(task_id, user_id, reward_ton=0.0, meta=''):
    task_id = str(task_id)
    user_id = int(user_id or 0)
    with _LOCK:
        store = _normalize(load_store())
        if any(str(x.get('task_id')) == task_id and int(x.get('user_id') or 0) == user_id for x in store['task_claims']):
            return None
        row = {
            'task_id': task_id,
            'user_id': user_id,
            'reward_ton': max(0.0, round(float(reward_ton or 0), 6)),
            'meta': str(meta or '').strip(),
            'created_at': int(time.time()),
        }
        store['task_claims'].append(row)
        for task in store['tasks']:
            if str(task.get('id')) == task_id:
                users = set(int(x) for x in (task.get('users') or []) if str(x).strip())
                users.add(user_id)
                task['users'] = sorted(users)
                task['completed_count'] = len(users)
                break
        save_store(store)
        return row


def remove_task_claim(task_id, user_id):
    task_id = str(task_id)
    user_id = int(user_id or 0)
    with _LOCK:
        store = _normalize(load_store())
        original_len = len(store['task_claims'])
        store['task_claims'] = [
            x for x in store['task_claims']
            if not (str(x.get('task_id')) == task_id and int(x.get('user_id') or 0) == user_id)
        ]
        if len(store['task_claims']) == original_len:
            return False
        for task in store['tasks']:
            if str(task.get('id')) == task_id:
                users = sorted({
                    int(x.get('user_id') or 0)
                    for x in store['task_claims']
                    if str(x.get('task_id')) == task_id and int(x.get('user_id') or 0) > 0
                })
                task['users'] = users
                task['completed_count'] = len(users)
                break
        save_store(store)
        return True


def _normalize_prize_value(value):
    if isinstance(value, dict):
        row = {}
        for key in ('link', 'title', 'image', 'number', 'model', 'backdrop', 'symbol'):
            val = str(value.get(key) or '').strip()
            if val:
                row[key] = val
        return row
    return str(value or '').strip()


def list_tournaments(active_only=False):
    items = sorted(load_store()['tournaments'], key=lambda x: int(x.get('created_at') or 0), reverse=True)
    if active_only:
        items = [x for x in items if x.get('active')]
    return items


def upsert_tournament(tournament_id=None, **payload):
    store = load_store()
    now = int(time.time())
    tournament_id = str(tournament_id or payload.get('id') or _new_id('tour')).strip()
    existing = next((x for x in store['tournaments'] if str(x.get('id')) == tournament_id), None)
    if existing is None:
        existing = {'id': tournament_id, 'created_at': now}
        store['tournaments'].append(existing)
    games = payload.get('games') or []
    if isinstance(games, str):
        games = [x.strip() for x in games.split(',') if x.strip()]
    prizes = payload.get('prizes') or {}
    raw_adjustments = payload.get('score_adjustments')
    if raw_adjustments is None:
        raw_adjustments = existing.get('score_adjustments') or {}
    score_adjustments = {}
    if isinstance(raw_adjustments, dict):
        for uid_raw, delta_raw in raw_adjustments.items():
            try:
                uid = int(uid_raw or 0)
                delta_ton = round(float(delta_raw or 0.0), 6)
            except Exception:
                continue
            if uid <= 0 or delta_ton == 0.0:
                continue
            score_adjustments[str(uid)] = delta_ton
    existing.update({
        'title': str(payload.get('title') or 'Турнир').strip() or 'Турнир',
        'description': str(payload.get('description') or '').strip(),
        'games': [str(x).strip().lower() for x in games if str(x).strip()],
        'starts_at': int(payload.get('starts_at') or now),
        'ends_at': int(payload.get('ends_at') or (now + 86400)),
        'active': bool(payload.get('active', True)),
        'status': str(payload.get('status') or 'active').strip(),
        'prizes': {
            '1': _normalize_prize_value((prizes or {}).get('1') or ''),
            '2': _normalize_prize_value((prizes or {}).get('2') or ''),
            '3': _normalize_prize_value((prizes or {}).get('3') or ''),
        },
        'updated_at': now,
        'updated_by': int(payload.get('updated_by') or 0),
        'finalized_at': int(payload.get('finalized_at') or 0),
        'winners': list(payload.get('winners') or existing.get('winners') or []),
        'score_adjustments': score_adjustments,
    })
    save_store(store)
    return existing


def toggle_tournament(tournament_id, active):
    store = load_store()
    for item in store['tournaments']:
        if str(item.get('id')) == str(tournament_id):
            item['active'] = bool(active)
            item['status'] = 'active' if active else 'paused'
            item['updated_at'] = int(time.time())
            save_store(store)
            return item
    return None


def finalize_tournament(tournament_id, winners):
    store = load_store()
    for item in store['tournaments']:
        if str(item.get('id')) == str(tournament_id):
            item['active'] = False
            item['status'] = 'finished'
            item['finalized_at'] = int(time.time())
            item['winners'] = list(winners or [])
            save_store(store)
            return item
    return None
