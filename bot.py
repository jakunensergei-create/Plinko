# -*- coding: utf-8 -*-
import asyncio
from collections import defaultdict, deque
import base64
import json
import hmac
import hashlib
import logging
import os
import threading
import traceback
import time
import uuid
from pathlib import Path
from contextlib import closing
import re
from secrets import SystemRandom
from urllib.parse import quote_plus

import requests
from network_patch import prefer_ipv4, build_pytelegrambot_proxy
from dotenv import load_dotenv
import telebot
from telebot import apihelper
from flask import Flask, jsonify, request, send_from_directory, render_template, redirect, session
from werkzeug.middleware.proxy_fix import ProxyFix

from config import (
    API_TOKEN,
    ADMIN_ID,
    ADMIN_PANEL_PASSWORD,
    FLASK_SECRET_KEY,
    ANOTHER_API_KEY,
    TON_API_KEY,
    TON_WEBHOOK_SECRET,
    TONCENTER_API_BASE,
    TONCENTER_API_KEY,
    WEBAPP_URL,
    MIN_BET_STARS,
    MIN_BET_TON,
    MAX_BET,
    MIN_WITHDRAW_STARS,
    MAX_WITHDRAW_STARS,
    MIN_WITHDRAW_TON,
    MAX_WITHDRAW_TON,
    WITHDRAW_TON_HINT_RU,
    WITHDRAW_FEE_PERCENT,
    AUTO_WITHDRAW_ENABLED,
    AUTO_WITHDRAW_MAX_TON,
    AUTO_WITHDRAW_USER_DAILY_LIMIT_TON,
    AUTO_WITHDRAW_REQUIRE_BOUND_WALLET,
    AUTO_WITHDRAW_FALLBACK_TO_MANUAL,
    AUTO_WITHDRAW_DISABLE_FOR_RISK_USERS,
    AUTO_WITHDRAW_CONFIRM_TIMEOUT_SECONDS,
    AUTO_WITHDRAW_POLL_INTERVAL_SECONDS,
    TON_PAYOUT_WALLET,
    TON_PAYOUT_MNEMONIC,
    PLINKO_ENABLED,
    PLINKO_RTP,
    PLINKO_MIN_BET_STARS,
    PLINKO_MAX_BET_STARS,
    PLINKO_MIN_BET_TON,
    PLINKO_MAX_BET_TON,
    PLINKO_HINT_STARS_RU,
    PLINKO_HINT_TON_RU,
    PLINKO_HINT_NFT_RU,
    PLINKO_NFT_PICKER_TITLE_RU,
    PLINKO_NFT_PICKER_SUBTITLE_RU,
    CRASH_ENABLED,
    CRASH_RTP,
    CRASH_MIN_BET_STARS,
    CRASH_MAX_BET_STARS,
    CRASH_MIN_BET_TON,
    CRASH_MAX_BET_TON,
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
    MINES_MIN_BOMBS,
    MINES_MAX_BOMBS,
    MINES_HINT_STARS_RU,
    MINES_HINT_TON_RU,
    MINES_HINT_NFT_RU,
    MINES_NFT_PICKER_TITLE_RU,
    MINES_NFT_PICKER_SUBTITLE_RU,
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
    PVP_CHAT_ENABLED,
    PVP_CHAT_URL,
    PVP_CHAT_LABEL,
    PLAY_COOLDOWN_SECONDS,
    INVOICE_COOLDOWN_SECONDS,
    WITHDRAW_COOLDOWN_SECONDS,
    MAX_WITHDRAW_REQUESTS_PER_DAY,
    WITHDRAW_MIN_DEPOSIT_AGE_MINUTES,
    WITHDRAW_DAILY_LIMIT_TON,
    BIND_TON_WALLET_PER_HOUR_LIMIT,
    UNBIND_TON_WALLET_PER_HOUR_LIMIT,
    DEPOSIT_ATTEMPTS_PER_HOUR_LIMIT,
    DEPOSIT_PAID_PER_DAY_LIMIT,
    DEPOSIT_FP_PAID_PER_DAY_LIMIT,
    DEPOSIT_ABUSE_SCORE_LIMIT,
    DEPOSIT_ABUSE_SCORE_WINDOW_SECONDS,
    ABUSE_EVENT_DEDUP_SECONDS,
    REFERRAL_LOSS_PERCENT,
    REFERRAL_PROGRAM_TITLE_RU,
    REFERRAL_PROGRAM_HINT_RU,
    REFERRAL_PROGRAM_REWARD_LABEL_RU,
    REFERRAL_PROGRAM_LINK_LABEL_RU,
    REFERRAL_ACTIVE_REWARD_STEP,
    REFERRAL_ACTIVE_REWARD_TON,
    REFERRAL_ACTIVE_BONUS_TITLE_RU,
    REFERRAL_ACTIVE_BONUS_HINT_RU,
    REFERRAL_ACTIVE_COUNT_LABEL_RU,
    REFERRAL_ACTIVE_EARNINGS_LABEL_RU,
    REFERRAL_ACTIVE_PROGRESS_LABEL_RU,
    REFERRAL_ACTIVE_CLAIMED_LABEL_RU,
    STARS_PER_TON,
    TON_INVOICE_LIFETIME,
    MIN_TON_DEPOSIT,
    get_stars_per_ton,
    GIFT_BANK_USERNAME,
    AUTO_GIFT_SYNC_ENABLED,
    GIFT_WITHDRAW_FEE_STARS,
    GIFT_INVENTORY_EXACT_PRICE_ENABLED,
    GIFT_INVENTORY_PRICE_MULTIPLIER,
    GIFT_WITHDRAW_CHAT_ENABLED,
    GIFT_WITHDRAW_CHAT_USERNAME,
    GIFT_WITHDRAW_CHAT_URL,
    GIFT_WITHDRAW_CHAT_LABEL,
    STAKING_ENABLED,
    STAKING_APR_PERCENT,
    STAKING_CLAIM_COOLDOWN_SECONDS,
    STAKING_BASE_LIMIT_TON,
    STAKING_LIMIT_STEP_GAMES,
    STAKING_LIMIT_STEP_TON,
    STAKING_TOP_LIMIT,
    STAKING_PVP_FEE_BANK_ENABLED,
    STAKING_TITLE_RU,
    STAKING_UI_SUBTITLE_RU,
    NFT_STORE_ENABLED,
    NFT_STORE_ALLOW_STARS,
    NFT_STORE_TITLE_RU,
    NFT_STORE_SUBTITLE_RU,
    CASES_ENABLED,
    CASES_MIN_ITEMS,
    CASES_MAX_ITEMS,
    CASES_MIN_PRIZES,
    CASES_MIN_EMPTY_SLOTS,
    CASES_EMPTY_SLOT_LABEL,
    CASES_EMPTY_SLOT_WEIGHT,
    CASES_MAX_TON_ITEMS,
    CASES_CREATION_FEE_STARS,
    CASES_OPEN_FEE_PERCENT,
    CASES_MIN_TON_PRICE,
    CASES_MAX_TON_PRICE,
    CASES_TARGET_RTP,
    CASES_RTP_MAX,
    CASES_DROP_RARITY_EXP,
    CASES_SPIN_DURATION_MS,
    CASES_CHANNEL_POST_TEMPLATE,
    CASES_OPEN_HINT_RU,
    build_telegram_main_mini_app_link,
)
from security import get_request_init_data, parse_init_data_user, verify_request_telegram, verify_telegram
from retry_utils import format_retry_after_text as _format_retry_after_text
from database import (
    init,
    ensure_user,
    update_balance,
    add_transaction,
    get_user,
    should_send_start_welcome,
    mark_start_welcome_sent,
    get_user_ton_balance,
    get_user_balances,
    get_user_profile,
    save_telegram_profile,
    get_user_timestamps,
    get_transactions,
    add_feed,
    get_feed_data,
    top_users,
    claim_daily,
    get_next_daily_claim_at,
    get_daily_bonus_config,
    set_user_timestamp,
    create_withdraw_request,
    get_pending_withdraws,
    get_withdraw_request,
    get_withdraws,
    set_withdraw_status,
    update_withdraw_note,
    get_referral_stats,
    register_referral,
    create_ton_invoice,
    get_ton_invoice,
    get_reusable_pending_ton_invoice,
    update_ton_invoice_status,
    has_pending_invoice,
    mark_ton_invoice_paid_and_credit,
    get_referrer_id,
    award_referral,
    award_referral_loss_ton,
    get_user_ton_wallet,
    get_auto_paid_withdraw_ton_since,
    get_admin_wallet_overview,
    set_user_ton_wallet,
    register_device_link,
    get_device_link_summary,
    count_recent_ton_invoice_attempts,
    count_recent_paid_invoices,
    count_recent_paid_invoices_by_fingerprint,
    add_abuse_event,
    has_recent_abuse_event,
    get_recent_abuse_score,
    canonical_ton_wallet,
    display_ton_wallet,
    normalize_ton_wallet,
    ton_wallets_equal,
    convert_stars_to_ton,
    create_gift_request,
    get_gift_requests,
    get_pending_gift_requests,
    get_gift_inventory,
    create_gift_withdrawal,
    get_gift_withdrawals,
    create_gift_withdraw_payment_intent,
    get_gift_withdraw_payment_intent,
    get_active_gift_withdrawals_map,
    mark_gift_withdraw_payment_intent_paid,
    get_active_gift_withdrawal,
    update_gift_inventory,
    get_gift_request,
    set_gift_request_status,
    get_recent_gift_sync_events,
    get_gift_price_cache,
    hydrate_case_inventory,
    preview_case_payload,
    create_case_create_intent,
    get_case_create_intent,
    mark_case_create_intent_paid,
    finalize_case_create_intent,
    set_case_intent_error,
    create_case_open_intent,
    get_case_open_intent,
    mark_case_open_intent_paid,
    finalize_case_open_intent,
    set_case_open_intent_error,
    list_public_cases,
    list_cases_by_owner,
    get_case_public,
    get_case_market_stats,
    open_user_case,
    connect,
)
from ton_payments import (
    TonApiError,
    create_invoice,
    fetch_invoice,
    fetch_incoming_messages,
    to_nano,
)
from ton_payouts import TonPayoutError, get_payout_wallet_address, send_ton_payout
from database_payments import has_ton_deposit_chain_reference
from plinko_engine import spin
from lucky_engine import spin as lucky_spin
from pvp_engine import get_pvp_state, get_pvp_history, join_pvp_round
from fragment_prices import fetch_fragment_price, fetch_fragment_exact_price, slugify_gift_name, split_gift_slug
from admin_config import load_settings, save_settings
from admin_store import list_promos, create_promo, toggle_promo, apply_promo, list_moderation, get_moderation, upsert_moderation, add_gift_log, list_gift_logs, list_tasks, upsert_task, toggle_task, has_task_claim, add_task_claim, list_tournaments, upsert_tournament, toggle_tournament, finalize_tournament
from store_service import create_store_listing, get_store_stats, list_store_items, buy_store_item

