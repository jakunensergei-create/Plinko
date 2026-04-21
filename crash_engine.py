import logging
import math
import os
import threading
import time
import hashlib
from pathlib import Path
from secrets import SystemRandom, token_hex

from dotenv import load_dotenv
from config import (
    CRASH_BANKROLL_STARS,
    CRASH_BANKROLL_TON,
    CRASH_BOT_AVATARS,
    CRASH_BOT_NAMES,
    CRASH_BOTS_AUTO_CASHOUT_MAX,
    CRASH_BOTS_AUTO_CASHOUT_MIN,
    CRASH_BOTS_ENABLED,
    CRASH_BOTS_MAX_BET_STARS,
    CRASH_BOTS_MAX_BET_TON,
    CRASH_BOTS_MAX_COUNT,
    CRASH_BOTS_MIN_BET_STARS,
    CRASH_BOTS_MIN_BET_TON,
    CRASH_BOTS_MIN_COUNT,
    CRASH_ENABLED,
    CRASH_GROW_BANKROLL_FROM_LOSSES,
    CRASH_MAX_PAYOUT_BANKROLL_PERCENT,
    CRASH_GROWTH_RATE,
    CRASH_HISTORY_LIMIT,
    CRASH_HOUSE_EDGE,
    CRASH_MAX_BET_STARS,
    CRASH_MAX_BET_TON,
    CRASH_MAX_MULTIPLIER,
    CRASH_MIN_BET_STARS,
    CRASH_MIN_BET_TON,
    CRASH_MIN_CRASH_POINT,
    CRASH_ROUND_COOLDOWN_MS,
    CRASH_RTP,
    CRASH_SPEED_FACTOR,
    CRASH_START_DELAY_MS,
    CRASH_TICK_MS,
    CRASH_UI_CASHOUT_MARKER_HOLD_MS,
    CRASH_UI_CRASH_FX_MS,
    CRASH_UI_HIDDEN_RENDER_DELAY_MS,
    CRASH_UI_HISTORY_PAGE_LIMIT,
    CRASH_UI_LIVE_PLAYERS_SYNC_MS,
    CRASH_UI_SMOKE_DELAY_EARLY_MS,
    CRASH_UI_SMOKE_DELAY_LATE_MS,
    CRASH_UI_SMOKE_LIFETIME_MS,
    CRASH_UI_SMOKE_MAX_PUFFS,
    CRASH_UI_TAKEOFF_MS,
    CRASH_POLL_CRASHED_MS,
    CRASH_POLL_FLYING_ACTIVE_MS,
    CRASH_POLL_FLYING_IDLE_MS,
    CRASH_POLL_WAITING_MS,
    get_stars_per_ton,
)
from database import (
    add_crash_round_event,
    add_crash_round_summary,
    add_feed,
    apply_atomic_balance_tx_ledger,
    award_referral_loss_ton,
    get_crash_bankroll,
    get_crash_user_settings,
    get_public_user_profiles,
    get_user_balances,
    list_recent_crash_rounds,
    set_crash_user_settings,
)
from store_service import create_store_listing


logger = logging.getLogger("crash-engine")
_rng = SystemRandom()
_BOT_NAMES = tuple(CRASH_BOT_NAMES)
_BOT_AVATARS = ("✈️", "🚀", "🛩️", "🌪️", "⚡", "🦊", "🎯", "🔥")
_ENV_FILE = Path(__file__).resolve().parent / ".env"
_ENV_RELOAD_LOCK = threading.Lock()
_ENV_LAST_MTIME_NS = None


def _now_ms():
    return int(time.time() * 1000)


def _round_ton(value):
    return round(float(value or 0.0), 6)


def _round_multiplier(value):
    return round(max(1.0, float(value or 1.0)), 2)


def _clamp_ratio(value, default=0.0):
    try:
        numeric = float(value)
    except Exception:
        numeric = float(default)
    return max(0.0, min(0.99, numeric))


def _crash_commit_payload(round_id, crash_point, server_seed):
    return f"{int(round_id)}:{_round_multiplier(crash_point):.2f}:{str(server_seed or '')}"


def _crash_commit_hash(round_id, crash_point, server_seed):
    payload = _crash_commit_payload(round_id, crash_point, server_seed)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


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


def _reload_dotenv_if_changed():
    global _ENV_LAST_MTIME_NS
    try:
        mtime_ns = int(_ENV_FILE.stat().st_mtime_ns)
    except Exception:
        return
    with _ENV_RELOAD_LOCK:
        if _ENV_LAST_MTIME_NS == mtime_ns:
            return
        load_dotenv(dotenv_path=_ENV_FILE, override=True)
        _ENV_LAST_MTIME_NS = mtime_ns


def _env_float(name, default):
    try:
        raw = os.getenv(name)
        if raw is None:
            return float(default)
        return float(str(raw).strip())
    except Exception:
        return float(default)


def _env_int(name, default):
    try:
        raw = os.getenv(name)
        if raw is None:
            return int(default)
        return int(float(str(raw).strip()))
    except Exception:
        return int(default)


def _env_bool(name, default):
    raw = os.getenv(name)
    if raw is None:
        return bool(default)
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _env_ratio(name, default):
    raw = os.getenv(name)
    if raw is None:
        numeric = float(default)
    else:
        try:
            numeric = float(str(raw).strip())
        except Exception:
            numeric = float(default)
    if numeric > 1.0:
        numeric = numeric / 100.0
    return _clamp_ratio(numeric, default=default)


