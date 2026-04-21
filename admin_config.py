import json
from pathlib import Path
from threading import RLock

from config import (
    BASE_DIR,
    RTP,
    MIN_BET_STARS,
    MIN_BET_TON,
    MAX_BET,
    MIN_WITHDRAW_STARS,
    MAX_WITHDRAW_STARS,
    WITHDRAW_FEE_PERCENT,
    MIN_TON_DEPOSIT,
    MANUAL_WITHDRAW_ENABLED,
    GIFT_WITHDRAW_FEE_STARS,
    PLINKO_ENABLED,
    PLINKO_RTP,
    PLINKO_MIN_BET_STARS,
    PLINKO_MAX_BET_STARS,
    PLINKO_MIN_BET_TON,
    PLINKO_MAX_BET_TON,
    CRASH_ENABLED,
    CRASH_RTP,
    CRASH_MIN_BET_STARS,
    CRASH_MAX_BET_STARS,
    CRASH_MIN_BET_TON,
    CRASH_MAX_BET_TON,
    CRASH_BANKROLL_STARS,
    CRASH_BANKROLL_TON,
    CRASH_SPEED_FACTOR,
    CRASH_HISTORY_LIMIT,
    CRASH_GROW_BANKROLL_FROM_LOSSES,
    CRASH_BOTS_ENABLED,
    CRASH_BOTS_MIN_COUNT,
    CRASH_BOTS_MAX_COUNT,
    CRASH_BOTS_MIN_BET_STARS,
    CRASH_BOTS_MAX_BET_STARS,
    CRASH_BOTS_MIN_BET_TON,
    CRASH_BOTS_MAX_BET_TON,
    CRASH_BOTS_AUTO_CASHOUT_MIN,
    CRASH_BOTS_AUTO_CASHOUT_MAX,
    LUCKY_ENABLED,
    LUCKY_RTP,
    LUCKY_MIN_BET_STARS,
    LUCKY_MAX_BET_STARS,
    LUCKY_MIN_BET_TON,
    LUCKY_MAX_BET_TON,
    MINES_ENABLED,
    MINES_RTP,
    MINES_MIN_BET_STARS,
    MINES_MAX_BET_STARS,
    MINES_MIN_BET_TON,
    MINES_MAX_BET_TON,
    PVP_ENABLED,
    PVP_RTP,
    PVP_MIN_BET_STARS,
    PVP_MAX_BET_STARS,
    PVP_MIN_BET_TON,
    PVP_MAX_BET_TON,
    PVP_FEE_PERCENT,
    PVP_ROUND_DURATION_SECONDS,
    PVP_MIN_PLAYERS,
    PVP_MIN_BET_NFT_STARS,
    PVP_MAX_BET_NFT_STARS,
)

_LOCK = RLock()
SETTINGS_FILE = Path(BASE_DIR) / 'admin_settings.json'
ENV_ONLY_TOP_FIELDS = {
    'rtp',
    'min_bet_stars',
    'min_bet_ton',
    'max_bet',
    'min_withdraw_stars',
    'max_withdraw_stars',
    'withdraw_fee_percent',
    'min_ton_deposit',
    'manual_withdraw_enabled',
    'gift_withdraw_fee_stars',
}
ENV_ONLY_GAME_FIELDS = {
    'enabled',
    'rtp',
    'min_stars',
    'max_stars',
    'min_ton',
    'max_ton',
    'min_nft_stars',
    'max_nft_stars',
    'fee_percent',
    'speed',
    'bankroll_stars',
    'bankroll_ton',
    'history_limit',
    'grow_bankroll_from_losses',
    'bots_enabled',
    'bots_min_count',
    'bots_max_count',
    'bots_min_bet_stars',
    'bots_max_bet_stars',
    'bots_min_bet_ton',
    'bots_max_bet_ton',
    'bots_auto_cashout_min',
    'bots_auto_cashout_max',
    'round_duration_seconds',
    'min_players',
}
ENV_ONLY_GAMES = {'crash', 'pvp', 'plinko', 'lucky', 'mines'}