from routes.public_routes import register_public_routes
from routes.user_routes import register_user_routes
from routes.payment_routes import register_payment_routes
from routes.admin_routes import register_admin_routes
from routes.gift_routes import register_gift_routes
from routes.crash_routes import register_crash_routes
from routes.mines_routes import register_mines_routes
from routes.case_routes import register_case_routes
from routes.store_routes import register_store_routes
from routes.staking_routes import register_staking_routes
from telegram_handlers import register_telegram_handlers

load_dotenv(override=True)
prefer_ipv4()
init()

try:
    from crash_engine import crash_engine
    CRASH_ENGINE_AVAILABLE = True
except ModuleNotFoundError:
    CRASH_ENGINE_AVAILABLE = False

    class _MissingCrashEngine:
        def start(self):
            return None

        def get_state(self, user_id):
            return {
                "ok": False,
                "enabled": False,
                "available": False,
                "error": "crash_unavailable",
                "message": "Crash mode is temporarily unavailable",
                "round": None,
                "bet": None,
            }

        def save_user_prefs(self, user_id, auto_cashout_value=1.0, auto_cashout_enabled=False):
            return {
                "auto_cashout_value": float(auto_cashout_value or 1.0),
                "auto_cashout_enabled": bool(auto_cashout_enabled),
                "available": False,
            }

        def place_bet(self, user_id, **kwargs):
            return {
                "ok": False,
                "error": "crash_unavailable",
                "message": "Crash mode is temporarily unavailable",
            }, 503

        def cashout(self, user_id):
            return {
                "ok": False,
                "error": "crash_unavailable",
                "message": "Crash mode is temporarily unavailable",
            }, 503

    crash_engine = _MissingCrashEngine()

app = Flask(
    __name__,
    static_folder="static",
    static_url_path="/static",
    template_folder="templates",
)


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return bool(default)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)) or default)
    except Exception:
        return int(default)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)) or default)
    except Exception:
        return float(default)


preferred_scheme = "https" if str(WEBAPP_URL or "").strip().lower().startswith("https://") else "http"
TRUST_PROXY_ENABLED = _env_bool("TRUST_PROXY", preferred_scheme == "https")
if TRUST_PROXY_ENABLED:
    app.wsgi_app = ProxyFix(
        app.wsgi_app,
        x_for=max(1, int(os.getenv("PROXY_FIX_X_FOR", "1") or 1)),
        x_proto=max(1, int(os.getenv("PROXY_FIX_X_PROTO", "1") or 1)),
        x_host=max(1, int(os.getenv("PROXY_FIX_X_HOST", "1") or 1)),
    )

_runtime_secret_key = str(FLASK_SECRET_KEY or "").strip()
if not _runtime_secret_key:
    raise ValueError("FLASK_SECRET_KEY is required and must not be empty")
app.secret_key = _runtime_secret_key
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = _env_bool("SESSION_COOKIE_SECURE", preferred_scheme == "https")
app.config["PREFERRED_URL_SCHEME"] = preferred_scheme
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
app.config["MAX_CONTENT_LENGTH"] = max(64 * 1024, _env_int("MAX_CONTENT_LENGTH", 512 * 1024))
app.jinja_env.auto_reload = True
logger = logging.getLogger("bot")
_PERF_LOCK = threading.Lock()
_PERF_TRACKED_PATHS = {
    "/feed",
    "/leaderboard",
    "/lucky/state",
    "/lucky/history",
    "/pvp/state",
    "/pvp/history",
    "/crash/state",
    "/crash/history",
    "/mines/state",
    "/mines/history",
}
_PERF_ENABLED = _env_bool("PERF_ENABLED", True)
_PERF_SAMPLES_MAXLEN = max(120, _env_int("PERF_SAMPLES_MAXLEN", 600))
_PERF_SAMPLES = defaultdict(lambda: deque(maxlen=_PERF_SAMPLES_MAXLEN))
_PERF_SAMPLE_EVERY = max(1, _env_int("PERF_SAMPLE_EVERY", 2))
_GLOBAL_RATE_LIMIT_LOCK = threading.RLock()
_GLOBAL_RATE_LIMIT_BUCKETS = defaultdict(deque)
_GLOBAL_RATE_LIMIT_PATH_EXCLUDE = ("/static/", "/health", "/ready")
_GLOBAL_RATE_LIMIT_PER_WINDOW = max(20, _env_int("GLOBAL_RATE_LIMIT_PER_WINDOW", 180))
_GLOBAL_RATE_LIMIT_WINDOW_SECONDS = max(1.0, _env_float("GLOBAL_RATE_LIMIT_WINDOW_SECONDS", 10.0))
_GLOBAL_RATE_LIMIT_SWEEP_EVERY = max(20, _env_int("GLOBAL_RATE_LIMIT_SWEEP_EVERY", 200))
_GLOBAL_RATE_LIMIT_MAX_BUCKETS = max(1000, _env_int("GLOBAL_RATE_LIMIT_MAX_BUCKETS", 20000))
_GLOBAL_RATE_LIMIT_REQ_COUNTER = 0


