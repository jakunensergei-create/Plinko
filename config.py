import os
import logging
import time
from pathlib import Path
from urllib.parse import quote
import requests
from dotenv import load_dotenv

load_dotenv(override=True)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _get_env(name: str, default=None):
    value = os.getenv(name, default)
    if isinstance(value, str):
        value = value.strip()
    return value


def _get_bool(name: str, default: str = "0") -> bool:
    value = str(_get_env(name, default)).strip().lower()
    return value in {"1", "true", "yes", "on"}


def _get_float(name: str, default: str) -> float:
    try:
        return float(_get_env(name, default))
    except Exception:
        return float(default)


def _get_int(name: str, default: str) -> int:
    try:
        return int(float(_get_env(name, default)))
    except Exception:
        return int(float(default))


def _get_list(name: str, default: str) -> tuple[str, ...]:
    raw = str(_get_env(name, default) or "")
    parts = [part.strip() for part in raw.split("|")]
    values = tuple(part for part in parts if part)
    return values or tuple(part for part in str(default or "").split("|") if part)


def _normalize_percent(value) -> float:
    try:
        value = float(value)
    except Exception:
        return 0.05

    if value < 0:
        return 0.0

#
    if value > 1:
        value = value / 100.0

    return float(value)


def _normalize_ratio(value, default: float = 0.7) -> float:
    try:
        value = float(value)
    except Exception:
        return float(default)

    if value < 0:
        return 0.0

#
    if value > 1:
        value = value / 100.0

    return float(value)


def _normalize_multiplier(value, default: float = 1.0) -> float:
    try:
        value = float(value)
    except Exception:
        return float(default)

    if value < 0:
        return 0.0

#
    # 0.75 / 1.15  -> как множитель
#
    if value >= 10:
        value = value / 100.0

    return float(value)


def _normalize_markup_multiplier(multiplier_value, percent_value=None, default: float = 1.0) -> float:
    percent_raw = str(percent_value or "").strip()
    if percent_raw:
        try:
            percent = float(percent_raw.replace(",", "."))
            return max(0.0, float(1.0 + (percent / 100.0)))
        except Exception:
            pass
    return _normalize_multiplier(multiplier_value, default)


def _format_ton_amount(value) -> str:
    text = f"{float(value or 0.0):.6f}".rstrip("0").rstrip(".")
    return text or "0"


BASE_DIR = Path(__file__).resolve().parent
STATIC_CONFIG_DIR = BASE_DIR / "static" / "config"
STATIC_CONFIG_DIR.mkdir(parents=True, exist_ok=True)

DATABASE_URL = str(_get_env("DATABASE_URL", "") or "").strip()
DATABASE_ENGINE = str(_get_env("DATABASE_ENGINE", "") or "").strip().lower()
if not DATABASE_ENGINE:
    if DATABASE_URL.startswith(("postgres://", "postgresql://")):
        DATABASE_ENGINE = "postgresql"
    else:
        DATABASE_ENGINE = "sqlite"

_sqlite_db_path_raw = str(_get_env("SQLITE_DB_PATH", "database.db") or "database.db").strip()
SQLITE_DB_PATH = str((Path(_sqlite_db_path_raw) if os.path.isabs(_sqlite_db_path_raw) else (BASE_DIR / _sqlite_db_path_raw)).resolve())
SQLITE_TIMEOUT_SECONDS = max(1.0, _get_float("SQLITE_TIMEOUT_SECONDS", "60"))
SQLITE_BUSY_TIMEOUT_MS = max(1000, _get_int("SQLITE_BUSY_TIMEOUT_MS", "120000"))

API_TOKEN = _get_env("API_TOKEN")
TON_API_KEY = _get_env("TON_API_KEY")
TON_WALLET = _get_env("TON_WALLET", "")
TONCENTER_API_BASE = _get_env("TONCENTER_API_BASE", "https://toncenter.com/api/v3").strip().rstrip("/")
TONCENTER_API_KEY = _get_env("TONCENTER_API_KEY", "").strip()
ANOTHER_API_KEY = _get_env("ANOTHER_API_KEY", "")
TON_WEBHOOK_SECRET = _get_env("TON_WEBHOOK_SECRET", "")

WEBAPP_URL = _get_env("WEBAPP_URL", "https://yakludka.ru").rstrip("/")
WEBHOOK_URL = _get_env("WEBHOOK_URL", f"{WEBAPP_URL}/ton/webhook").strip()
TELEGRAM_BOT_USERNAME = str(_get_env("TELEGRAM_BOT_USERNAME", _get_env("BOT_USERNAME", "")) or "").strip().lstrip("@")
TELEGRAM_MINI_APP_MODE = str(_get_env("TELEGRAM_MINI_APP_MODE", "fullscreen") or "").strip().lower()
_RESOLVED_TELEGRAM_BOT_USERNAME = TELEGRAM_BOT_USERNAME
_TELEGRAM_BOT_USERNAME_LOOKUP_FAILED = False

ADMIN_ID = str(_get_env("ADMIN_ID", "")).strip()
ADMIN_PANEL_PASSWORD = _get_env("ADMIN_PANEL_PASSWORD", "")
FLASK_SECRET_KEY = _get_env("FLASK_SECRET_KEY", "")

RTP = _get_float("RTP", "0.98")

#
MIN_BET_STARS = int(_get_env("MIN_BET_STARS", "10"))
MIN_BET_TON = _get_float("MIN_BET_TON", "0.2")

MAX_BET = int(_get_env("MAX_BET", "5000"))