DEFAULTS = {
    'rtp': float(RTP),
    'min_bet_stars': int(MIN_BET_STARS),
    'min_bet_ton': float(MIN_BET_TON),
    'max_bet': int(MAX_BET),
    'min_withdraw_stars': int(MIN_WITHDRAW_STARS),
    'max_withdraw_stars': int(MAX_WITHDRAW_STARS),
    'withdraw_fee_percent': float(WITHDRAW_FEE_PERCENT),
    'min_ton_deposit': float(MIN_TON_DEPOSIT),
    'manual_withdraw_enabled': bool(MANUAL_WITHDRAW_ENABLED),
    'gift_withdraw_fee_stars': int(GIFT_WITHDRAW_FEE_STARS),
    'games': {
        'plinko': {'enabled': bool(PLINKO_ENABLED), 'min_stars': int(PLINKO_MIN_BET_STARS), 'max_stars': int(PLINKO_MAX_BET_STARS), 'min_ton': float(PLINKO_MIN_BET_TON), 'max_ton': float(PLINKO_MAX_BET_TON), 'rtp': float(PLINKO_RTP)},
        'lucky': {'enabled': bool(LUCKY_ENABLED), 'min_stars': int(LUCKY_MIN_BET_STARS), 'max_stars': int(LUCKY_MAX_BET_STARS), 'min_ton': float(LUCKY_MIN_BET_TON), 'max_ton': float(LUCKY_MAX_BET_TON), 'rtp': float(LUCKY_RTP)},
        'mines': {'enabled': bool(MINES_ENABLED), 'min_stars': int(MINES_MIN_BET_STARS), 'max_stars': int(MINES_MAX_BET_STARS), 'min_ton': float(MINES_MIN_BET_TON), 'max_ton': float(MINES_MAX_BET_TON), 'rtp': float(MINES_RTP)},
        'crash': {
            'enabled': bool(CRASH_ENABLED),
            'min_stars': int(CRASH_MIN_BET_STARS),
            'max_stars': int(CRASH_MAX_BET_STARS),
            'min_ton': float(CRASH_MIN_BET_TON),
            'max_ton': float(CRASH_MAX_BET_TON),
            'rtp': float(CRASH_RTP),
            'speed': float(CRASH_SPEED_FACTOR),
            'bankroll_stars': int(CRASH_BANKROLL_STARS),
            'bankroll_ton': float(CRASH_BANKROLL_TON),
            'history_limit': int(CRASH_HISTORY_LIMIT),
            'grow_bankroll_from_losses': bool(CRASH_GROW_BANKROLL_FROM_LOSSES),
            'bots_enabled': bool(CRASH_BOTS_ENABLED),
            'bots_min_count': int(CRASH_BOTS_MIN_COUNT),
            'bots_max_count': int(CRASH_BOTS_MAX_COUNT),
            'bots_min_bet_stars': int(CRASH_BOTS_MIN_BET_STARS),
            'bots_max_bet_stars': int(CRASH_BOTS_MAX_BET_STARS),
            'bots_min_bet_ton': float(CRASH_BOTS_MIN_BET_TON),
            'bots_max_bet_ton': float(CRASH_BOTS_MAX_BET_TON),
            'bots_auto_cashout_min': float(CRASH_BOTS_AUTO_CASHOUT_MIN),
            'bots_auto_cashout_max': float(CRASH_BOTS_AUTO_CASHOUT_MAX),
        },
        'pvp': {'enabled': bool(PVP_ENABLED), 'rtp': float(PVP_RTP), 'min_stars': int(PVP_MIN_BET_STARS), 'max_stars': int(PVP_MAX_BET_STARS), 'min_ton': float(PVP_MIN_BET_TON), 'max_ton': float(PVP_MAX_BET_TON), 'fee_percent': float(PVP_FEE_PERCENT), 'round_duration_seconds': int(PVP_ROUND_DURATION_SECONDS), 'min_players': int(PVP_MIN_PLAYERS), 'min_nft_stars': int(PVP_MIN_BET_NFT_STARS), 'max_nft_stars': int(PVP_MAX_BET_NFT_STARS)},
    },
}

def _deep_copy_defaults():
    return json.loads(json.dumps(DEFAULTS))

def _read_runtime_file():
    if not SETTINGS_FILE.exists():
        return {}
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding='utf-8'))
    except Exception:
        return {}

def _safe_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or '').strip().lower()
    if text in {'1','true','yes','on'}:
        return True
    if text in {'0','false','no','off'}:
        return False
    return bool(default)