def _perf_quantile(sorted_values, q):
    if not sorted_values:
        return 0.0
    idx = int(round((len(sorted_values) - 1) * float(q)))
    idx = max(0, min(len(sorted_values) - 1, idx))
    return float(sorted_values[idx])


def _should_track_perf(path):
    if not _PERF_ENABLED:
        return False
    path = str(path or "")
    if not path or path.endswith("/stream"):
        return False
    return path in _PERF_TRACKED_PATHS


@app.before_request
def _perf_before_request():
    request.environ["_yak_perf_start"] = time.perf_counter()
    path = str(getattr(request, "path", "") or "")
    if any(path.startswith(prefix) for prefix in _GLOBAL_RATE_LIMIT_PATH_EXCLUDE):
        return None

    now = time.monotonic()
    ip_key = f"global:{_rate_limit_client_ip()}"
    retry_after = 0.0

    global _GLOBAL_RATE_LIMIT_REQ_COUNTER
    with _GLOBAL_RATE_LIMIT_LOCK:
        _GLOBAL_RATE_LIMIT_REQ_COUNTER += 1
        dq = _GLOBAL_RATE_LIMIT_BUCKETS[ip_key]
        while dq and (now - dq[0]) > _GLOBAL_RATE_LIMIT_WINDOW_SECONDS:
            dq.popleft()
        if len(dq) >= _GLOBAL_RATE_LIMIT_PER_WINDOW:
            retry_after = _GLOBAL_RATE_LIMIT_WINDOW_SECONDS - (now - dq[0])
        else:
            dq.append(now)

        if (_GLOBAL_RATE_LIMIT_REQ_COUNTER % _GLOBAL_RATE_LIMIT_SWEEP_EVERY) == 0:
            stale_cutoff = now - _GLOBAL_RATE_LIMIT_WINDOW_SECONDS
            stale_keys = [key for key, values in _GLOBAL_RATE_LIMIT_BUCKETS.items() if not values or values[-1] < stale_cutoff]
            for key in stale_keys:
                _GLOBAL_RATE_LIMIT_BUCKETS.pop(key, None)
            while len(_GLOBAL_RATE_LIMIT_BUCKETS) > _GLOBAL_RATE_LIMIT_MAX_BUCKETS:
                oldest_key = next(iter(_GLOBAL_RATE_LIMIT_BUCKETS), None)
                if oldest_key is None:
                    break
                _GLOBAL_RATE_LIMIT_BUCKETS.pop(oldest_key, None)

    if retry_after > 0:
        retry_after_seconds = max(1, int(round(retry_after)))
        response = jsonify({
            "error": "rate_limited_global",
            "message": "Слишком много запросов. Попробуй чуть позже.",
            "retry_after": round(max(0.1, retry_after), 2),
        })
        response.status_code = 429
        response.headers["Retry-After"] = str(retry_after_seconds)
        return response
    return None


@app.after_request
def _perf_after_request(response):
    try:
        path = str(getattr(request, "path", "") or "")
        if not _should_track_perf(path):
            return response
        started_at = float(request.environ.get("_yak_perf_start") or 0.0)
        if started_at <= 0:
            return response
        if _PERF_SAMPLE_EVERY > 1:
            sample_key = int(started_at * 1_000_000)
            if (sample_key % _PERF_SAMPLE_EVERY) != 0:
                return response
        elapsed_ms = (time.perf_counter() - started_at) * 1000.0
        status_code = int(getattr(response, "status_code", 0) or 0)
        with _PERF_LOCK:
            _PERF_SAMPLES[path].append((elapsed_ms, status_code, int(time.time())))
    except Exception:
        pass
    return response


@app.route("/_perf/latency", methods=["GET"])
def perf_latency_route():
    admin_user_id = int(session.get("admin_user_id") or 0) if session.get("admin_authenticated") else 0
    if not admin_user_id or not is_admin_user(admin_user_id):
        return jsonify({"error": "forbidden"}), 403
    with _PERF_LOCK:
        snapshot = {path: list(samples) for path, samples in _PERF_SAMPLES.items()}
    now_ts = int(time.time())
    rows = []
    for path in sorted(_PERF_TRACKED_PATHS):
        samples = snapshot.get(path) or []
        if not samples:
            rows.append({
                "path": path,
                "count": 0,
                "avg_ms": 0.0,
                "p50_ms": 0.0,
                "p95_ms": 0.0,
                "p99_ms": 0.0,
                "error_rate": 0.0,
                "rps_30s": 0.0,
            })
            continue
        latencies = sorted(float(item[0] or 0.0) for item in samples)
        count = len(latencies)
        errors = sum(1 for _, status_code, _ in samples if int(status_code or 0) >= 400)
        recent = sum(1 for _, _, ts in samples if (now_ts - int(ts or 0)) <= 30)
        avg_ms = round(sum(latencies) / max(1, count), 2)
        rows.append({
            "path": path,
            "count": count,
            "avg_ms": avg_ms,
            "p50_ms": round(_perf_quantile(latencies, 0.50), 2),
            "p95_ms": round(_perf_quantile(latencies, 0.95), 2),
            "p99_ms": round(_perf_quantile(latencies, 0.99), 2),
            "error_rate": round((errors / max(1, count)) * 100.0, 2),
            "rps_30s": round(recent / 30.0, 3),
        })
    return jsonify({
        "ok": True,
        "perf_enabled": bool(_PERF_ENABLED),
        "sample_every": int(_PERF_SAMPLE_EVERY),
        "window_samples_max": int(_PERF_SAMPLES_MAXLEN),
        "tracked_paths": len(_PERF_TRACKED_PATHS),
        "rows": rows,
    })


class _SuppressFeedAccessLog(logging.Filter):
    def filter(self, record):
        message = str(record.getMessage() or "")
        return '"GET /feed ' not in message


_werkzeug_logger = logging.getLogger("werkzeug")
_werkzeug_logger.setLevel(logging.INFO)
if not any(isinstance(flt, _SuppressFeedAccessLog) for flt in _werkzeug_logger.filters):
    _werkzeug_logger.addFilter(_SuppressFeedAccessLog())


def get_runtime_settings():
    return load_settings()


ENV_ONLY_GAMES = {'crash', 'pvp', 'mines', 'lucky', 'plinko'}