# Вывод
MIN_WITHDRAW_STARS = int(_get_env("MIN_WITHDRAW_STARS", "100"))
MAX_WITHDRAW_STARS = int(_get_env("MAX_WITHDRAW_STARS", "5000"))
MIN_WITHDRAW_TON = _get_float("MIN_WITHDRAW_TON", "0.01")
MAX_WITHDRAW_TON = _get_float("MAX_WITHDRAW_TON", "100")
WITHDRAW_TON_HINT_RU = _get_env(
    "WITHDRAW_TON_HINT_RU",
    "Минимальная сумма вывода в TON. По умолчанию 0.01 TON, максимум 100 TON. Все значения можно менять в файле .env.",
)
WITHDRAW_FEE_PERCENT = _normalize_percent(_get_env("WITHDRAW_FEE_PERCENT", "0.05"))
WITHDRAW_MAX_PAYOUT_TO_DEPOSIT_MULTIPLIER = _get_float("WITHDRAW_MAX_PAYOUT_TO_DEPOSIT_MULTIPLIER", "3.0")
AUTO_WITHDRAW_ENABLED = _get_bool("AUTO_WITHDRAW_ENABLED", "0")
AUTO_WITHDRAW_MIN_TON = _get_float("AUTO_WITHDRAW_MIN_TON", "0.2")
AUTO_WITHDRAW_MAX_TON = _get_float("AUTO_WITHDRAW_MAX_TON", "3")
AUTO_WITHDRAW_USER_DAILY_LIMIT_TON = _get_float("AUTO_WITHDRAW_USER_DAILY_LIMIT_TON", "3")
AUTO_WITHDRAW_MAX_PAYOUT_TO_DEPOSIT_MULTIPLIER = _get_float("AUTO_WITHDRAW_MAX_PAYOUT_TO_DEPOSIT_MULTIPLIER", "2.0")
AUTO_WITHDRAW_REQUIRE_BOUND_WALLET = _get_bool("AUTO_WITHDRAW_REQUIRE_BOUND_WALLET", "1")
AUTO_WITHDRAW_FALLBACK_TO_MANUAL = _get_bool("AUTO_WITHDRAW_FALLBACK_TO_MANUAL", "1")
AUTO_WITHDRAW_DISABLE_FOR_RISK_USERS = _get_bool("AUTO_WITHDRAW_DISABLE_FOR_RISK_USERS", "1")
AUTO_WITHDRAW_CONFIRM_TIMEOUT_SECONDS = int(_get_env("AUTO_WITHDRAW_CONFIRM_TIMEOUT_SECONDS", "25"))
AUTO_WITHDRAW_POLL_INTERVAL_SECONDS = _get_float("AUTO_WITHDRAW_POLL_INTERVAL_SECONDS", "1.5")
TON_PAYOUT_WALLET = _get_env("TON_PAYOUT_WALLET", TON_WALLET).strip()
TON_PAYOUT_MNEMONIC = _get_env("TON_PAYOUT_MNEMONIC", "").strip()

# TON депозит
MIN_TON_DEPOSIT = _get_float("MIN_TON_DEPOSIT", "0.5")
MIN_TON_DEPOSIT_FOR_WITHDRAW = _get_float("MIN_TON_DEPOSIT_FOR_WITHDRAW", "0.5")
MIN_STARS_DEPOSIT_FOR_WITHDRAW = _get_int("MIN_STARS_DEPOSIT_FOR_WITHDRAW", "50")
TON_INVOICE_LIFETIME = int(_get_env("TON_INVOICE_LIFETIME", "1000"))

#
FALLBACK_STARS_PER_TON = _get_float("FALLBACK_STARS_PER_TON", "88")
TON_RATE_MULTIPLIER = _get_float("TON_RATE_MULTIPLIER", "70")
TON_RATE_CACHE_TTL_SECONDS = int(_get_env("TON_RATE_CACHE_TTL_SECONDS", "600"))

REFERRAL_LOSS_PERCENT = _normalize_percent(_get_env("REFERRAL_LOSS_PERCENT", "0.10"))
REFERRAL_PROGRAM_TITLE_RU = _get_env("REFERRAL_PROGRAM_TITLE_RU", "Реферальная программа")
REFERRAL_PROGRAM_HINT_RU = _get_env("REFERRAL_PROGRAM_HINT_RU", "Приглашай друзей по своей ссылке и получай процент с их чистого проигрыша в TON. Награда сразу приходит на игровой баланс.")
REFERRAL_PROGRAM_REWARD_LABEL_RU = _get_env("REFERRAL_PROGRAM_REWARD_LABEL_RU", "10% с проигрыша друзей")
REFERRAL_PROGRAM_LINK_LABEL_RU = _get_env("REFERRAL_PROGRAM_LINK_LABEL_RU", "Твоя реферальная ссылка")
REFERRAL_ACTIVE_REWARD_STEP = max(0, _get_int("REFERRAL_ACTIVE_REWARD_STEP", "3"))
REFERRAL_ACTIVE_REWARD_TON = max(0.0, _get_float("REFERRAL_ACTIVE_REWARD_TON", "0.1"))
REFERRAL_PROGRAM_HINT_RU = _get_env("REFERRAL_PROGRAM_HINT_RU", "Приглашай друзей по своей ссылке и получай процент с их чистого проигрыша в TON. Награда сразу приходит на игровой баланс.")
REFERRAL_PROGRAM_REWARD_LABEL_RU = _get_env(
    "REFERRAL_PROGRAM_REWARD_LABEL_RU",
    f"+{_format_ton_amount(REFERRAL_ACTIVE_REWARD_TON)} TON за каждые {REFERRAL_ACTIVE_REWARD_STEP} активных",
)
REFERRAL_PROGRAM_HINT_RU = _get_env("REFERRAL_PROGRAM_HINT_ACTIVE_RU", REFERRAL_PROGRAM_HINT_RU)
REFERRAL_PROGRAM_REWARD_LABEL_RU = _get_env("REFERRAL_PROGRAM_REWARD_BADGE_RU", REFERRAL_PROGRAM_REWARD_LABEL_RU)
REFERRAL_ACTIVE_BONUS_TITLE_RU = _get_env("REFERRAL_ACTIVE_BONUS_TITLE_RU", "Дополнительные призы")
REFERRAL_ACTIVE_BONUS_HINT_RU = _get_env(
    "REFERRAL_ACTIVE_BONUS_HINT_RU",
    "Минимальная сумма вывода в TON. По умолчанию 0.01 TON, максимум 100 TON. Все значения можно менять в файле .env.",
)
REFERRAL_ACTIVE_COUNT_LABEL_RU = _get_env("REFERRAL_ACTIVE_COUNT_LABEL_RU", "Всего активных приглашено")
REFERRAL_ACTIVE_EARNINGS_LABEL_RU = _get_env("REFERRAL_ACTIVE_EARNINGS_LABEL_RU", "Заработано")
REFERRAL_ACTIVE_PROGRESS_LABEL_RU = _get_env("REFERRAL_ACTIVE_PROGRESS_LABEL_RU", "До следующего бонуса")
REFERRAL_ACTIVE_CLAIMED_LABEL_RU = _get_env("REFERRAL_ACTIVE_CLAIMED_LABEL_RU", "Получено бонусов")
PLAY_COOLDOWN_SECONDS = _get_float("PLAY_COOLDOWN_SECONDS", "1")
INVOICE_COOLDOWN_SECONDS = int(_get_env("INVOICE_COOLDOWN_SECONDS", "20"))
WITHDRAW_COOLDOWN_SECONDS = int(_get_env("WITHDRAW_COOLDOWN_SECONDS", "30"))
MAX_WITHDRAW_REQUESTS_PER_DAY = max(0, _get_int("MAX_WITHDRAW_REQUESTS_PER_DAY", "0"))
WITHDRAW_MIN_DEPOSIT_AGE_MINUTES = max(0, _get_int("WITHDRAW_MIN_DEPOSIT_AGE_MINUTES", "30"))
WITHDRAW_DAILY_LIMIT_TON = max(0.0, _get_float("WITHDRAW_DAILY_LIMIT_TON", "0"))
BIND_TON_WALLET_PER_HOUR_LIMIT = max(0, _get_int("BIND_TON_WALLET_PER_HOUR_LIMIT", "2"))
UNBIND_TON_WALLET_PER_HOUR_LIMIT = max(0, _get_int("UNBIND_TON_WALLET_PER_HOUR_LIMIT", "2"))
DEPOSIT_ATTEMPTS_PER_HOUR_LIMIT = max(1, _get_int("DEPOSIT_ATTEMPTS_PER_HOUR_LIMIT", "8"))
DEPOSIT_PAID_PER_DAY_LIMIT = max(1, _get_int("DEPOSIT_PAID_PER_DAY_LIMIT", "10"))
DEPOSIT_FP_PAID_PER_DAY_LIMIT = max(1, _get_int("DEPOSIT_FP_PAID_PER_DAY_LIMIT", "12"))
DEPOSIT_ABUSE_SCORE_LIMIT = max(1, _get_int("DEPOSIT_ABUSE_SCORE_LIMIT", "40"))
DEPOSIT_ABUSE_SCORE_WINDOW_SECONDS = max(300, _get_int("DEPOSIT_ABUSE_SCORE_WINDOW_SECONDS", "86400"))
ABUSE_EVENT_DEDUP_SECONDS = max(60, _get_int("ABUSE_EVENT_DEDUP_SECONDS", "3600"))