def _crash_settings():
    _reload_dotenv_if_changed()
    crash_rtp = _env_float("CRASH_RTP", CRASH_RTP)
    return {
        "enabled": _env_bool("CRASH_ENABLED", CRASH_ENABLED),
        "rtp": float(crash_rtp),
        "min_stars": _env_int("CRASH_MIN_BET_STARS", CRASH_MIN_BET_STARS),
        "max_stars": _env_int("CRASH_MAX_BET_STARS", CRASH_MAX_BET_STARS),
        "min_ton": _env_float("CRASH_MIN_BET_TON", CRASH_MIN_BET_TON),
        "max_ton": _env_float("CRASH_MAX_BET_TON", CRASH_MAX_BET_TON),
        "bankroll_stars": _env_int("CRASH_BANKROLL_STARS", CRASH_BANKROLL_STARS),
        "bankroll_ton": _env_float("CRASH_BANKROLL_TON", CRASH_BANKROLL_TON),
        "speed": _env_float("CRASH_SPEED_FACTOR", CRASH_SPEED_FACTOR),
        "history_limit": _env_int("CRASH_HISTORY_LIMIT", CRASH_HISTORY_LIMIT),
        "grow_bankroll_from_losses": _env_bool("CRASH_GROW_BANKROLL_FROM_LOSSES", CRASH_GROW_BANKROLL_FROM_LOSSES),
        "max_payout_bankroll_percent": _env_ratio("CRASH_MAX_PAYOUT_BANKROLL_PERCENT", CRASH_MAX_PAYOUT_BANKROLL_PERCENT),
        "bots_enabled": _env_bool("CRASH_BOTS_ENABLED", CRASH_BOTS_ENABLED),
        "bots_min_count": _env_int("CRASH_BOTS_MIN_COUNT", CRASH_BOTS_MIN_COUNT),
        "bots_max_count": _env_int("CRASH_BOTS_MAX_COUNT", CRASH_BOTS_MAX_COUNT),
        "bots_min_bet_stars": _env_int("CRASH_BOTS_MIN_BET_STARS", CRASH_BOTS_MIN_BET_STARS),
        "bots_max_bet_stars": _env_int("CRASH_BOTS_MAX_BET_STARS", CRASH_BOTS_MAX_BET_STARS),
        "bots_min_bet_ton": _env_float("CRASH_BOTS_MIN_BET_TON", CRASH_BOTS_MIN_BET_TON),
        "bots_max_bet_ton": _env_float("CRASH_BOTS_MAX_BET_TON", CRASH_BOTS_MAX_BET_TON),
        "bots_auto_cashout_min": _env_float("CRASH_BOTS_AUTO_CASHOUT_MIN", CRASH_BOTS_AUTO_CASHOUT_MIN),
        "bots_auto_cashout_max": _env_float("CRASH_BOTS_AUTO_CASHOUT_MAX", CRASH_BOTS_AUTO_CASHOUT_MAX),
    }


def _current_growth_rate():
    settings = _crash_settings()
    growth_rate = _env_float("CRASH_GROWTH_RATE", CRASH_GROWTH_RATE)
    return max(0.01, float(growth_rate) * max(0.1, float(settings["speed"])))


def _stars_to_ton(stars, rate=None):
    stars_rate = float(rate or get_stars_per_ton() or 0)
    if stars_rate <= 0:
        return 0.0
    return _round_ton(float(stars or 0) / stars_rate)


def _ton_to_stars(ton, rate=None):
    stars_rate = float(rate or get_stars_per_ton() or 0)
    if stars_rate <= 0:
        return 0
    return max(0, int(round(float(ton or 0.0) * stars_rate)))