GAME_ENV_DEFAULTS = {
    'plinko': {
        'enabled': bool(PLINKO_ENABLED),
        'rtp': float(PLINKO_RTP),
        'min_stars': int(PLINKO_MIN_BET_STARS),
        'max_stars': int(PLINKO_MAX_BET_STARS),
        'min_ton': float(PLINKO_MIN_BET_TON),
        'max_ton': float(PLINKO_MAX_BET_TON),
    },
    'crash': {
        'enabled': bool(CRASH_ENABLED),
        'rtp': float(CRASH_RTP),
        'min_stars': int(CRASH_MIN_BET_STARS),
        'max_stars': int(CRASH_MAX_BET_STARS),
        'min_ton': float(CRASH_MIN_BET_TON),
        'max_ton': float(CRASH_MAX_BET_TON),
    },
    'lucky': {
        'enabled': bool(LUCKY_ENABLED),
        'rtp': float(LUCKY_RTP),
        'min_stars': int(LUCKY_MIN_BET_STARS),
        'max_stars': int(LUCKY_MAX_BET_STARS),
        'min_ton': float(LUCKY_MIN_BET_TON),
        'max_ton': float(LUCKY_MAX_BET_TON),
    },
    'mines': {
        'enabled': bool(MINES_ENABLED),
        'rtp': float(MINES_RTP),
        'min_stars': int(MINES_MIN_BET_STARS),
        'max_stars': int(MINES_MAX_BET_STARS),
        'min_ton': float(MINES_MIN_BET_TON),
        'max_ton': float(MINES_MAX_BET_TON),
        'min_bombs': int(MINES_MIN_BOMBS),
        'max_bombs': int(MINES_MAX_BOMBS),
    },
    'pvp': {
        'enabled': bool(PVP_ENABLED),
        'rtp': float(PVP_RTP),
        'min_stars': int(PVP_MIN_BET_STARS),
        'max_stars': int(PVP_MAX_BET_STARS),
        'min_ton': float(PVP_MIN_BET_TON),
        'max_ton': float(PVP_MAX_BET_TON),
        'fee_percent': float(PVP_FEE_PERCENT),
        'round_duration_seconds': int(PVP_ROUND_DURATION_SECONDS),
        'min_players': int(PVP_MIN_PLAYERS),
        'min_nft_stars': int(PVP_MIN_BET_NFT_STARS),
        'max_nft_stars': int(PVP_MAX_BET_NFT_STARS),
    },
}


def get_game_settings(game_key='plinko'):
    defaults = dict(GAME_ENV_DEFAULTS.get(game_key, {}))
    settings = get_runtime_settings()
    runtime_game = {} if game_key in ENV_ONLY_GAMES else (settings.get('games') or {}).get(game_key, {})

    return {**defaults, **runtime_game}


def current_min_bet_stars(game_key='plinko'):
    game = get_game_settings(game_key)
    return int(game.get('min_stars') or GAME_ENV_DEFAULTS.get(game_key, {}).get('min_stars') or MIN_BET_STARS)


def current_min_bet_ton(game_key='plinko'):
    game = get_game_settings(game_key)
    return float(game.get('min_ton') or GAME_ENV_DEFAULTS.get(game_key, {}).get('min_ton') or MIN_BET_TON)


def current_max_bet():
    return int(get_runtime_settings().get('max_bet') or MAX_BET)


def current_max_bet_stars(game_key='plinko'):
    game = get_game_settings(game_key)
    value = game.get('max_stars')
    if value is not None:
        return int(value)
    return int(GAME_ENV_DEFAULTS.get(game_key, {}).get('max_stars') or MAX_BET)


def current_max_bet_ton(game_key='plinko'):
    game = get_game_settings(game_key)
    value = game.get('max_ton')
    if value is not None:
        return float(value)
    return float(GAME_ENV_DEFAULTS.get(game_key, {}).get('max_ton') or MAX_BET)


def current_min_withdraw_stars():

    return int(get_runtime_settings().get('min_withdraw_stars') or MIN_WITHDRAW_STARS)


def current_max_withdraw_stars():
    return int(get_runtime_settings().get('max_withdraw_stars') or MAX_WITHDRAW_STARS)


def current_min_withdraw_ton():
    return max(1.0, float(MIN_WITHDRAW_TON))


def current_max_withdraw_ton():
    return float(MAX_WITHDRAW_TON)


def current_withdraw_ton_hint_ru():
    return str(WITHDRAW_TON_HINT_RU or 'Лимит вывода: от 1 до 100 TON').strip()


def current_withdraw_fee_percent():
    return float(get_runtime_settings().get('withdraw_fee_percent') or WITHDRAW_FEE_PERCENT)


def current_min_ton_deposit():
    return float(get_runtime_settings().get('min_ton_deposit') or MIN_TON_DEPOSIT)


def current_rtp(game_key='plinko'):
    game = get_game_settings(game_key)
    if game_key in ENV_ONLY_GAMES:
        return float(game.get('rtp') or GAME_ENV_DEFAULTS.get(game_key, {}).get('rtp') or 0)
    return float(game.get('rtp') or get_runtime_settings().get('rtp') or 0)


def moderation_error_for(user_id: int, action: str):
    row = get_moderation(user_id) or {}
    reason = str(row.get("reason") or "").strip()
    action = str(action or "").strip().lower()

    if row.get("banned"):
        payload = {"error": "banned", "message": reason or "Доступ ограничен администратором"}
        return jsonify(payload), 403

    action_to_flag = {
        "play": "play_blocked",
        "deposit": "deposit_blocked",
        "withdraw": "withdraw_blocked",
        "auto_withdraw": "auto_withdraw_blocked",
    }
    flag = action_to_flag.get(action)
    if flag and row.get(flag):
        messages = {
            "play": "Игры временно недоступны для этого аккаунта",
            "deposit": "Пополнение временно недоступно для этого аккаунта",
            "withdraw": "Вывод временно недоступен для этого аккаунта",
        }
        payload = {"error": f"{action}_blocked", "message": reason or messages.get(action, "Действие ограничено") }
        return jsonify(payload), 403

    return None




def _gift_withdraw_response_payload(existing: dict, fee_stars: int) -> dict:
    retry_after_seconds = int(existing.get("retry_after_seconds") or 0)
    retry_after_ts = int(existing.get("retry_after_ts") or 0)
    if retry_after_ts > 0:
        retry_after_seconds = max(0, retry_after_ts - int(time.time()))
    payload = {
        "ok": True,
        "already_pending": True,
        "request_id": int(existing.get("id") or 0),
        "status": str(existing.get("status") or "pending"),
        "fee_stars": int(fee_stars or GIFT_WITHDRAW_FEE_STARS or 25),
        "gift_code": str(existing.get("gift_code") or ""),
        "retry_after_seconds": retry_after_seconds,
        "retry_after_text": _format_retry_after_text(retry_after_seconds),
        "message": "Заявка уже в очереди на авто-вывод",
    }
    if str(existing.get("status") or "") == "waiting_transfer" and retry_after_seconds > 0:
        payload["message"] = f"Telegram временно не даёт перевести подарок. Авто-повтор включён, следующая попытка примерно через {payload['retry_after_text'] or str(retry_after_seconds) + 'с'}."
    return payload

_gift_rng = SystemRandom()

apihelper.CONNECT_TIMEOUT = 30
apihelper.READ_TIMEOUT = 60
apihelper.RETRY_ON_ERROR = True
_bot_proxy = build_pytelegrambot_proxy()
if _bot_proxy:
    apihelper.proxy = _bot_proxy

bot = telebot.TeleBot(API_TOKEN, parse_mode="HTML") if API_TOKEN else None


def ensure_crash_engine_started():
    try:
        crash_engine.start()
    except Exception:
        logger.exception("Failed to start crash engine")