def _extract_runtime_patch(data):
    if not isinstance(data, dict):
        return {}
    runtime = {}
    top_fields = {'rtp': float, 'min_bet_stars': int, 'min_bet_ton': float, 'max_bet': int, 'min_withdraw_stars': int, 'max_withdraw_stars': int, 'withdraw_fee_percent': float, 'min_ton_deposit': float, 'gift_withdraw_fee_stars': int}
    for key, caster in top_fields.items():
        if key in ENV_ONLY_TOP_FIELDS:
            continue
        if key in data and data.get(key) is not None:
            try:
                runtime[key] = caster(data.get(key))
            except Exception:
                pass
    if 'manual_withdraw_enabled' in data and 'manual_withdraw_enabled' not in ENV_ONLY_TOP_FIELDS:
        runtime['manual_withdraw_enabled'] = _safe_bool(data.get('manual_withdraw_enabled'), True)
    raw_games = data.get('games') if isinstance(data.get('games'), dict) else {}
    games_runtime = {}
    allowed_game_fields = {'enabled': _safe_bool, 'min_stars': int, 'max_stars': int, 'min_ton': float, 'max_ton': float, 'rtp': float, 'speed': float, 'bankroll_stars': int, 'bankroll_ton': float, 'history_limit': int, 'grow_bankroll_from_losses': _safe_bool, 'bots_enabled': _safe_bool, 'bots_min_count': int, 'bots_max_count': int, 'bots_min_bet_stars': int, 'bots_max_bet_stars': int, 'bots_min_bet_ton': float, 'bots_max_bet_ton': float, 'bots_auto_cashout_min': float, 'bots_auto_cashout_max': float, 'fee_percent': float, 'round_duration_seconds': int, 'min_players': int, 'min_nft_stars': int, 'max_nft_stars': int}
    for game_key, game_data in raw_games.items():
        if not isinstance(game_data, dict):
            continue
        if str(game_key) in ENV_ONLY_GAMES:
            continue
        patch = {}
        for field, caster in allowed_game_fields.items():
            if field in ENV_ONLY_GAME_FIELDS:
                continue
            if field not in game_data or game_data.get(field) is None:
                continue
            try:
                patch[field] = caster(game_data.get(field)) if caster is not _safe_bool else caster(game_data.get(field))
            except Exception:
                pass
        if patch:
            games_runtime[str(game_key)] = patch
    if games_runtime:
        runtime['games'] = games_runtime
    return runtime

def _merge_runtime(settings, runtime):
    runtime = runtime or {}
    for key in ('rtp','min_bet_stars','min_bet_ton','max_bet','min_withdraw_stars','max_withdraw_stars','withdraw_fee_percent','min_ton_deposit','manual_withdraw_enabled','gift_withdraw_fee_stars'):
        if key in ENV_ONLY_TOP_FIELDS:
            continue
        if key in runtime:
            settings[key] = runtime[key]
    for game_key, patch in ((runtime.get('games') or {}).items() if isinstance(runtime.get('games'), dict) else []):
        if str(game_key) in ENV_ONLY_GAMES:
            continue
        target = settings.setdefault('games', {}).setdefault(game_key, {})
        if isinstance(patch, dict):
            target.update({field: value for field, value in patch.items() if field not in ENV_ONLY_GAME_FIELDS})
    return settings

def load_settings():
    with _LOCK:
        settings = _deep_copy_defaults()
        runtime = _extract_runtime_patch(_read_runtime_file())
        return _merge_runtime(settings, runtime)

def save_settings(data):
    runtime = _extract_runtime_patch(data)
    with _LOCK:
        SETTINGS_FILE.write_text(json.dumps(runtime, ensure_ascii=False, indent=2), encoding='utf-8')
    settings = _deep_copy_defaults()
    return _merge_runtime(settings, runtime)

def update_settings(patch):
    current_runtime = _extract_runtime_patch(_read_runtime_file())
    new_runtime = _extract_runtime_patch(patch)
    merged = dict(current_runtime)
    merged.update({k: v for k, v in new_runtime.items() if k != 'games'})
    games = dict(current_runtime.get('games') or {})
    for game_key, game_patch in (new_runtime.get('games') or {}).items():
        current_game = dict(games.get(game_key) or {})
        current_game.update(game_patch or {})
        games[game_key] = current_game
    if games:
        merged['games'] = games
    return save_settings(merged)

def get_setting(name, default=None):
    return load_settings().get(name, default)