class CrashEngine:
    def __init__(self):
        self._lock = threading.RLock()
        self._thread = None
        self._running = False
        self._round = None
        self._queued_bets = {}
        self._bot_bets = {}
        self._last_crashed_round_id = 0
        try:
            last_history = list_recent_crash_rounds(limit=1)
        except Exception as exc:
            logger.warning("Crash history unavailable during startup: %s", exc)
            last_history = []
        self._round_seq = int((last_history[0] or {}).get("round_id") or 0) if last_history else 0
        self._history_cache = list(last_history or [])
        self._history_cache_loaded_at = _now_ms() if last_history else 0
        self._bankroll_cache = None
        self._bankroll_cache_loaded_at = 0
        self._user_prefs_cache = {}
        self._last_fair_round = {
            "round_id": 0,
            "crash_point": 0.0,
            "crash_commit": "",
            "crash_seed": "",
        }

    def _recent_history_locked(self, limit, settings):
        limit = max(1, int(limit or 1))
        now = _now_ms()
        if self._history_cache and (now - int(self._history_cache_loaded_at or 0)) < 2000:
            return list(self._history_cache[:limit])
        history_limit = max(limit, int(settings.get("history_limit") or CRASH_HISTORY_LIMIT))
        history = list_recent_crash_rounds(limit=history_limit)
        self._history_cache = list(history or [])
        self._history_cache_loaded_at = now
        return list(self._history_cache[:limit])

    def _bankroll_locked(self, settings):
        now = _now_ms()
        if self._bankroll_cache is not None and (now - int(self._bankroll_cache_loaded_at or 0)) < 2000:
            return dict(self._bankroll_cache)
        bankroll = get_crash_bankroll(
            base_stars=int(settings["bankroll_stars"]),
            base_ton=float(settings["bankroll_ton"]),
            grow_with_round_results=bool(settings.get("grow_bankroll_from_losses")),
        )
        self._bankroll_cache = dict(bankroll or {})
        self._bankroll_cache_loaded_at = now
        return dict(self._bankroll_cache)

    def _user_prefs_locked(self, user_id, force_reload=False):
        uid = int(user_id or 0)
        if uid <= 0:
            return {"auto_cashout_value": 1.0, "auto_cashout_enabled": False}
        now = _now_ms()
        cached = self._user_prefs_cache.get(uid)
        if (
            not force_reload
            and cached
            and (now - int(cached.get("loaded_at") or 0)) < 5000
        ):
            return dict(cached["prefs"])
        prefs = get_crash_user_settings(uid)
        normalized = {
            "auto_cashout_value": max(1.0, float((prefs or {}).get("auto_cashout_value") or 1.0)),
            "auto_cashout_enabled": bool((prefs or {}).get("auto_cashout_enabled")),
        }
        self._user_prefs_cache[uid] = {
            "loaded_at": now,
            "prefs": normalized,
        }
        return dict(normalized)

    def _cap_cashout_by_bankroll_locked(self, bet, multiplier, settings):
        cap_ratio = _clamp_ratio(
            settings.get("max_payout_bankroll_percent"),
            default=float(CRASH_MAX_PAYOUT_BANKROLL_PERCENT or 0.05),
        )
        if cap_ratio <= 0:
            return _round_multiplier(multiplier), None, None, False

        bankroll = self._bankroll_locked(settings)
        currency = str((bet or {}).get("currency") or "stars").strip().lower()
        capped = False

        if currency == "stars":
            bet_stars = max(0, int((bet or {}).get("bet_stars") or 0))
            if bet_stars <= 0:
                return _round_multiplier(multiplier), 0, None, False
            raw_profit_stars = max(0, int(round(float(bet_stars) * max(0.0, float(multiplier) - 1.0))))
            max_profit_stars = max(0, int(math.floor(float(bankroll.get("stars") or 0) * cap_ratio)))
            capped_profit_stars = min(raw_profit_stars, max_profit_stars)
            capped = capped_profit_stars < raw_profit_stars
            payout_stars = max(0, int(bet_stars + capped_profit_stars))
            effective_multiplier = _round_multiplier(float(payout_stars) / max(1, bet_stars))
            return effective_multiplier, payout_stars, None, capped

        bet_ton = _round_ton((bet or {}).get("bet_ton") or 0.0)
        if bet_ton <= 0:
            return _round_multiplier(multiplier), None, 0.0, False
        raw_profit_ton = _round_ton(float(bet_ton) * max(0.0, float(multiplier) - 1.0))
        max_profit_ton = _round_ton(float(bankroll.get("ton") or 0.0) * cap_ratio)
        capped_profit_ton = min(raw_profit_ton, max_profit_ton)
        capped = capped_profit_ton < raw_profit_ton
        payout_ton = capped_profit_ton if currency == "nft" else _round_ton(float(bet_ton) + float(capped_profit_ton))
        effective_multiplier = _round_multiplier(1.0 + (float(capped_profit_ton) / bet_ton))
        return effective_multiplier, None, payout_ton, capped

    def _build_bot_bets_locked(self, round_id, settings):
        if not settings.get("bots_enabled"):
            return {}

        min_count = max(0, int(settings.get("bots_min_count") or 0))
        max_count = max(min_count, int(settings.get("bots_max_count") or 0))
        bot_count = _rng.randint(min_count, max_count) if max_count > 0 else 0
        if bot_count <= 0:
            return {}

        min_stars = max(0, int(settings.get("bots_min_bet_stars") or 0))
        max_stars = max(min_stars, int(settings.get("bots_max_bet_stars") or 0))
        min_ton = max(0.0, float(settings.get("bots_min_bet_ton") or 0.0))
        max_ton = max(min_ton, float(settings.get("bots_max_bet_ton") or 0.0))
        auto_min = max(1.01, float(settings.get("bots_auto_cashout_min") or 1.10))
        auto_max = max(auto_min, float(settings.get("bots_auto_cashout_max") or auto_min))

        can_use_stars = max_stars > 0
        can_use_ton = max_ton > 0
        if not can_use_stars and not can_use_ton:
            return {}

        bot_names = tuple(CRASH_BOT_NAMES) or _BOT_NAMES
        bot_avatars = tuple(CRASH_BOT_AVATARS) or _BOT_AVATARS
        bots = {}
        for index in range(bot_count):
            currency = "stars"
            if can_use_stars and can_use_ton:
                currency = "ton" if _rng.random() >= 0.5 else "stars"
            elif can_use_ton:
                currency = "ton"

            if currency == "ton":
                amount_ton = round(_rng.uniform(min_ton, max_ton), 2)
                amount_ton = max(min_ton, amount_ton)
                amount_stars = _ton_to_stars(amount_ton)
                amount_value = amount_ton
            else:
                amount_stars = _rng.randint(min_stars, max_stars) if max_stars > min_stars else max_stars
                amount_stars = max(min_stars, amount_stars)
                amount_ton = _stars_to_ton(amount_stars)
                amount_value = amount_stars

            bot_id = -(int(round_id) * 100 + index + 1)
            auto_cashout_at = round(_rng.uniform(auto_min, auto_max), 2)
            bots[bot_id] = {
                "user_id": bot_id,
                "kind": "bot",
                "name": bot_names[index % len(bot_names)],
                "display_name": bot_names[index % len(bot_names)],
                "avatar": bot_avatars[index % len(bot_avatars)],
                "currency": currency,
                "amount_value": amount_value,
                "bet_stars": int(amount_stars),
                "bet_ton": _round_ton(amount_ton),
                "status": "waiting",
                "entry_multiplier": 1.0,
                "cashed_multiplier": 0.0,
                "cashed_at_ms": 0,
                "payout_stars": 0,
                "payout_ton": 0.0,
                "placed_at_ms": _now_ms(),
                "is_me": False,
                "auto_cashout_at": auto_cashout_at,
            }
        return bots

    def start(self):
        with self._lock:
            if self._running:
                return
            self._running = True
            self._ensure_waiting_round_locked()
            self._thread = threading.Thread(target=self._loop, name="crash-engine", daemon=True)
            self._thread.start()
            logger.info("Crash engine started")

    def _loop(self):
        while self._running:
            try:
                self._tick()
            except Exception:
                logger.exception("Crash engine tick failed")
            time.sleep(max(0.03, float(CRASH_TICK_MS) / 1000.0))

    def _tick(self):
        with self._lock:
            self._ensure_waiting_round_locked()
            round_data = self._round
            if not round_data:
                return

            now = _now_ms()
            if round_data["status"] == "waiting":
                if now >= int(round_data["waiting_until_ms"]):
                    round_data["status"] = "flying"
                    round_data["round_started_ms"] = now
                    for bet in round_data["bets"].values():
                        if bet["status"] == "waiting":
                            bet["status"] = "active"
                            bet["entry_multiplier"] = 1.0
                    for bet in self._bot_bets.values():
                        if bet["status"] == "waiting":
                            bet["status"] = "active"
                            bet["entry_multiplier"] = 1.0
            elif round_data["status"] == "flying":
                multiplier = self._current_multiplier_locked(now_ms=now)
                self._run_auto_cashout_locked(multiplier)
                self._run_bot_auto_cashout_locked(multiplier)
                if multiplier >= float(round_data["crash_point"]):
                    self._finish_round_locked(crash_point=float(round_data["crash_point"]))
            elif round_data["status"] == "crashed":
                if now >= int(round_data["cooldown_until_ms"]):
                    self._ensure_waiting_round_locked(force_new=True)

    def _generate_crash_point_locked(self):
        _reload_dotenv_if_changed()
        u = min(0.999999, max(0.000001, _rng.random()))
        crash_rtp = _clamp_ratio(_env_float("CRASH_RTP", CRASH_RTP), default=0.90)
        crash_house_edge_cfg = _clamp_ratio(
            _env_float("CRASH_HOUSE_EDGE", max(0.0, 1.0 - float(crash_rtp))),
            default=max(0.0, 1.0 - float(crash_rtp)),
        )
        # RTP target is authoritative for safety: do not allow a softer edge than RTP implies.
        crash_house_edge = max(crash_house_edge_cfg, max(0.0, 1.0 - float(crash_rtp)))
        max_multiplier = _env_float("CRASH_MAX_MULTIPLIER", CRASH_MAX_MULTIPLIER)
        min_crash_point = _env_float("CRASH_MIN_CRASH_POINT", CRASH_MIN_CRASH_POINT)
        raw = (1.0 - float(crash_house_edge)) / (1.0 - u)
        clamped = min(float(max_multiplier), max(float(min_crash_point), raw))
        return _round_multiplier(clamped)

    def _ensure_waiting_round_locked(self, force_new=False):
        if self._round and not force_new:
            return
        self._round_seq += 1
        now = _now_ms()
        bets = self._queued_bets
        self._queued_bets = {}
        for bet in bets.values():
            bet["round_id"] = self._round_seq
            bet["status"] = "waiting"
            bet["entry_multiplier"] = 1.0
            bet["queued_for_round"] = self._round_seq
        settings = _crash_settings()
        self._bot_bets = self._build_bot_bets_locked(self._round_seq, settings)
        crash_point = self._generate_crash_point_locked()
        crash_seed = token_hex(32)
        crash_commit = _crash_commit_hash(self._round_seq, crash_point, crash_seed)
        self._round = {
            "round_id": self._round_seq,
            "status": "waiting",
            "created_at_ms": now,
            "waiting_until_ms": now + int(CRASH_START_DELAY_MS),
            "round_started_ms": 0,
            "cooldown_until_ms": 0,
            "crash_point": crash_point,
            "crash_commit": crash_commit,
            "crash_seed": crash_seed,
            "bets": bets,
        }

    def _current_multiplier_locked(self, now_ms=None):
        round_data = self._round
        if not round_data:
            return 1.0
        if round_data["status"] == "crashed":
            return float(round_data["crash_point"])
        if round_data["status"] != "flying":
            return 1.0
        started = int(round_data.get("round_started_ms") or 0)
        if started <= 0:
            return 1.0
        elapsed = max(0.0, (float(now_ms or _now_ms()) - started) / 1000.0)
        return max(1.0, math.exp(_current_growth_rate() * elapsed))

    def _find_user_bet_locked(self, user_id):
        uid = int(user_id)
        if self._round and uid in self._round["bets"]:
            return self._round["bets"][uid]
        return self._queued_bets.get(uid)

    def save_user_prefs(self, user_id, auto_cashout_value=1.0, auto_cashout_enabled=False):
        prefs = set_crash_user_settings(
            user_id,
            auto_cashout_value=auto_cashout_value,
            auto_cashout_enabled=auto_cashout_enabled,
        )
        self._user_prefs_cache[int(user_id)] = {
            "loaded_at": _now_ms(),
            "prefs": {
                "auto_cashout_value": max(1.0, float((prefs or {}).get("auto_cashout_value") or 1.0)),
                "auto_cashout_enabled": bool((prefs or {}).get("auto_cashout_enabled")),
            },
        }
        return prefs

    def place_bet(self, user_id, currency="stars", amount_value=0, bet_stars=0, bet_ton=0.0, nft_payload=None):
        with self._lock:
            settings = _crash_settings()
            if not settings["enabled"]:
                return {"error": "crash_disabled", "message": "Crash mode is disabled"}, 403

            user_id = int(user_id)
            currency = str(currency or "stars").strip().lower()
            if self._find_user_bet_locked(user_id):
                return {"error": "bet_exists", "message": "Bet already exists", "state": self.get_state(user_id)}, 400

            stars_rate = float(get_stars_per_ton() or 0)
            bet_stars = max(0, int(bet_stars or 0))
            bet_ton = _round_ton(bet_ton)
            if currency == "ton":
                if bet_ton < float(settings["min_ton"]) or bet_ton > float(settings["max_ton"]):
                    return {"error": "invalid_bet", "message": f"TON bet must be between {settings['min_ton']} and {settings['max_ton']}"}, 400
                round_id = int(self._round["round_id"] if self._round else 0)
                if not apply_atomic_balance_tx_ledger(
                    user_id,
                    balance_amount=-bet_ton,
                    balance_currency="ton",
                    tx_type="crash_bet",
                    tx_amount=-bet_ton,
                    tx_status="done",
                    tx_meta=f"round_id={round_id};currency=ton;bet_ton={bet_ton}",
                    tx_currency="ton",
                    ledger_from_user_id=user_id,
                    ledger_to_user_id=0,
                    ledger_amount=bet_ton,
                    ledger_currency="ton",
                    ledger_entry_group="crash_bet",
                    ledger_reference_type="crash_round",
                    ledger_reference_id=round_id,
                    ledger_meta=f"user_id={user_id};currency=ton",
                ):
                    return {"error": "insufficient_balance", "message": "Insufficient TON balance"}, 400
            elif currency == "nft":
                gift = dict(nft_payload or {})
                gift_code = str(gift.get("gift_code") or "").strip()
                gift_name = str(gift.get("gift_name") or gift.get("display_name") or gift_code)
                stars_value = max(0, int(gift.get("stars_value") or bet_stars or 0))
                ton_value = _round_ton(gift.get("ton_value") or bet_ton or _stars_to_ton(stars_value, stars_rate))
                if not gift_code or ton_value <= 0:
                    return {"error": "gift_invalid", "message": "NFT bet is invalid"}, 400
                round_id = int(self._round["round_id"] if self._round else 0)
                if not apply_atomic_balance_tx_ledger(
                    user_id,
                    balance_amount=0,
                    balance_currency="stars",
                    tx_type="crash_bet",
                    tx_amount=0,
                    tx_status="done",
                    tx_meta=f"round_id={round_id};currency=nft;gift_code={gift_code};gift_name={gift_name};bet_ton={ton_value};bet_stars={stars_value}",
                    tx_currency="stars",
                    ledger_from_user_id=user_id,
                    ledger_to_user_id=0,
                    ledger_amount=ton_value,
                    ledger_currency="ton",
                    ledger_entry_group="crash_bet",
                    ledger_reference_type="crash_round",
                    ledger_reference_id=round_id,
                    ledger_meta=f"user_id={user_id};currency=nft;gift_code={gift_code}",
                    gift_code=gift_code,
                    gift_name=gift_name,
                    gift_qty_delta=-1,
                    gift_stars_value=stars_value,
                ):
                    return {"error": "gift_inventory_error", "message": "Gift is unavailable"}, 400
                bet_stars = stars_value or _ton_to_stars(ton_value, stars_rate)
                bet_ton = ton_value
            else:
                if bet_stars < int(settings["min_stars"]) or bet_stars > int(settings["max_stars"]):
                    return {"error": "invalid_bet", "message": f"Stars bet must be between {settings['min_stars']} and {settings['max_stars']}"}, 400
                round_id = int(self._round["round_id"] if self._round else 0)
                if not apply_atomic_balance_tx_ledger(
                    user_id,
                    balance_amount=-bet_stars,
                    balance_currency="stars",
                    tx_type="crash_bet",
                    tx_amount=-bet_stars,
                    tx_status="done",
                    tx_meta=f"round_id={round_id};currency=stars;bet_stars={bet_stars}",
                    tx_currency="stars",
                    ledger_from_user_id=user_id,
                    ledger_to_user_id=0,
                    ledger_amount=bet_stars,
                    ledger_currency="stars",
                    ledger_entry_group="crash_bet",
                    ledger_reference_type="crash_round",
                    ledger_reference_id=round_id,
                    ledger_meta=f"user_id={user_id};currency=stars",
                ):
                    return {"error": "insufficient_balance", "message": "Insufficient Stars balance"}, 400
                bet_ton = _stars_to_ton(bet_stars, stars_rate)

            target = self._queued_bets
            target_status = "queued"
            queued_for_next_round = True
            if self._round and self._round["status"] == "waiting":
                target = self._round["bets"]
                target_status = "waiting"
                queued_for_next_round = False

            bet = {
                "user_id": user_id,
                "currency": currency,
                "amount_value": float(amount_value or (bet_ton if currency in {"ton", "nft"} else bet_stars) or 0),
                "bet_stars": bet_stars,
                "bet_ton": bet_ton,
                "status": target_status,
                "entry_multiplier": 1.0,
                "cashed_multiplier": 0.0,
                "cashed_at_ms": 0,
                "payout_stars": 0,
                "payout_ton": 0.0,
                "placed_at_ms": _now_ms(),
                "is_me": False,
            }
            if currency == "nft":
                bet["gift_code"] = str((nft_payload or {}).get("gift_code") or "")
                bet["gift_name"] = str((nft_payload or {}).get("gift_name") or (nft_payload or {}).get("display_name") or "NFT")
                bet["gift_image_url"] = str((nft_payload or {}).get("gift_image_url") or (nft_payload or {}).get("image_url") or "")
                bet["event_payload_raw"] = str((nft_payload or {}).get("event_payload_raw") or "")
            target[user_id] = bet

            state = self.get_state(user_id)
            balances = get_user_balances(user_id)
            return {
                "ok": True,
                "queued_for_next_round": queued_for_next_round,
                "state": state,
                "balance_stars": balances["stars"],
                "balance_ton": balances["ton"],
            }, 200

    def _run_auto_cashout_locked(self, current_multiplier):
        if not self._round or self._round["status"] != "flying":
            return
        for bet in list(self._round["bets"].values()):
            if bet["status"] != "active":
                continue
            prefs = self._user_prefs_locked(bet["user_id"])
            if not prefs.get("auto_cashout_enabled"):
                continue
            threshold = max(1.0, float(prefs.get("auto_cashout_value") or 1.0))
            if current_multiplier >= threshold:
                self._cashout_bet_locked(bet["user_id"], force_multiplier=threshold, is_auto=True)

    def _run_bot_auto_cashout_locked(self, current_multiplier):
        if not self._round or self._round["status"] != "flying":
            return
        for bet in self._bot_bets.values():
            if bet.get("status") != "active":
                continue
            threshold = max(1.01, float(bet.get("auto_cashout_at") or 1.01))
            if current_multiplier < threshold:
                continue
            multiplier = _round_multiplier(threshold)
            bet["status"] = "cashed"
            bet["cashed_multiplier"] = multiplier
            bet["cashed_at_ms"] = _now_ms()
            if bet["currency"] == "stars":
                bet["payout_stars"] = max(0, int(round(int(bet["bet_stars"]) * multiplier)))
            else:
                bet["payout_ton"] = _round_ton(float(bet["bet_ton"]) * multiplier)
            bet["auto"] = True

    def _cashout_bet_locked(self, user_id, force_multiplier=None, is_auto=False):
        if not self._round or self._round["status"] != "flying":
            return None
        bet = self._round["bets"].get(int(user_id))
        if not bet or bet["status"] != "active":
            return None

        settings = _crash_settings()
        requested_multiplier = _round_multiplier(force_multiplier or self._current_multiplier_locked())
        multiplier, capped_payout_stars, capped_payout_ton, bankroll_cap_applied = self._cap_cashout_by_bankroll_locked(
            bet,
            requested_multiplier,
            settings,
        )
        bet["status"] = "cashed"
        bet["cashed_multiplier"] = multiplier
        bet["cashed_at_ms"] = _now_ms()
        if bet["currency"] == "stars":
            payout_stars = max(0, int(capped_payout_stars if capped_payout_stars is not None else round(int(bet["bet_stars"]) * multiplier)))
            bet["payout_stars"] = payout_stars
            if payout_stars > 0:
                round_id = int(self._round["round_id"] or 0)
                apply_atomic_balance_tx_ledger(
                    user_id,
                    balance_amount=payout_stars,
                    balance_currency="stars",
                    tx_type="crash_cashout",
                    tx_amount=payout_stars,
                    tx_status="done",
                    tx_meta=f"round_id={round_id};multiplier={multiplier};requested_multiplier={requested_multiplier};bet_stars={bet['bet_stars']};bankroll_cap_applied={1 if bankroll_cap_applied else 0}",
                    tx_currency="stars",
                    ledger_from_user_id=0,
                    ledger_to_user_id=user_id,
                    ledger_amount=payout_stars,
                    ledger_currency="stars",
                    ledger_entry_group="crash_cashout",
                    ledger_reference_type="crash_round",
                    ledger_reference_id=round_id,
                    ledger_meta=f"user_id={user_id};multiplier={multiplier};requested_multiplier={requested_multiplier};currency=stars;bankroll_cap_applied={1 if bankroll_cap_applied else 0}",
                )
            add_feed(user_id, multiplier, payout_stars)
        else:
            payout_ton = _round_ton(float(capped_payout_ton if capped_payout_ton is not None else float(bet["bet_ton"]) * multiplier))
            if bet["currency"] == "nft" and capped_payout_ton is None:
                payout_ton = _round_ton(max(0.0, float(bet["bet_ton"]) * max(0.0, multiplier - 1.0)))
            bet["payout_ton"] = payout_ton
            if bet["currency"] == "nft":
                round_id = int(self._round["round_id"] or 0)
                meta = f"round_id={round_id};multiplier={multiplier};requested_multiplier={requested_multiplier};bet_ton={bet['bet_ton']};currency={bet['currency']};gift_code={bet.get('gift_code','')};gift_name={bet.get('gift_name','')};bankroll_cap_applied={1 if bankroll_cap_applied else 0}"
                apply_atomic_balance_tx_ledger(
                    user_id,
                    balance_amount=payout_ton,
                    balance_currency="ton",
                    tx_type="crash_cashout",
                    tx_amount=payout_ton,
                    tx_status="done",
                    tx_meta=meta,
                    tx_currency="ton",
                    ledger_from_user_id=0,
                    ledger_to_user_id=user_id,
                    ledger_amount=payout_ton,
                    ledger_currency="ton",
                    ledger_entry_group="crash_cashout",
                    ledger_reference_type="crash_round",
                    ledger_reference_id=round_id,
                    ledger_meta=f"user_id={user_id};multiplier={multiplier};requested_multiplier={requested_multiplier};currency={bet['currency']};bankroll_cap_applied={1 if bankroll_cap_applied else 0}",
                    gift_code=str(bet.get("gift_code") or ""),
                    gift_name=str(bet.get("gift_name") or "NFT"),
                    gift_qty_delta=1,
                    gift_stars_value=int(bet.get("bet_stars") or 0),
                )
            elif payout_ton > 0:
                round_id = int(self._round["round_id"] or 0)
                meta = f"round_id={round_id};multiplier={multiplier};requested_multiplier={requested_multiplier};bet_ton={bet['bet_ton']};currency={bet['currency']};bankroll_cap_applied={1 if bankroll_cap_applied else 0}"
                apply_atomic_balance_tx_ledger(
                    user_id,
                    balance_amount=payout_ton,
                    balance_currency="ton",
                    tx_type="crash_cashout",
                    tx_amount=payout_ton,
                    tx_status="done",
                    tx_meta=meta,
                    tx_currency="ton",
                    ledger_from_user_id=0,
                    ledger_to_user_id=user_id,
                    ledger_amount=payout_ton,
                    ledger_currency="ton",
                    ledger_entry_group="crash_cashout",
                    ledger_reference_type="crash_round",
                    ledger_reference_id=round_id,
                    ledger_meta=f"user_id={user_id};multiplier={multiplier};requested_multiplier={requested_multiplier};currency={bet['currency']};bankroll_cap_applied={1 if bankroll_cap_applied else 0}",
                )
            else:
                tx_type = "crash_cashout"
                meta = f"round_id={self._round['round_id']};multiplier={multiplier};requested_multiplier={requested_multiplier};bet_ton={bet['bet_ton']};currency={bet['currency']};bankroll_cap_applied={1 if bankroll_cap_applied else 0}"
                apply_atomic_balance_tx_ledger(
                    user_id,
                    balance_amount=0,
                    balance_currency="ton",
                    tx_type=tx_type,
                    tx_amount=0,
                    tx_status="done",
                    tx_meta=meta,
                    tx_currency="ton",
                )
            if payout_ton > 0:
                add_feed(user_id, multiplier, _ton_to_stars(payout_ton))
        bet["auto"] = bool(is_auto)
        return bet

    def cashout(self, user_id, requested_multiplier=None):
        with self._lock:
            force_multiplier = None
            try:
                requested = float(requested_multiplier)
            except Exception:
                requested = 0.0
            if math.isfinite(requested) and requested >= 1.0:
                requested = _round_multiplier(requested)
                current = _round_multiplier(self._current_multiplier_locked())
                if requested <= current:
                    force_multiplier = requested
            bet = self._cashout_bet_locked(user_id, force_multiplier=force_multiplier)
            if not bet:
                return {"error": "cashout_unavailable", "message": "Cashout unavailable"}, 400
            balances = get_user_balances(user_id)
            return {
                "ok": True,
                "multiplier": float(bet["cashed_multiplier"] or 1.0),
                "payout_stars": int(bet["payout_stars"] or 0),
                "payout_ton": float(bet["payout_ton"] or 0.0),
                "state": self.get_state(user_id),
                "balance_stars": balances["stars"],
                "balance_ton": balances["ton"],
            }, 200

    def _finish_round_locked(self, crash_point):
        if not self._round:
            return
        round_data = self._round
        round_id = int(round_data["round_id"])
        total_bet_stars = 0
        total_bet_ton = 0.0
        total_payout_stars = 0
        total_payout_ton = 0.0
        has_bets = bool(round_data["bets"])

        for bet in list(round_data["bets"].values()):
            total_bet_stars += int(bet.get("bet_stars") or 0)
            total_bet_ton += float(bet.get("bet_ton") or 0.0)
            if bet["status"] in {"waiting", "active"}:
                bet["status"] = "crashed"
                if bet["currency"] in {"ton", "nft"} and float(bet.get("bet_ton") or 0.0) > 0:
                    award_referral_loss_ton(int(bet["user_id"]), float(bet["bet_ton"] or 0.0), source="crash", extra_meta=f"round_id={round_id};crash_point={crash_point}")
                if bet["currency"] == "nft":
                    create_store_listing(
                        gift_code=str(bet.get("gift_code") or ""),
                        gift_name=str(bet.get("gift_name") or "NFT"),
                        stars_value=int(bet.get("bet_stars") or 0),
                        ton_value=float(bet.get("bet_ton") or 0.0),
                        source_game="crash",
                        source_user_id=int(bet.get("user_id") or 0),
                        raw_payload=str(bet.get("event_payload_raw") or ""),
                        image_url=str(bet.get("gift_image_url") or ""),
                        source_ref=f"round_id={round_id}",
                        source_meta=f"crash_point={crash_point}",
                    )
            total_payout_stars += int(bet.get("payout_stars") or 0)
            total_payout_ton += float(bet.get("payout_ton") or 0.0)
            add_crash_round_event(
                bet["user_id"],
                round_id,
                bet["currency"],
                bet["bet_stars"],
                bet["bet_ton"],
                bet.get("payout_stars") or 0,
                bet.get("payout_ton") or 0.0,
                crash_point,
                "cashed" if bet["status"] == "cashed" else "crashed",
            )

        add_crash_round_summary(
            round_id,
            crash_point,
            created_at=int(round_data.get("created_at_ms", _now_ms()) / 1000),
            has_bets=has_bets,
            result="played" if has_bets else "empty",
            total_bet_stars=total_bet_stars,
            total_bet_ton=total_bet_ton,
            total_payout_stars=total_payout_stars,
            total_payout_ton=total_payout_ton,
        )
        for bet in self._bot_bets.values():
            if bet.get("status") in {"waiting", "active"}:
                bet["status"] = "crashed"
            elif bet.get("status") == "cashed" and bet["currency"] == "stars" and not bet.get("payout_stars"):
                bet["payout_stars"] = max(0, int(round(int(bet["bet_stars"]) * float(bet.get("cashed_multiplier") or 1.0))))
            elif bet.get("status") == "cashed" and bet["currency"] != "stars" and not bet.get("payout_ton"):
                bet["payout_ton"] = _round_ton(float(bet["bet_ton"]) * float(bet.get("cashed_multiplier") or 1.0))
        round_data["status"] = "crashed"
        round_data["crash_point"] = float(crash_point)
        round_data["cooldown_until_ms"] = _now_ms() + int(CRASH_ROUND_COOLDOWN_MS)
        self._last_crashed_round_id = round_id
        self._last_fair_round = {
            "round_id": round_id,
            "crash_point": float(crash_point),
            "crash_commit": str(round_data.get("crash_commit") or ""),
            "crash_seed": str(round_data.get("crash_seed") or ""),
        }
        self._history_cache_loaded_at = 0
        self._bankroll_cache_loaded_at = 0

    def _player_rows_locked(self, viewer_user_id):
        players = []
        current_bets = {}
        if self._round:
            current_bets.update(self._round["bets"])
        current_bets.update(self._queued_bets)
        profiles = get_public_user_profiles(current_bets.keys())
        current_multiplier = self._current_multiplier_locked()
        for uid, bet in current_bets.items():
            profile = profiles.get(int(uid)) or {}
            currency = bet["currency"]
            if currency == "stars":
                amount = int(bet["bet_stars"] or 0)
                payout_value = int(bet.get("payout_stars") or 0)
            else:
                amount = float(bet["bet_ton"] or 0.0)
                payout_value = float(bet.get("payout_ton") or 0.0)
            players.append({
                "user_id": int(uid),
                "name": "Вы" if int(viewer_user_id or 0) == int(uid) else str(profile.get("label") or f"Игрок {uid}"),
                "display_name": str(profile.get("label") or f"Игрок {uid}"),
                "photo_url": str(profile.get("photo_url") or ""),
                "status": str(bet.get("status") or "waiting"),
                "currency": currency,
                "amount": amount,
                "sort_amount": float(bet.get("bet_ton") or 0.0) if currency != "stars" else int(bet.get("bet_stars") or 0),
                "entry_multiplier": float(bet.get("entry_multiplier") or 1.0),
                "payout_multiplier": float(bet.get("cashed_multiplier") or 0.0),
                "cashed_at_ms": int(bet.get("cashed_at_ms") or 0),
                "payout_value": payout_value,
                "live_multiplier": float(current_multiplier if bet.get("status") == "active" else (bet.get("cashed_multiplier") or 1.0)),
                "is_me": int(viewer_user_id or 0) == int(uid),
                "gift_code": bet.get("gift_code", ""),
                "gift_name": bet.get("gift_name", ""),
            })
        for uid, bet in self._bot_bets.items():
            currency = bet["currency"]
            if currency == "stars":
                amount = int(bet["bet_stars"] or 0)
                payout_value = int(bet.get("payout_stars") or 0)
            else:
                amount = float(bet["bet_ton"] or 0.0)
                payout_value = float(bet.get("payout_ton") or 0.0)
            players.append({
                "user_id": int(uid),
                "name": str(bet.get("name") or "Bot"),
                "display_name": str(bet.get("display_name") or bet.get("name") or "Bot"),
                "photo_url": "",
                "status": str(bet.get("status") or "waiting"),
                "currency": currency,
                "amount": amount,
                "sort_amount": float(bet.get("bet_ton") or 0.0) if currency != "stars" else int(bet.get("bet_stars") or 0),
                "entry_multiplier": float(bet.get("entry_multiplier") or 1.0),
                "payout_multiplier": float(bet.get("cashed_multiplier") or 0.0),
                "cashed_at_ms": int(bet.get("cashed_at_ms") or 0),
                "payout_value": payout_value,
                "live_multiplier": float(current_multiplier if bet.get("status") == "active" else (bet.get("cashed_multiplier") or 1.0)),
                "is_me": False,
                "gift_code": "",
                "gift_name": "",
                "kind": "bot",
                "avatar": str(bet.get("avatar") or "✈️"),
            })
        return players

    def get_state(self, user_id):
        with self._lock:
            self._ensure_waiting_round_locked()
            settings = _crash_settings()
            uid = int(user_id or 0)
            balances = get_user_balances(uid) if uid else {"stars": 0, "ton": 0.0}
            prefs = self._user_prefs_locked(uid) if uid else {"auto_cashout_value": 1.0, "auto_cashout_enabled": False}
            round_data = self._round or {}
            my_bet = self._find_user_bet_locked(uid) if uid else None
            history_limit = max(1, int(settings["history_limit"] or CRASH_HISTORY_LIMIT))
            history = self._recent_history_locked(history_limit, settings)
            bankroll = self._bankroll_locked(settings)
            current_multiplier_raw = float(self._current_multiplier_locked())
            current_multiplier = _round_multiplier(current_multiplier_raw)
            round_status = str(round_data.get("status") or "waiting")
            # Do not reveal target crash point before the round is finished.
            visible_crash_point = float(round_data.get("crash_point") or 1.0) if round_status == "crashed" else 0.0
            crash_commit = str(round_data.get("crash_commit") or "")
            crash_reveal = None
            fair_round_id = 0
            fair_crash_point = 0.0
            fair_commit = ""
            fair_reveal = None
            if round_status == "crashed":
                reveal_seed = str(round_data.get("crash_seed") or "")
                reveal_payload = _crash_commit_payload(round_data.get("round_id") or 0, round_data.get("crash_point") or 1.0, reveal_seed)
                crash_reveal = {
                    "algorithm": "sha256(round_id:crash_point_2dp:server_seed_hex)",
                    "server_seed": reveal_seed,
                    "payload": reveal_payload,
                    "hash": _crash_commit_hash(round_data.get("round_id") or 0, round_data.get("crash_point") or 1.0, reveal_seed),
                }
                fair_round_id = int(round_data.get("round_id") or 0)
                fair_crash_point = float(round_data.get("crash_point") or 0.0)
                fair_commit = str(round_data.get("crash_commit") or "")
                fair_reveal = crash_reveal
            elif int((self._last_fair_round or {}).get("round_id") or 0) > 0:
                last_round_id = int((self._last_fair_round or {}).get("round_id") or 0)
                last_crash_point = float((self._last_fair_round or {}).get("crash_point") or 0.0)
                last_commit = str((self._last_fair_round or {}).get("crash_commit") or "")
                last_seed = str((self._last_fair_round or {}).get("crash_seed") or "")
                if last_round_id > 0 and last_seed and last_commit and last_crash_point > 0:
                    fair_payload = _crash_commit_payload(last_round_id, last_crash_point, last_seed)
                    fair_round_id = last_round_id
                    fair_crash_point = float(last_crash_point)
                    fair_commit = last_commit
                    fair_reveal = {
                        "algorithm": "sha256(round_id:crash_point_2dp:server_seed_hex)",
                        "server_seed": last_seed,
                        "payload": fair_payload,
                        "hash": _crash_commit_hash(last_round_id, last_crash_point, last_seed),
                    }
            return {
                "ok": True,
                "enabled": bool(settings["enabled"]),
                "server_time_ms": _now_ms(),
                "status": round_status,
                "round_id": int(round_data.get("round_id") or 1),
                "active_round_id": int(round_data.get("round_id") or self._last_crashed_round_id or 1),
                "waiting_until_ms": int(round_data.get("waiting_until_ms") or 0),
                "round_started_ms": int(round_data.get("round_started_ms") or 0),
                "crash_point": visible_crash_point,
                "crash_commit": crash_commit,
                "crash_reveal": crash_reveal,
                "fair_round_id": fair_round_id,
                "fair_crash_point": fair_crash_point,
                "fair_commit": fair_commit,
                "fair_reveal": fair_reveal,
                "current_multiplier": float(current_multiplier),
                "current_multiplier_raw": float(current_multiplier_raw),
                "growth_rate": float(_current_growth_rate()),
                "history": history,
                "players": self._player_rows_locked(uid),
                "my_bet": dict(my_bet) if my_bet else None,
                "prefs": prefs,
                "ui_config": {
                    "history_page_limit": int(CRASH_UI_HISTORY_PAGE_LIMIT),
                    "live_players_sync_ms": int(CRASH_UI_LIVE_PLAYERS_SYNC_MS),
                    "takeoff_ms": int(CRASH_UI_TAKEOFF_MS),
                    "crash_fx_ms": int(CRASH_UI_CRASH_FX_MS),
                    "cashout_marker_hold_ms": int(CRASH_UI_CASHOUT_MARKER_HOLD_MS),
                    "smoke_delay_early_ms": int(CRASH_UI_SMOKE_DELAY_EARLY_MS),
                    "smoke_delay_late_ms": int(CRASH_UI_SMOKE_DELAY_LATE_MS),
                    "smoke_lifetime_ms": int(CRASH_UI_SMOKE_LIFETIME_MS),
                    "smoke_max_puffs": int(CRASH_UI_SMOKE_MAX_PUFFS),
                    "hidden_render_delay_ms": int(CRASH_UI_HIDDEN_RENDER_DELAY_MS),
                    "poll_waiting_ms": int(CRASH_POLL_WAITING_MS),
                    "poll_flying_idle_ms": int(CRASH_POLL_FLYING_IDLE_MS),
                    "poll_flying_active_ms": int(CRASH_POLL_FLYING_ACTIVE_MS),
                    "poll_crashed_ms": int(CRASH_POLL_CRASHED_MS),
                },
                "limits": {
                    "min_stars": int(settings["min_stars"]),
                    "max_stars": int(settings["max_stars"]),
                    "min_ton": float(settings["min_ton"]),
                    "max_ton": float(settings["max_ton"]),
                },
                "bankroll": {
                    "stars": int(bankroll["stars"]),
                    "ton": float(bankroll["ton"]),
                },
                "balance_stars": int(balances["stars"]),
                "balance_ton": float(balances["ton"]),
                "stars_per_ton": float(get_stars_per_ton() or 0),
            }


crash_engine = CrashEngine()