BASE_DIR = Path(__file__).resolve().parent
GIFT_PREVIEWS_DIR = BASE_DIR / "gift_previews"
GIFT_PREVIEWS_DIR.mkdir(parents=True, exist_ok=True)


# -------------------------
# Helpers
# -------------------------

def get_static_file_version(relative_path: str) -> int:
    try:
        file_path = BASE_DIR / relative_path
        return int(file_path.stat().st_mtime)
    except Exception:
        return int(time.time())


def get_current_stars_per_ton() -> float:
    try:
        return float(get_stars_per_ton())
    except Exception:
        return float(STARS_PER_TON)


def ton_to_stars(amount_ton: float, stars_per_ton: float | None = None) -> int:
    try:
        amount_ton = float(amount_ton)
    except Exception:
        return 0
    if amount_ton <= 0:
        return 0
    rate = float(stars_per_ton or get_current_stars_per_ton())
    return int(round(amount_ton * rate)) if rate > 0 else 0


def stars_to_ton(stars: int, stars_per_ton: float | None = None) -> float:
    try:
        stars = int(stars)
    except Exception:
        return 0.0
    rate = float(stars_per_ton or get_current_stars_per_ton())
    if stars <= 0 or rate <= 0:
        return 0.0
    return round(stars / rate, 6)


def normalize_stars_bet(raw_value) -> int:
    try:
        raw = str(raw_value or '').strip().replace(' ', '').replace(',', '.')
        if not raw:
            return 0
        bet = int(float(raw))
    except Exception:
        return 0
    return bet


def normalize_ton_bet(raw_value) -> float:
    try:
        raw = str(raw_value or '').strip().replace(' ', '').replace(',', '.')
        if not raw:
            return 0.0
        bet_ton = float(raw)
    except Exception:
        return 0.0
    return bet_ton


def _extract_client_ip(*, trust_proxy_headers: bool) -> str:
    if trust_proxy_headers:
        try:
            access_route = list(request.access_route or [])
            if access_route:
                candidate = str(access_route[0] or "").strip()
                if candidate:
                    return candidate[:80]
        except Exception:
            pass
        try:
            real_ip = str(request.headers.get("X-Real-IP", "") or "").strip()
            if real_ip:
                return real_ip[:80]
        except Exception:
            pass
    try:
        return (str(request.remote_addr or "").strip() or "unknown")[:80]
    except Exception:
        return "unknown"


def get_client_ip() -> str:
    return _extract_client_ip(trust_proxy_headers=TRUST_PROXY_ENABLED)


def get_request_user_agent() -> str:
    return str(request.headers.get("User-Agent", "") or "").strip()[:300]


def fetch_public_ton_wallet_balance(address: str) -> float | None:
    address = canonical_wallet(address) or normalize_ton_wallet(address)
    if not address:
        return None

    headers = {"Accept": "application/json"}
    if TON_API_KEY:
        headers["Authorization"] = f"Bearer {TON_API_KEY}"

    endpoints = [
        (
            f"https://tonapi.io/v2/accounts/{address}",
            lambda data: float(data.get("balance", 0)) / 1_000_000_000 if data.get("balance") is not None else None,
        ),
        (
            f"https://toncenter.com/api/v2/getAddressBalance?address={address}",
            lambda data: float((data.get("result") if isinstance(data, dict) else 0) or 0) / 1_000_000_000,
        ),
    ]

    for url, parser in endpoints:
        try:
            response = requests.get(url, headers=headers, timeout=(2.0, 3.0))
            if not response.ok:
                continue
            data = response.json()
            balance = parser(data)
            if balance is not None:
                return round(float(balance), 4)
        except Exception:
            continue

    return None


def get_request_device_fingerprint() -> str:
    candidates = [
        request.headers.get("X-Device-Fingerprint", ""),
        request.args.get("fingerprint", ""),
    ]
    try:
        data = request.get_json(silent=True) or {}
        candidates.append(str(data.get("fingerprint") or ""))
    except Exception:
        pass

    for value in candidates:
        value = str(value or "").strip()
        if re.fullmatch(r"[a-fA-F0-9]{16,128}", value):
            return value.lower()
    return ""


def touch_device_link(user_id: int):
    fingerprint = get_request_device_fingerprint()
    if not fingerprint:
        return {"ok": False, "fingerprint": ""}
    return register_device_link(
        user_id=user_id,
        fingerprint=fingerprint,
        ip_address=get_client_ip(),
        user_agent=get_request_user_agent(),
    )


def check_multiaccount_risk(user_id: int, strict: bool = False):
    fingerprint = get_request_device_fingerprint()
    if not fingerprint:
        return None

    summary = get_device_link_summary(fingerprint, exclude_user_id=user_id, seconds=2592000)
    users_count = int(summary.get("users_count") or 0)

    if users_count >= 4 or (strict and users_count >= 2):
        add_abuse_event(user_id, "multiaccount_device", 25 if strict else 15, meta=f"users={summary.get('user_ids', [])}")
        return jsonify({
            "error": "suspected_multiaccount",
            "message": "На этом устройстве обнаружено слишком много аккаунтов. Пополнение/вывод временно ограничены.",
        }), 403
    return None


def check_deposit_abuse(user_id: int, amount_ton: float):
    fingerprint = get_request_device_fingerprint()

    recent_attempts = count_recent_ton_invoice_attempts(user_id, seconds=3600)
    if recent_attempts >= DEPOSIT_ATTEMPTS_PER_HOUR_LIMIT:
        if not has_recent_abuse_event(user_id, "invoice_rate_limit", seconds=ABUSE_EVENT_DEDUP_SECONDS):
            add_abuse_event(user_id, "invoice_rate_limit", 10, meta=f"attempts={recent_attempts}")
        return jsonify({"error": "deposit_abuse", "message": "Слишком много попыток пополнения. Попробуй позже."}), 429

    recent_paid = count_recent_paid_invoices(user_id, seconds=86400)
    if recent_paid >= DEPOSIT_PAID_PER_DAY_LIMIT:
        if not has_recent_abuse_event(user_id, "deposit_volume_daily", seconds=ABUSE_EVENT_DEDUP_SECONDS):
            add_abuse_event(user_id, "deposit_volume_daily", 15, meta=f"paid={recent_paid};amount_ton={amount_ton}" )
        return jsonify({"error": "deposit_abuse", "message": "Лимит пополнений на сегодня достигнут."}), 429

    if fingerprint:
        fp_paid = count_recent_paid_invoices_by_fingerprint(fingerprint, seconds=86400)
        if fp_paid >= DEPOSIT_FP_PAID_PER_DAY_LIMIT:
            if not has_recent_abuse_event(user_id, "fingerprint_deposit_volume", seconds=ABUSE_EVENT_DEDUP_SECONDS):
                add_abuse_event(user_id, "fingerprint_deposit_volume", 20, meta=f"paid={fp_paid}")
            return jsonify({"error": "deposit_abuse", "message": "На устройстве слишком много пополнений за сутки."}), 429

    score = get_recent_abuse_score(user_id, seconds=DEPOSIT_ABUSE_SCORE_WINDOW_SECONDS)
    if score >= DEPOSIT_ABUSE_SCORE_LIMIT:
        return jsonify({"error": "deposit_abuse", "message": "Аккаунт временно ограничен системой анти-абуза."}), 429

    return None


def _unauthorized_response():
    return jsonify({"error": "unauthorized"}), 401


def _forbidden_response():
    return jsonify({"error": "forbidden"}), 403


def get_verified_request_user_id():
    parsed = verify_request_telegram()
    if not parsed:
        return None
    try:
        return int(parsed["user_id"])
    except Exception:
        return None