SITE_NAME = _get_env("SITE_NAME", "Plinko V3")
SITE_ICON_URL = _get_env("SITE_ICON_URL", f"{WEBAPP_URL}/static/icon.png")

GIFT_BANK_USERNAME = _get_env("GIFT_BANK_USERNAME", "@bankludki")

# Auto gift inventory via MTProto / userbot
TG_API_ID = int(_get_env("TG_API_ID", "0") or 0)
TG_API_HASH = _get_env("TG_API_HASH", "")
TG_PHONE = _get_env("TG_PHONE", "")
TG_SESSION_NAME = _get_env("TG_SESSION_NAME", "bankludki_session")
AUTO_GIFT_SYNC_ENABLED = _get_bool("AUTO_GIFT_SYNC_ENABLED", "0")
TELEGRAM_PROXY = _get_env("TELEGRAM_PROXY", "")
TG_MTProto_PROXY = _get_env("TG_MTProto_PROXY", "")
FRAGMENT_PRICE_TTL_SECONDS = int(_get_env("FRAGMENT_PRICE_TTL_SECONDS", "1800"))
FRAGMENT_PRICE_TIMEOUT_SECONDS = _get_float("FRAGMENT_PRICE_TIMEOUT_SECONDS", "12")
NFT_MARKET_PRICE_TTL_SECONDS = int(_get_env("NFT_MARKET_PRICE_TTL_SECONDS", "45"))
NFT_MARKET_METADATA_TTL_SECONDS = int(_get_env("NFT_MARKET_METADATA_TTL_SECONDS", "43200"))
NFT_MARKET_TIMEOUT_SECONDS = _get_float("NFT_MARKET_TIMEOUT_SECONDS", "8")
NFT_MARKET_GETGEMS_ENABLED = _get_bool("NFT_MARKET_GETGEMS_ENABLED", "1")
NFT_MARKET_FRAGMENT_FALLBACK_ENABLED = _get_bool("NFT_MARKET_FRAGMENT_FALLBACK_ENABLED", "1")
AUTO_GIFT_DEBUG = _get_bool("AUTO_GIFT_DEBUG", "1")
GIFT_WITHDRAW_FEE_STARS = int(_get_env("GIFT_WITHDRAW_FEE_STARS", "25"))
GIFT_INVENTORY_EXACT_PRICE_ENABLED = _get_bool("GIFT_INVENTORY_EXACT_PRICE_ENABLED", "1")
GIFT_INVENTORY_PRICE_MULTIPLIER = _normalize_multiplier(_get_env("GIFT_INVENTORY_PRICE_MULTIPLIER", "0.90"), 0.90)
GIFT_WITHDRAW_CHAT_ENABLED = _get_bool("GIFT_WITHDRAW_CHAT_ENABLED", "1")
GIFT_WITHDRAW_CHAT_USERNAME = _get_env("GIFT_WITHDRAW_CHAT_USERNAME", "@bankludki")
GIFT_WITHDRAW_CHAT_URL = _get_env("GIFT_WITHDRAW_CHAT_URL", "https://t.me/bankludki")
GIFT_WITHDRAW_CHAT_LABEL = _get_env("GIFT_WITHDRAW_CHAT_LABEL", "Написать @bankludki")

STAKING_ENABLED = _get_bool("STAKING_ENABLED", "1")
STAKING_APR_PERCENT = _get_float("STAKING_APR_PERCENT", "100")
STAKING_CLAIM_COOLDOWN_SECONDS = _get_int("STAKING_CLAIM_COOLDOWN_SECONDS", "86400")
STAKING_BASE_LIMIT_TON = _get_float("STAKING_BASE_LIMIT_TON", "100")
STAKING_LIMIT_STEP_GAMES = _get_int("STAKING_LIMIT_STEP_GAMES", "3")
STAKING_LIMIT_STEP_TON = _get_float("STAKING_LIMIT_STEP_TON", "10")
STAKING_TOP_LIMIT = _get_int("STAKING_TOP_LIMIT", "50")
STAKING_PVP_FEE_BANK_ENABLED = _get_bool("STAKING_PVP_FEE_BANK_ENABLED", "1")
STAKING_TITLE_RU = _get_env("STAKING_TITLE_RU", "Стейкинг")
STAKING_SUBTITLE_RU = _get_env("STAKING_SUBTITLE_RU", "Заморозь баланс и получай в награду TON каждые 24 часа.")
STAKING_UI_SUBTITLE_RU = "\u0414\u0435\u0440\u0436\u0438\u0442\u0435 \u043f\u043e\u0434\u0430\u0440\u043a\u0438 \u0432 \u0438\u043d\u0432\u0435\u043d\u0442\u0430\u0440\u0435 \u0438 \u043f\u043e\u043b\u0443\u0447\u0430\u0439\u0442\u0435 TON \u043f\u043e APR \u043e\u0442 \u0441\u0432\u043e\u0435\u0433\u043e \u0441\u0442\u0435\u0439\u043a\u0430."