def get_admin_session_user_id():
    try:
        session_user_id = int(session.get("admin_user_id") or 0)
    except Exception:
        return None
    if not session.get("admin_authenticated"):
        return None
    if not session_user_id or not is_admin_user(session_user_id):
        return None
    return session_user_id


def require_verified_user_id(expected_user_id):
    try:
        expected_user_id = int(expected_user_id)
    except Exception:
        return None, _unauthorized_response()

    admin_session_user_id = get_admin_session_user_id()
    if admin_session_user_id and int(admin_session_user_id) == int(expected_user_id):
        return admin_session_user_id, None

    verified_user_id = get_verified_request_user_id()
    if not verified_user_id:
        return None, _unauthorized_response()

    if int(verified_user_id) != int(expected_user_id):
        return None, _forbidden_response()

    return verified_user_id, None


def create_stream_token(*, user_id: int, scope: str, ttl_seconds: int = 90) -> str:
    try:
        uid = int(user_id)
    except Exception:
        return ""
    normalized_scope = str(scope or "").strip().lower()
    if uid <= 0 or not normalized_scope:
        return ""
    try:
        ttl = max(15, min(300, int(ttl_seconds or 90)))
    except Exception:
        ttl = 90
    payload = {
        "u": uid,
        "s": normalized_scope,
        "e": int(time.time()) + ttl,
    }
    raw_payload = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(raw_payload).decode("ascii").rstrip("=")
    signature = hmac.new(
        str(app.secret_key).encode("utf-8"),
        payload_b64.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload_b64}.{signature}"


def verify_stream_token(*, user_id: int, scope: str, token: str) -> bool:
    token = str(token or "").strip()
    if not token or "." not in token:
        return False
    try:
        expected_user_id = int(user_id)
    except Exception:
        return False
    expected_scope = str(scope or "").strip().lower()
    if expected_user_id <= 0 or not expected_scope:
        return False
    try:
        payload_b64, provided_signature = token.split(".", 1)
        expected_signature = hmac.new(
            str(app.secret_key).encode("utf-8"),
            payload_b64.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(provided_signature, expected_signature):
            return False
        padded_payload = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded_payload.encode("ascii")).decode("utf-8"))
        token_user_id = int(payload.get("u") or 0)
        token_scope = str(payload.get("s") or "").strip().lower()
        expires_at = int(payload.get("e") or 0)
        now = int(time.time())
        if token_user_id != expected_user_id:
            return False
        if token_scope != expected_scope:
            return False
        if expires_at <= now:
            return False
        return True
    except Exception:
        return False


_SOFT_RATE_LIMIT_LOCK = threading.RLock()
_SOFT_RATE_LIMIT_BUCKETS = defaultdict(deque)
_SOFT_RATE_LIMIT_SWEEP_EVERY = max(50, _env_int("SOFT_RATE_LIMIT_SWEEP_EVERY", 250))
_SOFT_RATE_LIMIT_MAX_BUCKETS = max(1000, _env_int("SOFT_RATE_LIMIT_MAX_BUCKETS", 20000))
_SOFT_RATE_LIMIT_REQ_COUNTER = 0


def _rate_limit_client_ip():
    return _extract_client_ip(trust_proxy_headers=TRUST_PROXY_ENABLED)


def soft_rate_limit(bucket: str, *, user_id=None, limit: int = 5, window_seconds: float = 3.0, by_ip: bool = True):
    try:
        limit = max(1, int(limit or 1))
    except Exception:
        limit = 1
    try:
        window_seconds = max(0.25, float(window_seconds or 0.25))
    except Exception:
        window_seconds = 0.25

    keys = []
    try:
        if user_id not in (None, "", 0, "0"):
            keys.append(f"{bucket}:user:{int(user_id)}")
    except Exception:
        pass
    if by_ip:
        keys.append(f"{bucket}:ip:{_rate_limit_client_ip()}")

    if not keys:
        return None

    now = time.monotonic()
    retry_after = 0.0

    global _SOFT_RATE_LIMIT_REQ_COUNTER
    with _SOFT_RATE_LIMIT_LOCK:
        _SOFT_RATE_LIMIT_REQ_COUNTER += 1
        for key in keys:
            dq = _SOFT_RATE_LIMIT_BUCKETS[key]
            while dq and (now - dq[0]) > window_seconds:
                dq.popleft()
            if not dq:
                _SOFT_RATE_LIMIT_BUCKETS.pop(key, None)
                continue
            if len(dq) >= limit:
                retry_after = max(retry_after, window_seconds - (now - dq[0]))

        if retry_after > 0:
            response = jsonify({
                "error": "rate_limited",
                "message": "Слишком часто. Попробуй чуть медленнее.",
                "retry_after": round(max(0.1, retry_after), 2),
            })
            response.status_code = 429
            response.headers["Retry-After"] = str(max(1, int(round(retry_after))))
            return response

        for key in keys:
            _SOFT_RATE_LIMIT_BUCKETS[key].append(now)

        if (_SOFT_RATE_LIMIT_REQ_COUNTER % _SOFT_RATE_LIMIT_SWEEP_EVERY) == 0:
            stale_cutoff = now - max(30.0, window_seconds)
            stale_keys = [key for key, values in _SOFT_RATE_LIMIT_BUCKETS.items() if not values or values[-1] < stale_cutoff]
            for key in stale_keys:
                _SOFT_RATE_LIMIT_BUCKETS.pop(key, None)
            while len(_SOFT_RATE_LIMIT_BUCKETS) > _SOFT_RATE_LIMIT_MAX_BUCKETS:
                oldest_key = next(iter(_SOFT_RATE_LIMIT_BUCKETS), None)
                if oldest_key is None:
                    break
                _SOFT_RATE_LIMIT_BUCKETS.pop(oldest_key, None)

    return None



def display_wallet(wallet: str) -> str:
    return display_ton_wallet(normalize_ton_wallet(wallet))


def canonical_wallet(wallet: str) -> str:
    return canonical_ton_wallet(normalize_ton_wallet(wallet))


def is_valid_ton_wallet(wallet: str) -> bool:
    return bool(canonical_wallet(wallet))


def is_admin_user(user_id: int) -> bool:
    return str(user_id) == str(ADMIN_ID) if ADMIN_ID else False


def notify_admin_withdraw_request(*, request_id: int, user_id: int, amount_stars: int, fee_stars: int, gross_ton: float, fee_ton: float, net_ton: float, wallet: str) -> None:
    if not bot or not ADMIN_ID:
        return
    try:
        admin_chat_id = int(str(ADMIN_ID).strip())
    except Exception:
        return
    try:
        msg = (
            f"💸 <b>Новая заявка на вывод</b>\n"
            f"ID: <code>#{int(request_id)}</code>\n"
            f"User: <code>{int(user_id)}</code>\n"
            f"К получению: <b>{float(net_ton):.6f} TON</b>\n"
            f"Сумма до комиссии: {float(gross_ton):.6f} TON\n"
            f"Комиссия: {float(fee_ton):.6f} TON ({int(fee_stars)}⭐)\n"
            f"Списано: {int(amount_stars)}⭐\n"
            f"Кошелёк: <code>{wallet}</code>"
        )
        bot.send_message(admin_chat_id, msg)
    except Exception:
        logger.exception("Failed to notify admin about withdraw request: request_id=%s user_id=%s", request_id, user_id)




def publish_case_announcement(case_id: int):
    case = get_case_public(case_id, viewer_user_id=0)
    if not case:
        return {'ok': False, 'error': 'case_not_found'}
    if not bot:
        return {'ok': False, 'error': 'bot_unavailable'}
    channel = str(case.get('channel_username') or '').strip()
    if not channel:
        return {'ok': False, 'error': 'case_channel_invalid'}
    if not channel.startswith('@'):
        channel = '@' + channel.lstrip('@')

    price_ton = float(case.get('price_ton') or 0.0)
    price_stars = int(case.get('price_stars') or 0)
    items = list(case.get('items') or [])
    best_prize = None
    best_prize_score = -1
    for item in items:
        if str(item.get('item_type') or '') != 'nft':
            continue
        stars_value = int(item.get('stars_value') or 0)
        if stars_value <= 0:
            stars_value = int(round(float(item.get('ton_value') or 0.0) * float(STARS_PER_TON or 0)))
        if stars_value > best_prize_score:
            best_prize = item
            best_prize_score = stars_value
    best_prize_image_url = str((best_prize or {}).get('image_url') or '').strip()
    photo_candidates = []
    if best_prize_image_url:
        photo_candidates.append(best_prize_image_url)
    if best_prize:
        slug_source = str(best_prize.get('gift_code') or best_prize.get('display_name') or best_prize.get('gift_name') or '').strip().lower()
        slug = re.sub(r'[^a-z0-9]+', '', slug_source)
        name = str(best_prize.get('gift_name') or best_prize.get('display_name') or best_prize.get('gift_code') or '').strip()
        if slug and name and str(WEBAPP_URL or '').strip():
            proxy_url = f"{str(WEBAPP_URL).rstrip('/')}/gift_image_proxy?slug={quote_plus(slug)}&name={quote_plus(name)}"
            if proxy_url not in photo_candidates:
                photo_candidates.append(proxy_url)

    lines = [
        '📦 <b>Новый кейс</b>',
        f"<b>{case.get('title') or 'User Case'}</b>",
        f"Открытие: {price_ton:.3f} TON / {price_stars}⭐",
        f"Слотов внутри: {int(case.get('remaining_item_count') or 0)}",
    ]
    if str(CASES_CHANNEL_POST_TEMPLATE or '').strip():
        template_lines = str(CASES_CHANNEL_POST_TEMPLATE).splitlines()
        for raw_line in template_lines:
            line = str(raw_line or '').strip()
            if not line:
                continue
            lowered = line.lower()
            if 'мини-апп' in lowered:
                continue
            if 'открывай скорей' in lowered:
                continue
            if str(WEBAPP_URL or '').strip() and str(WEBAPP_URL).strip().lower() in lowered:
                continue
            lines.append(line)

    # fail-safe: never publish legacy link/cta text in case announcement body
    filtered_lines = []
    webapp_url_lc = str(WEBAPP_URL or '').strip().lower()
    for line in lines:
        line_text = str(line or '').strip()
        if not line_text:
            continue
        lowered = line_text.lower()
        if 'мини-апп' in lowered:
            continue
        if 'открывай скорей' in lowered:
            continue
        if webapp_url_lc and webapp_url_lc in lowered:
            continue
        filtered_lines.append(line_text)
    lines = filtered_lines

    open_cases_link = build_telegram_main_mini_app_link(f"screen_cases_case_{int(case_id)}")
    markup = telebot.types.InlineKeyboardMarkup()
    markup.add(telebot.types.InlineKeyboardButton(text='Открыть кейс', url=open_cases_link))

    try:
        message = None
        for photo_url in photo_candidates:
            try:
                message = bot.send_photo(
                    channel,
                    photo_url,
                    caption='\n'.join(lines),
                    parse_mode='HTML',
                    reply_markup=markup,
                )
                break
            except Exception:
                logger.exception('case_publish_photo_failed case_id=%s channel=%s image_url=%s', case_id, channel, photo_url)

        if message is None:
            message = bot.send_message(
                channel,
                '\n'.join(lines),
                parse_mode='HTML',
                disable_web_page_preview=True,
                reply_markup=markup,
            )

        with closing(connect()) as conn:
            conn.execute("UPDATE user_cases SET post_status='posted', post_error='', post_message_id=?, published_at=? WHERE id=?", (int(getattr(message, 'message_id', 0) or 0), int(time.time()), int(case_id)))
            conn.commit()
        return {'ok': True, 'message_id': int(getattr(message, 'message_id', 0) or 0)}
    except Exception as exc:
        with closing(connect()) as conn:
            conn.execute("UPDATE user_cases SET post_status='failed', post_error=? WHERE id=?", (str(exc), int(case_id)))
            conn.commit()
        return {'ok': False, 'error': 'case_publish_failed', 'message': str(exc)}

def build_referral_link(ref_code: str) -> str:
    return build_telegram_main_mini_app_link(ref_code)


def create_stars_invoice_link(user_id: int, amount: int):
    payload = f"stars:{user_id}:{amount}:{uuid.uuid4().hex}"
    return create_custom_stars_invoice_link(
        title=f"{amount} Stars",
        description=f"Пополнение игрового баланса на {amount}⭐",
        payload=payload,
        amount=amount,
        label=f"{amount} Stars",
    ), payload


def create_custom_stars_invoice_link(title: str, description: str, payload: str, amount: int, label: str = ''):
    url = f"https://api.telegram.org/bot{API_TOKEN}/createInvoiceLink"
    data = {
        "title": str(title or 'Оплата'),
        "description": str(description or 'Оплата'),
        "payload": str(payload or ''),
        "currency": "XTR",
        "prices": json.dumps([
            {"label": str(label or title or 'Оплата'), "amount": int(amount)}
        ]),
        "provider_token": "",
    }
    try:
        response = requests.post(url, data=data, timeout=(3, 5))
        result = response.json()
    except requests.RequestException as exc:
        raise ValueError(f"telegram_invoice_unavailable: {exc}") from exc
    except ValueError as exc:
        raise ValueError(f"telegram_invoice_invalid_response: {exc}") from exc
    if not result.get("ok"):
        raise ValueError(result)
    return result["result"]


ROUTE_DEPS = dict(globals())
register_public_routes(app, ROUTE_DEPS)
register_user_routes(app, ROUTE_DEPS)
register_payment_routes(app, ROUTE_DEPS)
register_admin_routes(app, ROUTE_DEPS)
register_gift_routes(app, ROUTE_DEPS)
register_crash_routes(app, ROUTE_DEPS)
register_mines_routes(app, ROUTE_DEPS)
register_case_routes(app, ROUTE_DEPS)
register_store_routes(app, ROUTE_DEPS)
register_staking_routes(app, ROUTE_DEPS)

register_telegram_handlers(bot, dict(globals()))

def run_bot_polling():
    if not bot:
        return

    while True:
        try:
            print("Starting Telegram bot polling...")
            bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=20)
        except Exception as e:
            print("Polling error:", e)
            time.sleep(10)


def run_gift_listener():
    if not AUTO_GIFT_SYNC_ENABLED:
        print("Gift listener disabled: AUTO_GIFT_SYNC_ENABLED=0")
        return

    try:
        from userbot_gifts import main as gift_listener_main
        asyncio.run(gift_listener_main())
    except Exception as e:
        print("Gift listener error:", e)
        traceback.print_exc()


_TON_RECONCILE_THREAD = None
_TON_RECONCILE_LOCK = threading.Lock()