MANUAL_WITHDRAW_ENABLED = _get_bool("MANUAL_WITHDRAW_ENABLED", "1")
MANUAL_WITHDRAW_NOTE_REQUIRED = _get_bool("MANUAL_WITHDRAW_NOTE_REQUIRED", "1")

# NFT store
NFT_STORE_ENABLED = _get_bool("NFT_STORE_ENABLED", "1")
NFT_STORE_AUTO_LIST_ON_LOSS = _get_bool("NFT_STORE_AUTO_LIST_ON_LOSS", "1")
NFT_STORE_ALLOW_STARS = _get_bool("NFT_STORE_ALLOW_STARS", "1")
NFT_STORE_PRICE_MULTIPLIER = _normalize_markup_multiplier(
    _get_env("NFT_STORE_PRICE_MULTIPLIER", "1.00"),
    _get_env("NFT_STORE_MARKUP_PERCENT", ""),
    1.00,
)
NFT_STORE_MIN_PRICE_TON = _get_float("NFT_STORE_MIN_PRICE_TON", "0.05")
NFT_STORE_MAX_ITEMS = int(_get_env("NFT_STORE_MAX_ITEMS", "50"))
NFT_STORE_TITLE_RU = _get_env("NFT_STORE_TITLE_RU", "Магазин NFT")
NFT_STORE_SUBTITLE_RU = _get_env(
    "NFT_STORE_SUBTITLE_RU",
    "Здесь появляются NFT, которые игроки проиграли в играх.",
)


PLINKO_ENABLED = _get_bool("PLINKO_ENABLED", "1")
PLINKO_RTP = _get_float("PLINKO_RTP", str(RTP))
PLINKO_MIN_BET_STARS = int(_get_env("PLINKO_MIN_BET_STARS", str(MIN_BET_STARS)))
PLINKO_MAX_BET_STARS = int(_get_env("PLINKO_MAX_BET_STARS", str(MAX_BET)))
PLINKO_MIN_BET_TON = _get_float("PLINKO_MIN_BET_TON", str(MIN_BET_TON))
PLINKO_MAX_BET_TON = _get_float("PLINKO_MAX_BET_TON", str(MAX_BET))
PLINKO_HINT_STARS_RU = _get_env("PLINKO_HINT_STARS_RU", "Ставка Stars")
PLINKO_HINT_TON_RU = _get_env("PLINKO_HINT_TON_RU", "Ставка TON")
PLINKO_HINT_NFT_RU = _get_env("PLINKO_HINT_NFT_RU", "Ставка NFT")
PLINKO_NFT_PICKER_TITLE_RU = _get_env("PLINKO_NFT_PICKER_TITLE_RU", "Выбор NFT")
PLINKO_NFT_PICKER_SUBTITLE_RU = _get_env("PLINKO_NFT_PICKER_SUBTITLE_RU", "Выберите подарок из инвентаря")
PLINKO_MAX_NFT_TON = _get_float("PLINKO_MAX_NFT_TON", "10")
PLINKO_NFT_TOO_EXPENSIVE_MESSAGE_RU = _get_env("PLINKO_NFT_TOO_EXPENSIVE_MESSAGE_RU", "Выберите NFT дешевле 10 TON")

LUCKY_ENABLED = _get_bool("LUCKY_ENABLED", "1")
LUCKY_RTP = _get_float("LUCKY_RTP", "95")
LUCKY_WIN_FEE_PERCENT = _normalize_percent(_get_env("LUCKY_WIN_FEE_PERCENT", "0.00"))
LUCKY_MIN_BET_STARS = int(_get_env("LUCKY_MIN_BET_STARS", "50"))
LUCKY_MAX_BET_STARS = int(_get_env("LUCKY_MAX_BET_STARS", str(MAX_BET)))
LUCKY_MIN_BET_TON = _get_float("LUCKY_MIN_BET_TON", "1")
LUCKY_MAX_BET_TON = _get_float("LUCKY_MAX_BET_TON", "10")
LUCKY_BLUE_WEIGHT = _get_float("LUCKY_BLUE_WEIGHT", "49")
LUCKY_ORANGE_WEIGHT = _get_float("LUCKY_ORANGE_WEIGHT", "49")
LUCKY_RED_WEIGHT = _get_float("LUCKY_RED_WEIGHT", "2")
LUCKY_MAX_NFT_TON = _get_float("LUCKY_MAX_NFT_TON", "10")
LUCKY_NFT_TOO_EXPENSIVE_MESSAGE_RU = _get_env("LUCKY_NFT_TOO_EXPENSIVE_MESSAGE_RU", "Выберите NFT дешевле 10 TON")

# Mines
MINES_ENABLED = _get_bool("MINES_ENABLED", "1")
MINES_RTP = _get_float("MINES_RTP", str(RTP))
MINES_MIN_BET_STARS = int(_get_env("MINES_MIN_BET_STARS", str(MIN_BET_STARS)))
MINES_MAX_BET_STARS = int(_get_env("MINES_MAX_BET_STARS", str(MAX_BET)))
MINES_MIN_BET_TON = _get_float("MINES_MIN_BET_TON", str(MIN_BET_TON))
MINES_MAX_BET_TON = _get_float("MINES_MAX_BET_TON", "10")
MINES_MIN_BOMBS = int(_get_env("MINES_MIN_BOMBS", "1"))
MINES_MAX_BOMBS = int(_get_env("MINES_MAX_BOMBS", "24"))
MINES_BOARD_SIZE = int(_get_env("MINES_BOARD_SIZE", "25"))
MINES_HINT_STARS_RU = _get_env("MINES_HINT_STARS_RU", "Ставка Stars")
MINES_HINT_TON_RU = _get_env("MINES_HINT_TON_RU", "Ставка TON")
MINES_HINT_NFT_RU = _get_env("MINES_HINT_NFT_RU", "Ставка NFT")
MINES_NFT_PICKER_TITLE_RU = _get_env("MINES_NFT_PICKER_TITLE_RU", "Выбор NFT для Мин")
MINES_NFT_PICKER_SUBTITLE_RU = _get_env("MINES_NFT_PICKER_SUBTITLE_RU", "NFT вернётся в инвентарь при успешном cashout")