def run_ton_invoice_reconciler():
    enabled = str(os.getenv("TON_INVOICE_RECONCILE_ENABLED", "1")).strip().lower() in {"1", "true", "yes", "on"}
    if not enabled:
        logger.info("TON invoice reconciler disabled")
        return

    interval_seconds = max(5, int(float(os.getenv("TON_INVOICE_RECONCILE_INTERVAL_SECONDS", "12"))))
    batch_limit = max(1, min(200, int(float(os.getenv("TON_INVOICE_RECONCILE_BATCH_LIMIT", "25")))))
    lookback_seconds = max(300, int(float(os.getenv("TON_INVOICE_RECONCILE_LOOKBACK_SECONDS", str(3 * 86400)))))
    chain_match_window_seconds = max(
        300,
        int(float(os.getenv("TON_INVOICE_CHAIN_MATCH_WINDOW_SECONDS", str(max(900, int(TON_INVOICE_LIFETIME or 300) + 600))))),
    )
    paid_statuses = {"paid", "completed", "success", "succeeded", "confirmed"}

    logger.info(
        "TON invoice reconciler started interval=%ss batch=%s lookback=%ss",
        interval_seconds,
        batch_limit,
        lookback_seconds,
    )

    while True:
        now = int(time.time())
        try:
            with closing(connect()) as conn:
                rows = conn.execute(
                    """
                    SELECT invoice_id, amount_nano, pay_to_address, created_at
                    FROM ton_invoices
                    WHERE credited_at=0
                      AND created_at>=?
                      AND status IN ('pending', 'paid', 'completed', 'success', 'succeeded', 'confirmed')
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (now - lookback_seconds, int(batch_limit)),
                ).fetchall()

            open_invoices = []
            for row in rows:
                try:
                    item = dict(row)
                except Exception:
                    item = {}
                invoice_id = str(item.get("invoice_id") or "").strip()
                if invoice_id:
                    open_invoices.append(item)

            wallet_messages = {}
            for wallet in {
                canonical_ton_wallet((item.get("pay_to_address") or ""))
                for item in open_invoices
                if str(item.get("pay_to_address") or "").strip()
            }:
                if not wallet:
                    continue
                try:
                    wallet_messages[wallet] = fetch_incoming_messages(
                        wallet,
                        start_utime=now - lookback_seconds,
                        limit=max(50, batch_limit * 3),
                    )
                except Exception as exc:
                    logger.warning("ton_reconciler_chain_fetch_failed wallet=%s error=%s", wallet, str(exc))
                    wallet_messages[wallet] = []

            def _find_unique_chain_message(invoice_row):
                invoice_wallet = canonical_ton_wallet(invoice_row.get("pay_to_address") or "")
                amount_nano = str(invoice_row.get("amount_nano") or "").strip()
                created_at = int(invoice_row.get("created_at") or 0)
                if not invoice_wallet or not amount_nano or created_at <= 0:
                    return None

                for message in wallet_messages.get(invoice_wallet, []):
                    if message.get("bounced"):
                        continue
                    if str(message.get("value") or "").strip() != amount_nano:
                        continue
                    message_created_at = int(message.get("created_at") or 0)
                    if message_created_at < created_at or message_created_at > created_at + chain_match_window_seconds:
                        continue
                    if has_ton_deposit_chain_reference(message.get("tx_hash"), message.get("hash")):
                        continue

                    candidate_count = 0
                    for candidate in open_invoices:
                        if candidate.get("_matched"):
                            continue
                        candidate_wallet = canonical_ton_wallet(candidate.get("pay_to_address") or "")
                        if candidate_wallet != invoice_wallet:
                            continue
                        if str(candidate.get("amount_nano") or "").strip() != amount_nano:
                            continue
                        candidate_created_at = int(candidate.get("created_at") or 0)
                        if candidate_created_at <= message_created_at <= candidate_created_at + chain_match_window_seconds:
                            candidate_count += 1
                            if candidate_count > 1:
                                break
                    if candidate_count == 1:
                        return message
                return None

            for invoice_row in open_invoices:
                invoice_id = str(invoice_row.get("invoice_id") or "").strip()
                try:
                    remote_invoice = fetch_invoice(invoice_id)
                    remote_status = str(remote_invoice.get("status") or "pending").strip().lower()
                    paid_by_address = str(remote_invoice.get("paid_by_address") or "").strip()
                    update_ton_invoice_status(invoice_id, remote_status, paid_by_address)
                    if remote_status in paid_statuses:
                        credit_result = mark_ton_invoice_paid_and_credit(
                            invoice_id=invoice_id,
                            paid_by_address=paid_by_address,
                            source="reconciler",
                            pay_to_address=remote_invoice.get("pay_to_address", ""),
                        )
                        if credit_result.get("ok") and not credit_result.get("already_done"):
                            invoice_row["_matched"] = True
                            logger.info("ton_reconciler_credited invoice_id=%s status=%s", invoice_id, remote_status)
                        elif credit_result.get("ok"):
                            invoice_row["_matched"] = True
                        elif not credit_result.get("ok"):
                            logger.warning(
                                "ton_reconciler_credit_blocked invoice_id=%s status=%s error=%s",
                                invoice_id,
                                remote_status,
                                str(credit_result.get("error") or "credit_failed"),
                            )
                    else:
                        chain_message = _find_unique_chain_message(invoice_row)
                        if chain_message:
                            chain_meta = ";".join(
                                part
                                for part in (
                                    f"chain_tx_hash={str(chain_message.get('tx_hash') or '').strip()}",
                                    f"chain_msg_hash={str(chain_message.get('hash') or '').strip()}",
                                    f"chain_body_hash={str(chain_message.get('body_hash') or '').strip()}",
                                    f"chain_created_at={int(chain_message.get('created_at') or 0)}",
                                )
                                if not part.endswith("=")
                            )
                            credit_result = mark_ton_invoice_paid_and_credit(
                                invoice_id=invoice_id,
                                paid_by_address=str(chain_message.get("source") or "").strip(),
                                source="reconciler_onchain",
                                pay_to_address=str(chain_message.get("destination") or "").strip(),
                                credit_meta=chain_meta,
                            )
                            if credit_result.get("ok") and not credit_result.get("already_done"):
                                invoice_row["_matched"] = True
                                logger.info(
                                    "ton_reconciler_onchain_credited invoice_id=%s tx_hash=%s msg_hash=%s",
                                    invoice_id,
                                    str(chain_message.get("tx_hash") or ""),
                                    str(chain_message.get("hash") or ""),
                                )
                            elif credit_result.get("ok"):
                                invoice_row["_matched"] = True
                            elif not credit_result.get("ok"):
                                logger.warning(
                                    "ton_reconciler_onchain_credit_blocked invoice_id=%s error=%s",
                                    invoice_id,
                                    str(credit_result.get("error") or "credit_failed"),
                                )
                except Exception as exc:
                    logger.warning("ton_reconciler_invoice_failed invoice_id=%s error=%s", invoice_id, str(exc))
        except Exception as exc:
            logger.warning("ton_reconciler_cycle_failed error=%s", str(exc))

        time.sleep(interval_seconds)


def ensure_ton_invoice_reconciler_started():
    global _TON_RECONCILE_THREAD
    with _TON_RECONCILE_LOCK:
        if _TON_RECONCILE_THREAD and _TON_RECONCILE_THREAD.is_alive():
            return
        _TON_RECONCILE_THREAD = threading.Thread(target=run_ton_invoice_reconciler, daemon=True)
        _TON_RECONCILE_THREAD.start()


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    ensure_crash_engine_started()

    if bot:
        polling_thread = threading.Thread(target=run_bot_polling, daemon=True)
        polling_thread.start()

    if AUTO_GIFT_SYNC_ENABLED:
        gift_listener_thread = threading.Thread(target=run_gift_listener, daemon=True)
        gift_listener_thread.start()

    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)