# PvP wheel
PVP_ENABLED = _get_bool("PVP_ENABLED", "1")
PVP_RTP = _get_float("PVP_RTP", "95")
PVP_FEE_PERCENT = _normalize_percent(_get_env("PVP_FEE_PERCENT", "0.05"))
PVP_ROUND_DURATION_SECONDS = int(_get_env("PVP_ROUND_DURATION_SECONDS", "25"))
PVP_MIN_PLAYERS = int(_get_env("PVP_MIN_PLAYERS", "2"))
PVP_MIN_BET_STARS = int(_get_env("PVP_MIN_BET_STARS", "10"))
PVP_MAX_BET_STARS = int(_get_env("PVP_MAX_BET_STARS", str(MAX_BET)))
PVP_MIN_BET_TON = _get_float("PVP_MIN_BET_TON", "0.2")
PVP_MAX_BET_TON = _get_float("PVP_MAX_BET_TON", "10")
PVP_MIN_BET_NFT_STARS = int(_get_env("PVP_MIN_BET_NFT_STARS", "1"))
PVP_MAX_BET_NFT_STARS = int(_get_env("PVP_MAX_BET_NFT_STARS", str(MAX_BET)))
PVP_CHAT_ENABLED = _get_bool("PVP_CHAT_ENABLED", "1")
PVP_CHAT_URL = _get_env("PVP_CHAT_URL", "https://t.me/Nftyakush")
PVP_CHAT_LABEL = _get_env("PVP_CHAT_LABEL", "PvP Chat")
PVP_ROUTE_STATE_LIMIT = _get_int("PVP_ROUTE_STATE_LIMIT", "4")
PVP_ROUTE_STATE_WINDOW_SECONDS = _get_float("PVP_ROUTE_STATE_WINDOW_SECONDS", "6.0")
PVP_ROUTE_HISTORY_LIMIT = _get_int("PVP_ROUTE_HISTORY_LIMIT", "6")
PVP_ROUTE_HISTORY_WINDOW_SECONDS = _get_float("PVP_ROUTE_HISTORY_WINDOW_SECONDS", "10.0")
PVP_ROUTE_JOIN_LIMIT = _get_int("PVP_ROUTE_JOIN_LIMIT", "4")
PVP_ROUTE_JOIN_WINDOW_SECONDS = _get_float("PVP_ROUTE_JOIN_WINDOW_SECONDS", "8.0")
PVP_UI_HISTORY_LIMIT = _get_int("PVP_UI_HISTORY_LIMIT", "30")
PVP_UI_INVENTORY_CACHE_TTL_MS = _get_int("PVP_UI_INVENTORY_CACHE_TTL_MS", "45000")
PVP_UI_STATE_REFRESH_MIN_GAP_MS = _get_int("PVP_UI_STATE_REFRESH_MIN_GAP_MS", "1200")
PVP_UI_HISTORY_CACHE_TTL_MS = _get_int("PVP_UI_HISTORY_CACHE_TTL_MS", "15000")
PVP_UI_COUNTDOWN_INTERVAL_MS = _get_int("PVP_UI_COUNTDOWN_INTERVAL_MS", "250")
PVP_UI_POLL_MS = _get_int("PVP_UI_POLL_MS", "3000")
PVP_UI_SPIN_START_DELAY_MS = _get_int("PVP_UI_SPIN_START_DELAY_MS", "80")
PVP_UI_WIN_MODAL_DELAY_MS = _get_int("PVP_UI_WIN_MODAL_DELAY_MS", "4700")
PVP_UI_RESULT_RESET_MS = _get_int("PVP_UI_RESULT_RESET_MS", "5600")
PVP_UI_INVENTORY_SYNC_DELAY_MS = _get_int("PVP_UI_INVENTORY_SYNC_DELAY_MS", "160")

# Crash
CRASH_ENABLED = _get_bool("CRASH_ENABLED", "1")
CRASH_RTP = _get_float("CRASH_RTP", str(RTP))
CRASH_HOUSE_EDGE = _normalize_percent(_get_env("CRASH_HOUSE_EDGE", str(max(0.0, 1.0 - CRASH_RTP))))
CRASH_MIN_BET_STARS = int(_get_env("CRASH_MIN_BET_STARS", str(max(10, MIN_BET_STARS))))
CRASH_MAX_BET_STARS = int(_get_env("CRASH_MAX_BET_STARS", str(MAX_BET)))
CRASH_MIN_BET_TON = _get_float("CRASH_MIN_BET_TON", str(MIN_BET_TON))
CRASH_MAX_BET_TON = _get_float("CRASH_MAX_BET_TON", "10")
CRASH_BANKROLL_STARS = int(_get_env("CRASH_BANKROLL_STARS", "25000"))
CRASH_BANKROLL_TON = _get_float("CRASH_BANKROLL_TON", "150")
CRASH_GROW_BANKROLL_FROM_LOSSES = _get_bool("CRASH_GROW_BANKROLL_FROM_LOSSES", "1")
CRASH_MAX_PAYOUT_BANKROLL_PERCENT = _normalize_percent(_get_env("CRASH_MAX_PAYOUT_BANKROLL_PERCENT", "0.05"))
CRASH_TICK_MS = int(_get_env("CRASH_TICK_MS", "100"))
CRASH_START_DELAY_MS = int(_get_env("CRASH_START_DELAY_MS", "7000"))
CRASH_ROUND_COOLDOWN_MS = int(_get_env("CRASH_ROUND_COOLDOWN_MS", "3500"))
CRASH_GROWTH_RATE = _get_float("CRASH_GROWTH_RATE", "0.18")
CRASH_SPEED_FACTOR = _get_float("CRASH_SPEED_FACTOR", "1.0")
CRASH_MAX_MULTIPLIER = _get_float("CRASH_MAX_MULTIPLIER", "250")
CRASH_MIN_CRASH_POINT = _get_float("CRASH_MIN_CRASH_POINT", "1.00")
CRASH_HISTORY_LIMIT = int(_get_env("CRASH_HISTORY_LIMIT", "11"))
CRASH_BOTS_ENABLED = _get_bool("CRASH_BOTS_ENABLED", "1")
CRASH_BOTS_MIN_COUNT = int(_get_env("CRASH_BOTS_MIN_COUNT", "1"))
CRASH_BOTS_MAX_COUNT = int(_get_env("CRASH_BOTS_MAX_COUNT", "5"))
CRASH_BOTS_MIN_BET_STARS = int(_get_env("CRASH_BOTS_MIN_BET_STARS", "10"))
CRASH_BOTS_MAX_BET_STARS = int(_get_env("CRASH_BOTS_MAX_BET_STARS", "500"))
CRASH_BOTS_MIN_BET_TON = _get_float("CRASH_BOTS_MIN_BET_TON", "0.2")
CRASH_BOTS_MAX_BET_TON = _get_float("CRASH_BOTS_MAX_BET_TON", "3")
CRASH_BOTS_AUTO_CASHOUT_MIN = _get_float("CRASH_BOTS_AUTO_CASHOUT_MIN", "1.10")
CRASH_BOTS_AUTO_CASHOUT_MAX = _get_float("CRASH_BOTS_AUTO_CASHOUT_MAX", "6.00")
CRASH_BOT_NAMES = _get_list("CRASH_BOT_NAMES", "Aviator Max|Turbo Fox|Neon Jet|Orbit Ace|Lucky Pilot|Sky Bolt|Rocket Ron|Cloud Nine")
CRASH_BOT_AVATARS = _get_list("CRASH_BOT_AVATARS", "✈️|🚀|🛩️|🌪️|⚡|🦊|🎯|🔥")
CRASH_MAX_NFT_TON = _get_float("CRASH_MAX_NFT_TON", "5")
CRASH_NFT_TOO_EXPENSIVE_MESSAGE_RU = _get_env("CRASH_NFT_TOO_EXPENSIVE_MESSAGE_RU", "Выберите NFT дешевле 5 TON")
CRASH_ROUTE_STATE_LIMIT = _get_int("CRASH_ROUTE_STATE_LIMIT", "6")
CRASH_ROUTE_STATE_WINDOW_SECONDS = _get_float("CRASH_ROUTE_STATE_WINDOW_SECONDS", "3.0")
CRASH_ROUTE_HISTORY_LIMIT = _get_int("CRASH_ROUTE_HISTORY_LIMIT", "6")
CRASH_ROUTE_HISTORY_WINDOW_SECONDS = _get_float("CRASH_ROUTE_HISTORY_WINDOW_SECONDS", "8.0")
CRASH_ROUTE_PREFERENCES_LIMIT = _get_int("CRASH_ROUTE_PREFERENCES_LIMIT", "4")
CRASH_ROUTE_PREFERENCES_WINDOW_SECONDS = _get_float("CRASH_ROUTE_PREFERENCES_WINDOW_SECONDS", "10.0")
CRASH_ROUTE_BET_LIMIT = _get_int("CRASH_ROUTE_BET_LIMIT", "4")
CRASH_ROUTE_BET_WINDOW_SECONDS = _get_float("CRASH_ROUTE_BET_WINDOW_SECONDS", "6.0")
CRASH_ROUTE_CASHOUT_LIMIT = _get_int("CRASH_ROUTE_CASHOUT_LIMIT", "5")
CRASH_ROUTE_CASHOUT_WINDOW_SECONDS = _get_float("CRASH_ROUTE_CASHOUT_WINDOW_SECONDS", "4.0")
CRASH_UI_HISTORY_PAGE_LIMIT = _get_int("CRASH_UI_HISTORY_PAGE_LIMIT", "30")
CRASH_UI_LIVE_PLAYERS_SYNC_MS = _get_int("CRASH_UI_LIVE_PLAYERS_SYNC_MS", "80")
CRASH_UI_TAKEOFF_MS = _get_int("CRASH_UI_TAKEOFF_MS", "820")
CRASH_UI_CRASH_FX_MS = _get_int("CRASH_UI_CRASH_FX_MS", "700")
CRASH_UI_CASHOUT_MARKER_HOLD_MS = _get_int("CRASH_UI_CASHOUT_MARKER_HOLD_MS", "1000")
CRASH_UI_SMOKE_DELAY_EARLY_MS = _get_int("CRASH_UI_SMOKE_DELAY_EARLY_MS", "210")
CRASH_UI_SMOKE_DELAY_LATE_MS = _get_int("CRASH_UI_SMOKE_DELAY_LATE_MS", "140")
CRASH_UI_SMOKE_LIFETIME_MS = _get_int("CRASH_UI_SMOKE_LIFETIME_MS", "820")
CRASH_UI_SMOKE_MAX_PUFFS = _get_int("CRASH_UI_SMOKE_MAX_PUFFS", "10")
CRASH_UI_HIDDEN_RENDER_DELAY_MS = _get_int("CRASH_UI_HIDDEN_RENDER_DELAY_MS", "360")
CRASH_POLL_WAITING_MS = _get_int("CRASH_POLL_WAITING_MS", "1200")
CRASH_POLL_FLYING_IDLE_MS = _get_int("CRASH_POLL_FLYING_IDLE_MS", "420")
CRASH_POLL_FLYING_ACTIVE_MS = _get_int("CRASH_POLL_FLYING_ACTIVE_MS", "260")
CRASH_POLL_CRASHED_MS = _get_int("CRASH_POLL_CRASHED_MS", "600")


CASES_ENABLED = _get_bool("CASES_ENABLED", "1")
CASES_MIN_ITEMS = int(_get_env("CASES_MIN_ITEMS", "6"))
CASES_MAX_ITEMS = int(_get_env("CASES_MAX_ITEMS", "0"))
CASES_MIN_PRIZES = int(_get_env("CASES_MIN_PRIZES", "1"))
CASES_MIN_EMPTY_SLOTS = int(_get_env("CASES_MIN_EMPTY_SLOTS", "2"))
CASES_EMPTY_SLOT_LABEL = _get_env("CASES_EMPTY_SLOT_LABEL", "Respect")
CASES_EMPTY_SLOT_WEIGHT = _get_float("CASES_EMPTY_SLOT_WEIGHT", "1")
CASES_CREATION_FEE_STARS = int(_get_env("CASES_CREATION_FEE_STARS", "50"))
CASES_OPEN_FEE_PERCENT = _normalize_percent(_get_env("CASES_OPEN_FEE_PERCENT", "0.10"))
CASES_MIN_TON_PRICE = _get_float("CASES_MIN_TON_PRICE", "0.1")
CASES_MAX_TON_ITEMS = int(_get_env("CASES_MAX_TON_ITEMS", "6"))
CASES_MAX_TON_PRICE = _get_float("CASES_MAX_TON_PRICE", "100")
CASES_TARGET_RTP = _normalize_ratio(_get_env("CASES_TARGET_RTP", _get_env("CASES_RTP_MAX", "0.70")), 0.70)
CASES_RTP_MAX = CASES_TARGET_RTP
CASES_DROP_RARITY_EXP = _get_float("CASES_DROP_RARITY_EXP", "1.15")
CASES_SPIN_DURATION_MS = int(_get_env("CASES_SPIN_DURATION_MS", "4200"))
CASES_CHANNEL_POST_TEMPLATE = _get_env("CASES_CHANNEL_POST_TEMPLATE", "")
CASES_OPEN_HINT_RU = _get_env(
    "CASES_OPEN_HINT_RU",
    f"При открытии кейса в Stars оплата проходит напрямую боту, в TON сумма списывается с игрового баланса. Создатель кейса получает выплату на игровой баланс за вычетом комиссии {int(round(CASES_OPEN_FEE_PERCENT * 100))}%.",
)

_TON_RATE_BOOTSTRAP_ON_START = _get_bool("TON_RATE_BOOTSTRAP_ON_START", "0")
_RATE_CACHE = {"value": float(FALLBACK_STARS_PER_TON), "ts": int(time.time())}


def get_ton_price_usd():
    try:
        url = "https://api.coingecko.com/api/v3/simple/price?ids=the-open-network&vs_currencies=usd"
        r = requests.get(url, timeout=(1.5, 2.5))
        data = r.json()
        return float(data["the-open-network"]["usd"])
    except Exception as e:
        logger.warning("TON price fetch failed: %s", e)
        return None


def _compute_stars_per_ton() -> float:
    ton_price = get_ton_price_usd()

    if ton_price:
        stars = max(1.0, round(ton_price * TON_RATE_MULTIPLIER, 2))
        logger.info("Dynamic TON rate: 1 TON ≈ %s Stars", stars)
        return stars

    logger.warning("Using fallback TON rate")
    return float(FALLBACK_STARS_PER_TON)


def get_stars_per_ton(refresh: bool = False) -> float:
    now = int(time.time())
    cached_value = _RATE_CACHE.get("value")
    cached_ts = int(_RATE_CACHE.get("ts") or 0)

    if not refresh and cached_value and (now - cached_ts) < max(60, TON_RATE_CACHE_TTL_SECONDS):
        return float(cached_value)

    value = _compute_stars_per_ton()
    _RATE_CACHE["value"] = float(value)
    _RATE_CACHE["ts"] = now
    return float(value)


STARS_PER_TON = float(_RATE_CACHE["value"])
if _TON_RATE_BOOTSTRAP_ON_START:
    try:
        STARS_PER_TON = get_stars_per_ton(refresh=True)
    except Exception:
        logger.warning("TON rate bootstrap failed, using fallback value")

if not API_TOKEN:
    raise ValueError("API_TOKEN is not set")

if not TON_API_KEY:
    raise ValueError("TON_API_KEY is not set")

if MIN_BET_STARS <= 0:
    raise ValueError("MIN_BET_STARS must be > 0")

if MIN_BET_TON <= 0:
    raise ValueError("MIN_BET_TON must be > 0")

if MIN_TON_DEPOSIT <= 0:
    raise ValueError("MIN_TON_DEPOSIT must be > 0")
if MIN_TON_DEPOSIT_FOR_WITHDRAW < 0:
    raise ValueError("MIN_TON_DEPOSIT_FOR_WITHDRAW must be >= 0")
if MIN_STARS_DEPOSIT_FOR_WITHDRAW < 0:
    raise ValueError("MIN_STARS_DEPOSIT_FOR_WITHDRAW must be >= 0")

if MIN_WITHDRAW_STARS <= 0:
    raise ValueError("MIN_WITHDRAW_STARS must be > 0")

if MAX_WITHDRAW_STARS < MIN_WITHDRAW_STARS:
    raise ValueError("MAX_WITHDRAW_STARS must be >= MIN_WITHDRAW_STARS")
if WITHDRAW_MAX_PAYOUT_TO_DEPOSIT_MULTIPLIER < 0:
    raise ValueError("WITHDRAW_MAX_PAYOUT_TO_DEPOSIT_MULTIPLIER must be >= 0")
if AUTO_WITHDRAW_MAX_PAYOUT_TO_DEPOSIT_MULTIPLIER < 0:
    raise ValueError("AUTO_WITHDRAW_MAX_PAYOUT_TO_DEPOSIT_MULTIPLIER must be >= 0")


if CRASH_MIN_BET_STARS <= 0:
    raise ValueError("CRASH_MIN_BET_STARS must be > 0")

if CRASH_MAX_BET_STARS < CRASH_MIN_BET_STARS:
    raise ValueError("CRASH_MAX_BET_STARS must be >= CRASH_MIN_BET_STARS")

if CRASH_MIN_BET_TON <= 0:
    raise ValueError("CRASH_MIN_BET_TON must be > 0")

if CRASH_MAX_BET_TON < CRASH_MIN_BET_TON:
    raise ValueError("CRASH_MAX_BET_TON must be >= CRASH_MIN_BET_TON")

if PLINKO_MIN_BET_STARS <= 0:
    raise ValueError("PLINKO_MIN_BET_STARS must be > 0")

if PLINKO_MAX_BET_STARS < PLINKO_MIN_BET_STARS:
    raise ValueError("PLINKO_MAX_BET_STARS must be >= PLINKO_MIN_BET_STARS")

if PLINKO_MIN_BET_TON <= 0:
    raise ValueError("PLINKO_MIN_BET_TON must be > 0")

if PLINKO_MAX_BET_TON < PLINKO_MIN_BET_TON:
    raise ValueError("PLINKO_MAX_BET_TON must be >= PLINKO_MIN_BET_TON")

if LUCKY_MIN_BET_STARS <= 0:
    raise ValueError("LUCKY_MIN_BET_STARS must be > 0")

if LUCKY_MAX_BET_STARS < LUCKY_MIN_BET_STARS:
    raise ValueError("LUCKY_MAX_BET_STARS must be >= LUCKY_MIN_BET_STARS")

if LUCKY_MIN_BET_TON <= 0:
    raise ValueError("LUCKY_MIN_BET_TON must be > 0")

if LUCKY_MAX_BET_TON < LUCKY_MIN_BET_TON:
    raise ValueError("LUCKY_MAX_BET_TON must be >= LUCKY_MIN_BET_TON")

if MINES_MIN_BET_STARS <= 0:
    raise ValueError("MINES_MIN_BET_STARS must be > 0")

if MINES_MAX_BET_STARS < MINES_MIN_BET_STARS:
    raise ValueError("MINES_MAX_BET_STARS must be >= MINES_MIN_BET_STARS")

if MINES_MIN_BET_TON <= 0:
    raise ValueError("MINES_MIN_BET_TON must be > 0")

if MINES_MAX_BET_TON < MINES_MIN_BET_TON:
    raise ValueError("MINES_MAX_BET_TON must be >= MINES_MIN_BET_TON")

if MINES_MIN_BOMBS <= 0:
    raise ValueError("MINES_MIN_BOMBS must be > 0")

if MINES_MAX_BOMBS < MINES_MIN_BOMBS:
    raise ValueError("MINES_MAX_BOMBS must be >= MINES_MIN_BOMBS")

if MINES_BOARD_SIZE < 9:
    raise ValueError("MINES_BOARD_SIZE must be >= 9")

if MINES_MAX_BOMBS >= MINES_BOARD_SIZE:
    raise ValueError("MINES_MAX_BOMBS must be < MINES_BOARD_SIZE")

if DATABASE_ENGINE not in {"sqlite", "postgresql"}:
    raise ValueError("DATABASE_ENGINE must be either 'sqlite' or 'postgresql'")

logger.info("Config loaded successfully")
logger.info("WEBAPP_URL=%s", WEBAPP_URL)
logger.info("Database engine configured: %s", DATABASE_ENGINE)
logger.info("SQLite DB path: %s", SQLITE_DB_PATH)
logger.info("SQLite timeout seconds: %s", SQLITE_TIMEOUT_SECONDS)
logger.info("TON wallet configured: %s", bool(TON_WALLET))
logger.info("TON payout wallet configured: %s", bool(TON_PAYOUT_WALLET))
logger.info("TON payout mnemonic configured: %s", bool(TON_PAYOUT_MNEMONIC))
logger.info("Auto withdraw enabled: %s", AUTO_WITHDRAW_ENABLED)
logger.info("Auto withdraw min TON: %s", AUTO_WITHDRAW_MIN_TON)
logger.info("Auto withdraw max TON: %s", AUTO_WITHDRAW_MAX_TON)
logger.info("Auto withdraw user daily limit TON: %s", AUTO_WITHDRAW_USER_DAILY_LIMIT_TON)
logger.info("Auto withdraw disable for risk users: %s", AUTO_WITHDRAW_DISABLE_FOR_RISK_USERS)
logger.info("Auto withdraw requires bound wallet: %s", AUTO_WITHDRAW_REQUIRE_BOUND_WALLET)


def get_telegram_bot_username(refresh: bool = False) -> str:
    global _RESOLVED_TELEGRAM_BOT_USERNAME, _TELEGRAM_BOT_USERNAME_LOOKUP_FAILED

    if _RESOLVED_TELEGRAM_BOT_USERNAME and not refresh:
        return _RESOLVED_TELEGRAM_BOT_USERNAME

    if _TELEGRAM_BOT_USERNAME_LOOKUP_FAILED and not refresh:
        return _RESOLVED_TELEGRAM_BOT_USERNAME or ""

    if not API_TOKEN:
        return _RESOLVED_TELEGRAM_BOT_USERNAME or ""

    try:
        response = requests.get(
            f"https://api.telegram.org/bot{API_TOKEN}/getMe",
            timeout=5,
        )
        payload = response.json() if response.ok else {}
        username = str(((payload or {}).get("result") or {}).get("username") or "").strip().lstrip("@")
        if username:
            _RESOLVED_TELEGRAM_BOT_USERNAME = username
            _TELEGRAM_BOT_USERNAME_LOOKUP_FAILED = False
            return _RESOLVED_TELEGRAM_BOT_USERNAME
    except Exception:
        logger.exception("Failed to resolve Telegram bot username via getMe")

    _TELEGRAM_BOT_USERNAME_LOOKUP_FAILED = True
    return _RESOLVED_TELEGRAM_BOT_USERNAME or ""


def build_telegram_main_mini_app_link(start_param: str = "") -> str:
    username = get_telegram_bot_username()
    if not username:
        return WEBAPP_URL

    base = f"https://t.me/{username}?startapp"
    start_param = str(start_param or "").strip()
    if start_param:
        base = f"{base}={quote(start_param, safe='')}"

    if TELEGRAM_MINI_APP_MODE in {"compact", "fullscreen"}:
        joiner = "&" if "?" in base else "?"
        base = f"{base}{joiner}mode={TELEGRAM_MINI_APP_MODE}"

    return base

logger.info("TON invoice lifetime: %s", TON_INVOICE_LIFETIME)
logger.info("Stars per TON: %s", STARS_PER_TON)
logger.info("Withdraw fee percent: %s", WITHDRAW_FEE_PERCENT)
logger.info("MIN_TON_DEPOSIT=%s", MIN_TON_DEPOSIT)
logger.info("MIN_TON_DEPOSIT_FOR_WITHDRAW=%s", MIN_TON_DEPOSIT_FOR_WITHDRAW)
logger.info("MIN_STARS_DEPOSIT_FOR_WITHDRAW=%s", MIN_STARS_DEPOSIT_FOR_WITHDRAW)
logger.info("MAX_WITHDRAW_REQUESTS_PER_DAY=%s", MAX_WITHDRAW_REQUESTS_PER_DAY)
logger.info("WITHDRAW_MIN_DEPOSIT_AGE_MINUTES=%s", WITHDRAW_MIN_DEPOSIT_AGE_MINUTES)
logger.info("WITHDRAW_DAILY_LIMIT_TON=%s", WITHDRAW_DAILY_LIMIT_TON)
logger.info("BIND_TON_WALLET_PER_HOUR_LIMIT=%s", BIND_TON_WALLET_PER_HOUR_LIMIT)
logger.info("UNBIND_TON_WALLET_PER_HOUR_LIMIT=%s", UNBIND_TON_WALLET_PER_HOUR_LIMIT)
logger.info("DEPOSIT_ATTEMPTS_PER_HOUR_LIMIT=%s", DEPOSIT_ATTEMPTS_PER_HOUR_LIMIT)
logger.info("DEPOSIT_PAID_PER_DAY_LIMIT=%s", DEPOSIT_PAID_PER_DAY_LIMIT)
logger.info("DEPOSIT_FP_PAID_PER_DAY_LIMIT=%s", DEPOSIT_FP_PAID_PER_DAY_LIMIT)
logger.info("DEPOSIT_ABUSE_SCORE_LIMIT=%s", DEPOSIT_ABUSE_SCORE_LIMIT)
logger.info("DEPOSIT_ABUSE_SCORE_WINDOW_SECONDS=%s", DEPOSIT_ABUSE_SCORE_WINDOW_SECONDS)
logger.info("ABUSE_EVENT_DEDUP_SECONDS=%s", ABUSE_EVENT_DEDUP_SECONDS)
