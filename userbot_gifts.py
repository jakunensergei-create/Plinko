# -*- coding: utf-8 -*-
import asyncio
import json
import logging
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
import os
import shutil
import requests
from network_patch import prefer_ipv4, build_telethon_proxy
from retry_utils import format_retry_after_text as _format_retry_after_text

from telethon import TelegramClient, events, types, functions, utils
from telethon.errors import SessionPasswordNeededError, BadRequestError
from telethon.tl.types import MessageActionStarGift, MessageActionStarGiftUnique

from config import (
    API_TOKEN,
    AUTO_GIFT_DEBUG,
    AUTO_GIFT_SYNC_ENABLED,
    GIFT_BANK_USERNAME,
    GIFT_WITHDRAW_FEE_STARS,
    STARS_PER_TON,
    TG_API_HASH,
    TG_API_ID,
    TG_SESSION_NAME,
)
from database import add_auto_gift_event, init, upsert_gift_price_cache, get_pending_gift_withdrawals, set_gift_withdrawal_processing, complete_gift_withdrawal_step, fail_gift_withdrawal, mark_gift_withdrawal_waiting, connect
from fragment_prices import slugify_gift_name, build_fragment_slug_candidates, split_gift_slug

prefer_ipv4()
logging.basicConfig(level=logging.INFO, force=True)
logger = logging.getLogger("gift-userbot")

SESSION_SUFFIXES = ("", ".session", ".session-journal")

GIFT_PREVIEWS_DIR = Path(__file__).resolve().parent / "gift_previews"
GIFT_PREVIEWS_DIR.mkdir(parents=True, exist_ok=True)

LISTENER_SELF_ID = 0
_RECENT_OUTGOING_GIFTS: dict[tuple[int, str], int] = {}


def _normalize_session_name(session_name: str) -> str:
    raw = str(session_name or "").strip() or "userbot_gifts"
    if raw.endswith(".session"):
        raw = raw[:-8]
    return raw


def _session_exists(session_name: str) -> bool:
    base = _normalize_session_name(session_name)
    for suffix in SESSION_SUFFIXES:
        path = Path(base + suffix)
        if path.exists():
            return True
    return False


def _prepare_listener_session_name(session_name: str) -> str:
    source_base = _normalize_session_name(session_name)
    listener_base = _normalize_session_name(f"{source_base}_listener")
    if not _session_exists(listener_base) and _session_exists(source_base):
        for suffix in SESSION_SUFFIXES:
            src = Path(source_base + suffix)
            dst = Path(listener_base + suffix)
            if src.exists() and not dst.exists():
                try:
                    shutil.copy2(src, dst)
                except Exception as exc:
                    if AUTO_GIFT_DEBUG:
                        logger.warning("Failed to clone session file %s -> %s: %s", src, dst, exc)
    return listener_base


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return int(default)
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return int(value)
        if isinstance(value, float):
            return int(value)
        text = str(value).strip()
        if not text:
            return int(default)
        return int(float(text.replace(",", ".")))
    except Exception:
        return int(default)


def _remember_recent_outgoing_gift(peer_user_id: int, gift_key: str, ttl_seconds: int = 600) -> None:
    uid = _safe_int(peer_user_id, 0)
    key = str(gift_key or "").strip()
    if uid <= 0 or not key:
        return
    now = int(time.time())
    expire_before = now - max(30, int(ttl_seconds or 600))
    stale = [k for k, ts in _RECENT_OUTGOING_GIFTS.items() if _safe_int(ts, 0) < expire_before]
    for k in stale:
        _RECENT_OUTGOING_GIFTS.pop(k, None)
    _RECENT_OUTGOING_GIFTS[(uid, key)] = now


def _is_recent_outgoing_mirror(peer_user_id: int, gift_key: str, window_seconds: int = 600) -> bool:
    uid = _safe_int(peer_user_id, 0)
    key = str(gift_key or "").strip()
    if uid <= 0 or not key:
        return False
    ts = _safe_int(_RECENT_OUTGOING_GIFTS.get((uid, key)), 0)
    if ts <= 0:
        return False
    return (int(time.time()) - ts) <= max(10, int(window_seconds or 600))


def _notify_bot_user(user_id: int, text: str) -> None:
    uid = _safe_int(user_id, 0)
    message = str(text or "").strip()
    if uid <= 0 or not message or not API_TOKEN:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{API_TOKEN}/sendMessage",
            json={
                "chat_id": uid,
                "text": message,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=8,
        )
    except Exception as exc:
        if AUTO_GIFT_DEBUG:
            logger.warning("notify_bot_user failed user_id=%s: %s", uid, exc)



def _parse_retry_after_seconds(error_text: str) -> int:
    text = str(error_text or '').strip()
    match = re.search(r'STARGIFT_TRANSFER_TOO_EARLY_(\d+)', text)
    if match:
        return _safe_int(match.group(1), 0)
    return 0


def _peer_to_user_id(peer: Any) -> Optional[int]:
    if peer is None:
        return None
    if isinstance(peer, int):
        return int(peer)
    user_id = getattr(peer, "user_id", None)
    if user_id:
        return int(user_id)
    if isinstance(peer, types.PeerUser):
        return int(peer.user_id)
    return None


def _norm_text(value: Any) -> str:
    return re.sub(r'[^a-z0-9]+', '', str(value or '').strip().lower())


def _extract_exact_gift_number_v2(action: Any, gift: Any, message: Any) -> int:
    direct_attrs = ("num", "number", "collectible_num", "gift_num", "unique_number", "serial_number")
    for obj in (action, gift, message):
        if obj is None:
            continue
        for name in direct_attrs:
            value = _safe_int(getattr(obj, name, None), 0)
            if value > 0:
                return value
        for name in ("slug", "gift_slug", "title", "gift_title", "name", "message"):
            raw = getattr(obj, name, None)
            value = _extract_number_from_text(raw)
            if value > 0:
                return value
    try:
        return _extract_number_from_text(getattr(message, "raw_text", None))
    except Exception:
        return 0


def _build_exact_gift_code_v2(base_gift_code: Any, gift_number: int, raw_gift_id: int, message_id: int) -> str:
    base = slugify_gift_name(str(base_gift_code or "").strip())
    if not base:
        base = "gift"
    exact = _safe_int(gift_number, 0)
    if exact > 0:
        return f"{base}-{exact}"
    fallback = _safe_int(raw_gift_id, 0) or _safe_int(message_id, 0)
    if fallback > 0:
        return f"{base}-{fallback}"
    return base


async def _save_exact_gift_preview(
    client: TelegramClient,
    message: Any,
    action: Any,
    gift: Any,
    title: str,
    gift_code: str,
) -> str:
    try:
        gift_key = slugify_gift_name(gift_code or title or "gift") or "gift"
        msg_id = _safe_int(getattr(message, "id", None), 0)
        base_name = f"{gift_key}_{msg_id}" if msg_id > 0 else gift_key

        local_path = None
        if message is not None:
            for ext in (".jpg", ".png", ".webp"):
                target = GIFT_PREVIEWS_DIR / f"{base_name}{ext}"
                if target.exists():
                    return f"/gift_preview_local/{target.name}"
            local_path = await client.download_media(message, file=str(GIFT_PREVIEWS_DIR / base_name))

        if not local_path:
            return ""

        file_path = Path(str(local_path))
        if not file_path.exists():
            return ""
        return f"/gift_preview_local/{file_path.name}"
    except Exception as exc:
        if AUTO_GIFT_DEBUG:
            logger.warning("save_exact_gift_preview failed gift_code=%s: %s", gift_code, exc)
        return ""


def _market_values_from_row(row: Any) -> list[int]:
    values: list[int] = []
    for value in (
        getattr(row, 'resell_min_stars', None),
        getattr(row, 'resell_stars', None),
    ):
        iv = _safe_int(value, 0)
        if iv >= 5:
            values.append(iv)
    resale_amount = getattr(row, 'resell_amount', None)
    if resale_amount:
        try:
            iterable = resale_amount if isinstance(resale_amount, (list, tuple)) else [resale_amount]
            for item in iterable:
                amount = _safe_int(getattr(item, 'amount', None), 0)
                if amount >= 5:
                    values.append(amount)
        except Exception:
            pass
    return values


def _catalog_values_from_row(row: Any) -> list[int]:
    values: list[int] = []
    for value in (
        getattr(row, 'resell_min_stars', None),
        getattr(row, 'resell_stars', None),
    ):
        iv = _safe_int(value, 0)
        if iv >= 5:
            values.append(iv)
    return values


def _row_matches(row: Any, gift_id: int, title: str, fragment_slug: str) -> bool:
    row_id = _safe_int(getattr(row, 'id', None), 0)
    if gift_id and row_id == gift_id:
        return True

    title_norm = _norm_text(title)
    row_title_norm = _norm_text(getattr(row, 'title', None))
    row_slug_norm = _norm_text(getattr(row, 'slug', None))
    frag_norm = _norm_text(fragment_slug)

    if title_norm and row_title_norm == title_norm:
        return True
    if frag_norm and row_slug_norm == frag_norm:
        return True
    if frag_norm and row_title_norm == frag_norm:
        return True
    return False


async def _fetch_telegram_floor_price(client: TelegramClient, gift: Any, title: str, fragment_slug: str) -> tuple[int, str]:
    """Р‘РµСЂС‘С‚ С†РµРЅСѓ С‚РѕР»СЊРєРѕ РёР· Telegram marketplace/resale, Р±РµР· Fragment Рё Р±РµР· base stars."""
    gift_id = _safe_int(getattr(gift, "gift_id", None) or getattr(gift, "id", None), 0)
    matched_row = None

    try:
        req_cls = getattr(functions.payments, 'GetStarGiftsRequest', None)
        if req_cls:
            response = await client(req_cls(hash=0))
            for row in getattr(response, 'gifts', []) or []:
                if _row_matches(row, gift_id, title, fragment_slug):
                    matched_row = row
                    break
    except Exception as exc:
        if AUTO_GIFT_DEBUG:
            logger.info('telegram floor GetStarGifts failed: %s', exc)

    resolved_gift_id = gift_id or _safe_int(getattr(matched_row, 'id', None), 0)

    # 1) РЎР°РјС‹Р№ РїСЂР°РІРёР»СЊРЅС‹Р№ РёСЃС‚РѕС‡РЅРёРє вЂ” РјРёРЅРёРјР°Р»СЊРЅС‹Р№ resale listing РїРѕ gift_id
    if resolved_gift_id:
        try:
            req_cls = getattr(functions.payments, 'GetResaleStarGiftsRequest', None)
            if req_cls:
                response = await client(req_cls(gift_id=resolved_gift_id, offset='', limit=20, sort_by_price=True))
                listing_values: list[int] = []
                for row in getattr(response, 'gifts', []) or []:
                    listing_values.extend(_market_values_from_row(row))
                listing_values = [v for v in listing_values if v >= 5]
                if listing_values:
                    return min(listing_values), 'telegram_api_resale_listing'
        except Exception as exc:
            if AUTO_GIFT_DEBUG:
                logger.info('telegram floor GetResaleStarGifts failed: %s', exc)

    # 2) Р•СЃР»Рё resale list РїСѓСЃС‚ вЂ” РёСЃРїРѕР»СЊР·СѓРµРј catalog resale minimum, РЅРѕ РќР• stars/convert_stars
    if matched_row is not None:
        catalog_values = [v for v in _catalog_values_from_row(matched_row) if v >= 5]
        if catalog_values:
            return min(catalog_values), 'telegram_api_catalog_resale_min'

    return 0, ''

def _pick_stars_price(gift: Any, action: Any, stars_per_ton: float) -> tuple[int, str, str]:
    title = str(getattr(gift, "title", "") or "").strip() or "Telegram Gift"
    fragment_slug = str(getattr(gift, "slug", "") or "").strip() or slugify_gift_name(title)
    for candidate in build_fragment_slug_candidates(title, fragment_slug):
        if candidate:
            fragment_slug = candidate
            break

    # РўРѕР»СЊРєРѕ Telegram marketplace/callback РґР°РЅРЅС‹Рµ. РќРµ РёСЃРїРѕР»СЊР·СѓРµРј Fragment Рё convert/base stars.
    floor_candidates: list[int] = []

    for value in (
        getattr(gift, "resell_min_stars", None),
        getattr(gift, "resell_stars", None),
    ):
        iv = _safe_int(value, 0)
        if iv >= 5:
            floor_candidates.append(iv)

    resale_amount = getattr(action, "resale_amount", None) or getattr(gift, "resell_amount", None)
    if resale_amount:
        try:
            iterable = resale_amount if isinstance(resale_amount, (list, tuple)) else [resale_amount]
            for item in iterable:
                amount = _safe_int(getattr(item, "amount", None), 0)
                if amount >= 5:
                    floor_candidates.append(amount)
        except Exception:
            pass

    stars_value = min(floor_candidates) if floor_candidates else 0

    if stars_value > 0:
        upsert_gift_price_cache(
            fragment_slug or title.lower(),
            title,
            stars_value=stars_value,
            ton_value=round(stars_value / stars_per_ton, 6) if stars_value and stars_per_ton else 0.0,
            source="telegram_market_hint",
            fragment_slug=fragment_slug,
            fragment_url="",
            raw_payload=json.dumps({"fallback": "telegram_market_hint"}, ensure_ascii=False),
        )

    return stars_value, title, fragment_slug


def _build_event_key(message: Any, action: Any, gift_slug: str, sender_id: int) -> str:
    saved_id = getattr(action, "saved_id", None)
    gift_msg_id = getattr(action, "gift_msg_id", None)
    gift_obj = getattr(action, "gift", None)
    gift_id = getattr(gift_obj, "id", None) or getattr(gift_obj, "gift_id", None)
    base = [
        str(sender_id),
        str(getattr(message, "id", 0) or 0),
        str(saved_id or ""),
        str(gift_msg_id or ""),
        str(gift_id or ""),
        gift_slug,
    ]
    return "gift:" + ":".join(base)


def _is_recent_withdraw_echo(user_id: int, gift_code: str, window_seconds: int = 8) -> bool:
    try:
        from database import get_gift_withdrawals
    except Exception:
        return False
    uid = _safe_int(user_id, 0)
    code = str(gift_code or "").strip()
    if uid <= 0 or not code:
        return False
    now = int(time.time())
    try:
        rows = get_gift_withdrawals(uid, limit=20) or []
    except Exception:
        return False
    for row in rows:
        if str(row.get("status") or "") != "done":
            continue
        if str(row.get("gift_code") or "").strip() != code:
            continue
        processed_at = _safe_int(row.get("processed_at"), 0)
        if processed_at > 0 and (now - processed_at) <= max(3, int(window_seconds or 8)):
            return True
    return False


def _has_recent_withdraw_request(user_id: int, gift_code: str, window_seconds: int = 86400) -> bool:
    try:
        from database import get_gift_withdrawals
    except Exception:
        return False
    uid = _safe_int(user_id, 0)
    code = str(gift_code or "").strip()
    if uid <= 0 or not code:
        return False
    now = int(time.time())
    try:
        rows = get_gift_withdrawals(uid, limit=50) or []
    except Exception:
        return False
    for row in rows:
        row_code = str(row.get("gift_code") or "").strip()
        if row_code != code:
            continue
        status = str(row.get("status") or "")
        if status not in {"pending", "processing", "waiting_transfer", "failed", "done"}:
            continue
        ts = _safe_int(row.get("processed_at"), 0) or _safe_int(row.get("created_at"), 0)
        if ts > 0 and (now - ts) <= max(300, int(window_seconds or 86400)):
            return True
    return False


async def ensure_authorized(client: TelegramClient) -> None:
    await client.connect()
    if await client.is_user_authorized():
        return

    print("РЎРµСЃСЃРёСЏ Telegram РЅРµ РЅР°Р№РґРµРЅР°. Р—Р°РїСѓСЃРєР°СЋ QR-РІС…РѕРґ...")
    print("Telegram в†’ РќР°СЃС‚СЂРѕР№РєРё в†’ РЈСЃС‚СЂРѕР№СЃС‚РІР° в†’ РџРѕРґРєР»СЋС‡РёС‚СЊ СѓСЃС‚СЂРѕР№СЃС‚РІРѕ")

    qr = await client.qr_login()
    print("QR URL:", qr.url)

    try:
        await qr.wait(timeout=180)
    except SessionPasswordNeededError:
        password = input("Р’РІРµРґРёС‚Рµ РїР°СЂРѕР»СЊ 2FA РѕС‚ Telegram: ").strip()
        await client.sign_in(password=password)
    except asyncio.TimeoutError:
        raise RuntimeError("QR-РІС…РѕРґ РЅРµ РїРѕРґС‚РІРµСЂР¶РґС‘РЅ Р·Р° 180 СЃРµРєСѓРЅРґ")

    if not await client.is_user_authorized():
        raise RuntimeError("РђРІС‚РѕСЂРёР·Р°С†РёСЏ Telegram РЅРµ Р·Р°РІРµСЂС€РµРЅР°")

    me = await client.get_me()
    print(f"QR-РІС…РѕРґ СѓСЃРїРµС€РµРЅ: @{getattr(me, 'username', None) or 'no_username'}")


def _extract_gift_action_from_message(message: Any) -> Any:
    action = getattr(message, "action", None)
    if isinstance(action, (MessageActionStarGift, MessageActionStarGiftUnique)):
        return action

    for attr_name in ("action", "media", "reply_markup"):
        obj = getattr(message, attr_name, None)
        if isinstance(obj, (MessageActionStarGift, MessageActionStarGiftUnique)):
            return obj
        inner_action = getattr(obj, "action", None)
        if isinstance(inner_action, (MessageActionStarGift, MessageActionStarGiftUnique)):
            return inner_action

    for attr_name in ("message", "msg"):
        nested = getattr(message, attr_name, None)
        if nested is None:
            continue
        nested_action = getattr(nested, "action", None)
        if isinstance(nested_action, (MessageActionStarGift, MessageActionStarGiftUnique)):
            return nested_action

    return None


async def _resolve_sender_id(event: Any, message: Any, action: Any) -> Optional[int]:
    candidates = [
        getattr(action, "from_id", None),
        getattr(action, "peer", None),
        getattr(message, "from_id", None),
        getattr(event, "sender_id", None),
    ]

    for candidate in candidates:
        sender_id = _peer_to_user_id(candidate)
        if sender_id:
            return int(sender_id)

    try:
        sender = await event.get_sender()
        if sender and getattr(sender, "id", None):
            return int(sender.id)
    except Exception:
        pass

    # Some StarGift updates arrive without from_id in RAW events.
    # In this case we use peer_id as a fallback for incoming messages.
    try:
        if not bool(getattr(message, "out", False)):
            peer_sender_id = _peer_to_user_id(getattr(message, "peer_id", None))
            if peer_sender_id and (not LISTENER_SELF_ID or int(peer_sender_id) != int(LISTENER_SELF_ID)):
                return int(peer_sender_id)
    except Exception:
        pass

    return None


async def _process_gift_event(client: TelegramClient, event: Any, message: Any) -> bool:
    action = _extract_gift_action_from_message(message)
    if not action:
        return False

    gift = getattr(action, "gift", None)
    if not gift:
        logger.warning("Gift action without gift payload: msg_id=%s", getattr(message, "id", None))
        return False

    # Не засчитываем исходящие переводы банка как новое поступление в инвентарь.
    # Дополнительно помечаем подарок, чтобы отфильтровать возможный RAW echo с out=False.
    if bool(getattr(message, "out", False)):
        out_peer_id = _peer_to_user_id(getattr(message, "peer_id", None))
        out_gift_id = _safe_int(getattr(gift, "id", None) or getattr(gift, "gift_id", None), 0)
        out_title = str(getattr(gift, "title", "") or "").strip() or "Telegram Gift"
        out_slug = str(getattr(gift, "slug", "") or "").strip() or slugify_gift_name(out_title)
        out_gift_number = _extract_exact_gift_number_v2(action, gift, message)
        out_gift_code = _build_exact_gift_code_v2(
            out_slug or slugify_gift_name(out_title) or f"gift_{_safe_int(getattr(message, 'id', None), 0)}",
            out_gift_number,
            out_gift_id,
            _safe_int(getattr(message, "id", None), 0),
        )
        if out_peer_id and out_gift_id > 0:
            _remember_recent_outgoing_gift(int(out_peer_id), f"id:{out_gift_id}")
        if out_peer_id and out_gift_code:
            _remember_recent_outgoing_gift(int(out_peer_id), f"code:{out_gift_code}")
        return False

    sender_id = await _resolve_sender_id(event, message, action)
    if not sender_id:
        logger.warning(
            "Gift detected but sender_id not found: msg_id=%s action=%r from_id=%r peer_id=%r",
            getattr(message, "id", None),
            action,
            getattr(message, "from_id", None),
            getattr(message, "peer_id", None),
        )
        return False

    stars_value, title, fragment_slug = _pick_stars_price(gift, action, float(STARS_PER_TON or 0))

    telegram_floor_value, telegram_floor_source = await _fetch_telegram_floor_price(client, gift, title, fragment_slug)
    if telegram_floor_value > 0:
        stars_value = telegram_floor_value
        upsert_gift_price_cache(
            fragment_slug or title.lower(),
            title,
            stars_value=stars_value,
            ton_value=round(stars_value / float(STARS_PER_TON or 0), 6) if stars_value and float(STARS_PER_TON or 0) else 0.0,
            source=telegram_floor_source or 'telegram_api_floor',
            fragment_slug=fragment_slug,
            fragment_url='',
            raw_payload=json.dumps({'fallback': 'telegram_api_floor'}, ensure_ascii=False),
        )

    raw_gift_id = getattr(gift, "id", None) or getattr(gift, "gift_id", None)
    gift_number = _extract_exact_gift_number_v2(action, gift, message)
    base_gift_code = fragment_slug or slugify_gift_name(title) or f"gift_{getattr(message, 'id', 0)}"
    gift_code = _build_exact_gift_code_v2(base_gift_code, gift_number, _safe_int(raw_gift_id, 0), _safe_int(getattr(message, "id", None), 0))
    gift_id = str(raw_gift_id or '').strip() or gift_code

    if _safe_int(raw_gift_id, 0) > 0 and _is_recent_outgoing_mirror(sender_id, f"id:{_safe_int(raw_gift_id, 0)}"):
        logger.info(
            "Skip gift credit as outgoing mirror by id: sender_id=%s gift_id=%s msg_id=%s",
            sender_id,
            _safe_int(raw_gift_id, 0),
            _safe_int(getattr(message, "id", None), 0),
        )
        return False
    if gift_code and _is_recent_outgoing_mirror(sender_id, f"code:{gift_code}"):
        logger.info(
            "Skip gift credit as outgoing mirror by code: sender_id=%s gift_code=%s msg_id=%s",
            sender_id,
            gift_code,
            _safe_int(getattr(message, "id", None), 0),
        )
        return False

    if _is_recent_withdraw_echo(sender_id, gift_code, window_seconds=8):
        logger.info(
            "Skip gift credit as recent withdraw echo: sender_id=%s gift_code=%s msg_id=%s",
            sender_id,
            gift_code,
            _safe_int(getattr(message, "id", None), 0),
        )
        return False
    preview_local_url = await _save_exact_gift_preview(client, message, action, gift, title, gift_code)
    event_key = _build_event_key(message, action, gift_code, sender_id)

    payload = {
        "message_id": getattr(message, "id", None),
        "saved_msg_id": getattr(action, "gift_msg_id", None) or getattr(action, "saved_id", None),
        "action_saved_id": getattr(action, "saved_id", None),
        "action_gift_msg_id": getattr(action, "gift_msg_id", None),
        "gift_id": raw_gift_id,
        "peer_id": repr(getattr(message, "peer_id", None)),
        "from_id": repr(getattr(message, "from_id", None)),
        "sender_id": sender_id,
        "gift_title": title,
        "gift_slug": fragment_slug,
        "gift_number": gift_number,
        "gift_repr": repr(gift)[:3000],
        "action_repr": repr(action)[:3000],
        "message_repr": repr(message)[:3000],
        "preview_local_url": preview_local_url,
    }

    result = add_auto_gift_event(
        event_key=event_key,
        user_id=sender_id,
        gift_code=gift_code,
        gift_name=title,
        qty=1,
        stars_value=stars_value,
        source_bot=GIFT_BANK_USERNAME,
        sender_peer=str(sender_id),
        fragment_url="",
        fragment_slug=fragment_slug,
        event_payload=json.dumps(payload, ensure_ascii=False),
        gift_id=gift_id,
    )

    logger.info(
        "Gift credited: sender_id=%s title=%s gift_code=%s result=%s",
        sender_id, title, gift_code, result
    )
    return True






def _extract_payload_dict(source_payload: Any) -> dict:
    try:
        payload = source_payload
        if isinstance(payload, str):
            payload = json.loads(payload or '{}')
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _extract_payload_msg_id(source_payload: Any) -> int:
    payload = _extract_payload_dict(source_payload)
    # message_id РІС…РѕРґСЏС‰РµРіРѕ СЃРѕРѕР±С‰РµРЅРёСЏ РЅРµ СЏРІР»СЏРµС‚СЃСЏ msg_id СЃРѕС…СЂР°РЅС‘РЅРЅРѕРіРѕ РїРѕРґР°СЂРєР° РІ Saved Gifts.
    # РСЃРїРѕР»СЊР·СѓРµРј С‚РѕР»СЊРєРѕ СЂРµР°Р»СЊРЅС‹Рµ РёРґРµРЅС‚РёС„РёРєР°С‚РѕСЂС‹ saved gift, РёРЅР°С‡Рµ РїРѕР»СѓС‡Р°РµРј Р»РѕР¶РЅС‹Р№ exact lookup.
    return _safe_int(
        payload.get('saved_msg_id')
        or payload.get('action_gift_msg_id')
        or payload.get('action_saved_id'),
        0,
    )


def _extract_payload_saved_id(source_payload: Any) -> int:
    payload = _extract_payload_dict(source_payload)
    return _safe_int(payload.get('action_saved_id') or payload.get('saved_id'), 0)


def _extract_payload_gift_msg_id(source_payload: Any) -> int:
    payload = _extract_payload_dict(source_payload)
    return _safe_int(payload.get('action_gift_msg_id') or payload.get('gift_msg_id'), 0)


def _extract_payload_gift_id(source_payload: Any) -> int:
    payload = _extract_payload_dict(source_payload)
    return _safe_int(payload.get('gift_id'), 0)


def _extract_payload_gift_number(source_payload: Any) -> int:
    payload = _extract_payload_dict(source_payload)
    return _safe_int(payload.get('gift_number'), 0)


def _extract_number_from_text(value: Any) -> int:
    raw = str(value or '').strip()
    if not raw:
        return 0
    for pat in (r'(?:#|в„–)\s*(\d+)\b', r'(?:-|_)(\d+)\s*$'):
        m = re.search(pat, raw, flags=re.I)
        if m:
            return _safe_int(m.group(1), 0)
    return 0


def _parse_source_ref(source_ref: str) -> dict:
    ref = str(source_ref or '').strip()
    parts = ref.split(':') if ref else []
    result = {
        'sender_id': 0,
        'message_id': 0,
        'saved_id': 0,
        'gift_msg_id': 0,
        'gift_id': 0,
        'gift_slug': '',
    }
    if len(parts) >= 7 and parts[0] == 'gift':
        result['sender_id'] = _safe_int(parts[1], 0)
        result['message_id'] = _safe_int(parts[2], 0)
        result['saved_id'] = _safe_int(parts[3], 0)
        result['gift_msg_id'] = _safe_int(parts[4], 0)
        result['gift_id'] = _safe_int(parts[5], 0)
        result['gift_slug'] = str(parts[6] or '').strip().lower()
    return result


def _saved_gift_slug(saved: Any) -> str:
    gift = getattr(saved, 'gift', None)
    slug = getattr(gift, 'slug', None)
    if slug:
        return str(slug).strip().lower()
    title = getattr(gift, 'title', None) or ''
    return slugify_gift_name(title)


def _saved_gift_title(saved: Any) -> str:
    gift = getattr(saved, 'gift', None)
    title = getattr(gift, 'title', None)
    return str(title or '').strip()


def _saved_gift_id(saved: Any) -> int:
    gift = getattr(saved, 'gift', None)
    return _safe_int(getattr(gift, 'id', None) or getattr(gift, 'gift_id', None), 0)


def _saved_gift_number(saved: Any) -> int:
    direct_attrs = ('num', 'number', 'collectible_num', 'gift_num', 'unique_number', 'serial_number')
    for obj in (saved, getattr(saved, 'gift', None)):
        if obj is None:
            continue
        for name in direct_attrs:
            value = _safe_int(getattr(obj, name, None), 0)
            if value > 0:
                return value
        for name in ('slug', 'gift_slug', 'title', 'gift_title', 'name'):
            raw = getattr(obj, name, None)
            if isinstance(raw, str):
                for pat in (r'(?:#|в„–)\s*(\d+)\b', r'(?:-|_)(\d+)\s*$'):
                    m = re.search(pat, raw, flags=re.I)
                    if m:
                        return _safe_int(m.group(1), 0)
    return 0


def _normalize_exact_slug(value: str) -> str:
    raw = str(value or '').strip().lower()
    if not raw:
        return ''
    m = re.match(r'^(.*?)-(?:(\d+))$', raw)
    if m:
        return str(m.group(1) or '').strip('-_ ')
    return raw


def _saved_all_ids(saved: Any) -> set[int]:
    values: set[int] = set()
    for obj in (saved, getattr(saved, 'gift', None)):
        if obj is None:
            continue
        for name in ('id', 'gift_id', 'saved_id', 'saved_star_gift_id', 'gift_msg_id', 'msg_id', 'convert_stars', 'transfer_stars'):
            value = _safe_int(getattr(obj, name, None), 0)
            if value > 0:
                values.add(value)
    return values


def _saved_saved_id(saved: Any) -> int:
    return _safe_int(
        getattr(saved, 'saved_id', None)
        or getattr(saved, 'saved_star_gift_id', None)
        or getattr(saved, 'id', None),
        0,
    )


def _saved_gift_msg_id(saved: Any) -> int:
    return _safe_int(getattr(saved, 'gift_msg_id', None), 0)


def _saved_matches(saved: Any, *, exact_msg_id: int = 0, saved_id: int = 0, gift_msg_id: int = 0, gift_id: int = 0, gift_number: int = 0, gift_slug: str = '', gift_name: str = '') -> tuple[int, str]:
    msg_id = _safe_int(getattr(saved, 'msg_id', None), 0)
    saved_saved_id = _saved_saved_id(saved)
    saved_gift_msg_id = _saved_gift_msg_id(saved)
    saved_gift_id = _saved_gift_id(saved)
    saved_gift_number = _saved_gift_number(saved)
    saved_slug = _saved_gift_slug(saved)
    saved_title_norm = _norm_text(_saved_gift_title(saved))
    target_slug = _normalize_exact_slug(slugify_gift_name(gift_slug or gift_name))
    target_title_norm = _norm_text(gift_name)
    all_ids = _saved_all_ids(saved)

    if exact_msg_id and msg_id == exact_msg_id:
        return 100, 'msg_id'
    if saved_id and saved_saved_id and saved_saved_id == saved_id:
        return 95, 'saved_id'
    if gift_msg_id and saved_gift_msg_id and saved_gift_msg_id == gift_msg_id:
        return 94, 'gift_msg_id'
    if gift_id and gift_id in all_ids:
        return 96, 'gift_id_exact'
    if gift_number and saved_gift_number and saved_gift_number == gift_number:
        return 97, 'gift_number_exact'

    score = 0
    reason_bits = []
    if gift_id and saved_gift_id and saved_gift_id == gift_id:
        score += 40
        reason_bits.append('gift_id')
    if gift_number and saved_gift_number and saved_gift_number == gift_number:
        score += 45
        reason_bits.append('gift_number')
    if target_slug and saved_slug and saved_slug == target_slug:
        score += 30
        reason_bits.append('slug')
    if target_title_norm and saved_title_norm and saved_title_norm == target_title_norm:
        score += 20
        reason_bits.append('title')

    if score >= 50:
        return score, '+'.join(reason_bits)
    return 0, ''


async def _find_saved_gift_input(
    client: TelegramClient,
    saved_msg_id: int = 0,
    saved_id: int = 0,
    gift_msg_id: int = 0,
    gift_id: int = 0,
    gift_number: int = 0,
    gift_slug: str = '',
    gift_name: str = '',
    require_exact: bool = False,
) -> tuple[Any, int, str]:
    me = await client.get_input_entity('me')
    offset = ''
    scanned = 0
    matches: list[tuple[int, int, str]] = []

    while True:
        result = await client(functions.payments.GetSavedStarGiftsRequest(peer=me, offset=offset, limit=100))
        gifts = list(getattr(result, 'gifts', None) or [])
        if not gifts:
            break
        for saved in gifts:
            msg_id = _safe_int(getattr(saved, 'msg_id', None), 0)
            score, reason = _saved_matches(
                saved,
                exact_msg_id=saved_msg_id,
                saved_id=saved_id,
                gift_msg_id=gift_msg_id,
                gift_id=gift_id,
                gift_number=gift_number,
                gift_slug=gift_slug,
                gift_name=gift_name,
            )
            if score >= 94:
                return types.InputSavedStarGiftUser(msg_id=msg_id), msg_id, f'exact_{reason}'
            if score > 0:
                matches.append((score, msg_id, reason))
        scanned += len(gifts)
        offset = str(getattr(result, 'next_offset', '') or '')
        if not offset or scanned >= 500:
            break

    if matches:
        matches.sort(key=lambda item: (-item[0], -item[1]))
        best = matches[0]
        same_best = [m for m in matches if m[0] == best[0]]
        if not require_exact:
            return types.InputSavedStarGiftUser(msg_id=best[1]), best[1], f'best_{best[2]}'
        if len(matches) == 1 or len(same_best) == 1:
            return types.InputSavedStarGiftUser(msg_id=best[1]), best[1], f'unique_{best[2]}'

    return None, 0, ''


async def _resolve_target_entity(client: TelegramClient, target_user_id: int):
    target_user_id = _safe_int(target_user_id, 0)
    if target_user_id <= 0:
        raise ValueError(f"invalid_target_user_id:{target_user_id}")

    resolve_errors: list[str] = []

    try:
        return await client.get_input_entity(int(target_user_id))
    except Exception as first_exc:
        resolve_errors.append(f'direct:{first_exc}')

    username = ''
    try:
        with connect() as conn:
            row = conn.execute('SELECT username FROM users WHERE id=? LIMIT 1', (int(target_user_id),)).fetchone()
            username = str((row['username'] if row else '') or '').strip().lstrip('@')
    except Exception as db_exc:
        logger.exception('Failed to load username for target resolve: user_id=%s', target_user_id)
        resolve_errors.append(f'db:{db_exc}')

    if username:
        try:
            return await client.get_input_entity(f'@{username}')
        except Exception as username_exc:
            resolve_errors.append(f'username:@{username}:{username_exc}')

    try:
        async for dialog in client.iter_dialogs(limit=300):
            entity = getattr(dialog, 'entity', None)
            if _safe_int(getattr(entity, 'id', None), 0) == target_user_id:
                return utils.get_input_peer(entity)
    except Exception as dialog_exc:
        logger.exception('Target entity dialog scan failed: user_id=%s', target_user_id)
        resolve_errors.append(f'dialogs:{dialog_exc}')

    logger.warning(
        'Target entity resolve failed: user_id=%s username=@%s details=%s',
        target_user_id,
        username or '',
        ' | '.join(resolve_errors)[:1000],
    )
    raise ValueError(f'target_entity_not_found:user_id={target_user_id};username={username or ""}')


async def _transfer_collectible_gift(
    client: TelegramClient,
    gift_slug: str,
    target_user_id: int,
    saved_msg_id: int = 0,
    source_payload: Any = None,
    gift_name: str = '',
    source_ref: str = '',
) -> tuple[bool, str, int, str]:
    target = await _resolve_target_entity(client, int(target_user_id))
    ref_info = _parse_source_ref(source_ref)

    exact_msg_id = _safe_int(saved_msg_id or _extract_payload_msg_id(source_payload) or ref_info.get('gift_msg_id') or ref_info.get('saved_id'), 0)
    # РРЅРѕРіРґР° СЃС‚Р°СЂС‹Рµ Р·Р°РїРёСЃРё СЃРѕРґРµСЂР¶Р°С‚ С‚РѕР»СЊРєРѕ message_id РІС…РѕРґСЏС‰РµРіРѕ СЃРѕРѕР±С‰РµРЅРёСЏ, РєРѕС‚РѕСЂС‹Р№ РЅРµ РіРѕРґРёС‚СЃСЏ РєР°Рє saved gift msg_id.
    if exact_msg_id and exact_msg_id == _safe_int(ref_info.get('message_id'), 0):
        exact_msg_id = 0
    exact_saved_id = _safe_int(_extract_payload_saved_id(source_payload) or ref_info.get('saved_id'), 0)
    exact_gift_msg_id = _safe_int(_extract_payload_gift_msg_id(source_payload) or ref_info.get('gift_msg_id'), 0)
    exact_gift_id = _safe_int(_extract_payload_gift_id(source_payload) or ref_info.get('gift_id'), 0)
    exact_gift_number = _safe_int(_extract_payload_gift_number(source_payload) or _extract_number_from_text(gift_slug) or _extract_number_from_text(gift_name), 0)
    exact_slug = _normalize_exact_slug(str(gift_slug or ref_info.get('gift_slug') or '').strip())

    stargift = None
    saved = None
    resolved_msg_id = 0
    source_kind = ''

    if exact_msg_id > 0:
        stargift = types.InputSavedStarGiftUser(msg_id=exact_msg_id)
        resolved_msg_id = exact_msg_id
        source_kind = 'exact_msg_id'
        try:
            details = await client(functions.payments.GetSavedStarGiftRequest(stargift=[stargift]))
            gifts = getattr(details, 'gifts', None) or []
            saved = gifts[0] if gifts else None
            if saved is None:
                raise ValueError('saved_gift_not_found_by_msg_id')
        except Exception as exc:
            logger.warning(
                'Gift transfer exact msg_id:%s invalid, scanning saved gifts for source_ref=%s slug=%s title=%s err=%s',
                exact_msg_id, source_ref, exact_slug, gift_name, exc,
            )
            stargift = None

    if stargift is None:
        stargift, resolved_msg_id, source_kind = await _find_saved_gift_input(
            client,
            saved_msg_id=exact_msg_id,
            saved_id=exact_saved_id,
            gift_msg_id=exact_gift_msg_id,
            gift_id=exact_gift_id,
            gift_number=exact_gift_number,
            gift_slug=exact_slug,
            gift_name=gift_name,
            require_exact=bool(exact_msg_id or exact_saved_id or exact_gift_msg_id or exact_gift_id or exact_gift_number),
        )
        if stargift is not None:
            details = await client(functions.payments.GetSavedStarGiftRequest(stargift=[stargift]))
            gifts = getattr(details, 'gifts', None) or []
            saved = gifts[0] if gifts else None

    if stargift is None or saved is None:
        return False, f'exact_saved_gift_not_found source_ref={source_ref} slug={exact_slug} gift_name={gift_name} exact_msg_id={exact_msg_id} exact_saved_id={exact_saved_id} exact_gift_msg_id={exact_gift_msg_id} exact_gift_id={exact_gift_id} exact_gift_number={exact_gift_number}', 0, ''

    transfer_stars = _safe_int(getattr(saved, 'transfer_stars', None), 0) if saved else 0

    if transfer_stars > 0:
        invoice = types.InputInvoiceStarGiftTransfer(stargift=stargift, to_id=target)
        form = await client(functions.payments.GetPaymentFormRequest(invoice=invoice, theme_params=None))
        form_id = getattr(form, 'form_id', None)
        if form_id is None:
            return False, 'payment_form_not_created', transfer_stars, source_kind
        await client(functions.payments.SendStarsFormRequest(form_id=form_id, invoice=invoice))
    else:
        await client(functions.payments.TransferStarGiftRequest(stargift=stargift, to_id=target))

    if not source_kind:
        source_kind = f'msg_id:{resolved_msg_id}' if resolved_msg_id else 'exact_saved_gift'
    return True, '', transfer_stars, source_kind


async def _refresh_existing_inventory_prices(client: TelegramClient) -> None:
    """РћРґРЅРѕСЂР°Р·РѕРІРѕ РѕР±РЅРѕРІР»СЏРµС‚ РєСЌС€ С†РµРЅ РґР»СЏ СѓР¶Рµ СЃСѓС‰РµСЃС‚РІСѓСЋС‰РёС… РїРѕРґР°СЂРєРѕРІ РІ inventory."""
    try:
        with connect() as conn:
            rows = conn.execute(
                """
                SELECT gift_name, gift_code
                FROM gift_inventory
                WHERE qty > 0
                GROUP BY gift_name, gift_code
                ORDER BY MAX(updated_at) DESC
                """
            ).fetchall()
    except Exception:
        logger.exception('Failed to read inventory for price refresh')
        return

    refreshed = 0
    for row in rows:
        try:
            title = str((row['gift_name'] if row else '') or '').strip()
            gift_code = str((row['gift_code'] if row else '') or '').strip()
            if not title and not gift_code:
                continue
            fragment_slug = split_gift_slug(gift_code)[0] or slugify_gift_name(title)
            dummy_gift = SimpleNamespace(id=None, gift_id=None)
            telegram_floor_value, telegram_floor_source = await _fetch_telegram_floor_price(client, dummy_gift, title, fragment_slug)
            if telegram_floor_value > 0:
                upsert_gift_price_cache(
                    fragment_slug or title.lower(),
                    title,
                    stars_value=telegram_floor_value,
                    ton_value=round(telegram_floor_value / float(STARS_PER_TON or 0), 6) if float(STARS_PER_TON or 0) else 0.0,
                    source=telegram_floor_source or 'telegram_api_floor',
                    fragment_slug=fragment_slug,
                    fragment_url='',
                    raw_payload=json.dumps({'fallback': 'telegram_api_floor_backfill'}, ensure_ascii=False),
                )
                refreshed += 1
        except Exception:
            logger.exception('Failed to refresh inventory price for %r', dict(row) if row else None)

    if refreshed:
        logger.info('Inventory price cache refreshed for %s gift types', refreshed)


async def _gift_withdraw_worker(client: TelegramClient) -> None:
    while True:
        try:
            queue = get_pending_gift_withdrawals(limit=5)
            for item in queue:
                request_id = int(item.get('id') or 0)
                if not request_id:
                    continue
                if not set_gift_withdrawal_processing(request_id):
                    continue

                requested_qty = max(1, int(item.get('qty') or 1))
                completed_qty = 0
                total_transfer_stars = 0

                try:
                    while completed_qty < requested_qty:
                        requested_gift_slug = str(item.get('source_fragment_slug') or item.get('gift_code') or '')
                        if completed_qty > 0:
                            # For batch qty>1 we should not keep exact-number lock on subsequent steps.
                            requested_gift_slug = split_gift_slug(requested_gift_slug)[0] or requested_gift_slug
                        ok, error, transfer_stars, source_kind = await _transfer_collectible_gift(
                            client,
                            requested_gift_slug,
                            int(item.get('user_id') or 0),
                            saved_msg_id=_extract_payload_msg_id(item.get('source_payload')),
                            source_payload=item.get('source_payload'),
                            gift_name=str(item.get('source_gift_name') or item.get('gift_name') or ''),
                            source_ref=str(item.get('source_ref') or ''),
                        )
                        if not ok:
                            fail_gift_withdrawal(request_id, error or 'transfer_failed')
                            logger.warning(
                                'Gift withdraw failed: request_id=%s error=%s source_ref=%s completed_qty=%s requested_qty=%s',
                                request_id,
                                error,
                                item.get('source_ref'),
                                completed_qty,
                                requested_qty,
                            )
                            break

                        total_transfer_stars += int(transfer_stars or 0)
                        progress = complete_gift_withdrawal_step(
                            request_id,
                            target_peer=str(item.get('user_id') or ''),
                            transfer_stars=int(transfer_stars or 0),
                            tx_hash=str(item.get('source_ref') or item.get('gift_code') or ''),
                            note=f'auto_transfer;fee_charged={int(item.get("fee_stars") or GIFT_WITHDRAW_FEE_STARS or 30)};source_kind={source_kind};sent_steps={completed_qty + 1}/{requested_qty}',
                            step_qty=1,
                        )
                        if not progress:
                            fail_gift_withdrawal(request_id, 'withdraw_progress_update_failed')
                            logger.warning(
                                'Gift withdraw progress update failed: request_id=%s source_ref=%s completed_qty=%s requested_qty=%s',
                                request_id,
                                item.get('source_ref'),
                                completed_qty,
                                requested_qty,
                            )
                            break

                        completed_qty += int(progress.get('applied_qty') or 1)
                        if str(progress.get('status') or '') == 'done':
                            break

                    if completed_qty >= requested_qty:
                        _notify_bot_user(
                            int(item.get('user_id') or 0),
                            f"🎁 Подарок <b>{str(item.get('gift_name') or item.get('gift_code') or '')}</b> успешно отправлен автоматически.",
                        )
                        logger.info(
                            'Gift withdraw completed: request_id=%s gift_code=%s user_id=%s transfer_stars=%s qty=%s',
                            request_id,
                            item.get('gift_code'),
                            item.get('user_id'),
                            total_transfer_stars,
                            requested_qty,
                        )
                except BadRequestError as exc:
                    error_text = str(exc)
                    wait_seconds = _parse_retry_after_seconds(error_text)
                    if wait_seconds > 0:
                        mark_gift_withdrawal_waiting(
                            request_id,
                            wait_seconds=wait_seconds,
                            error=error_text,
                            note=f'waiting_transfer;retry_after_seconds={wait_seconds}',
                        )
                        _notify_bot_user(
                            int(item.get('user_id') or 0),
                            f"⏳ Telegram временно не даёт перевести подарок <b>{str(item.get('gift_name') or item.get('gift_code') or '')}</b>. Бот попробует снова автоматически через {_format_retry_after_text(wait_seconds) or str(wait_seconds) + 'с'}.",
                        )
                        logger.warning(
                            'Gift withdraw delayed: request_id=%s retry_after_seconds=%s error=%s completed_qty=%s requested_qty=%s',
                            request_id,
                            wait_seconds,
                            error_text,
                            completed_qty,
                            requested_qty,
                        )
                    else:
                        fail_gift_withdrawal(request_id, error_text)
                        _notify_bot_user(
                            int(item.get('user_id') or 0),
                            f"❌ Не удалось вывести подарок <b>{str(item.get('gift_name') or item.get('gift_code') or '')}</b>. Комиссия за оставшиеся попытки возвращена на баланс.",
                        )
                        logger.exception(
                            'Gift withdraw bad request: request_id=%s completed_qty=%s requested_qty=%s',
                            request_id,
                            completed_qty,
                            requested_qty,
                        )
                except Exception as exc:
                    error_text = str(exc)
                    wait_seconds = _parse_retry_after_seconds(error_text)
                    if wait_seconds > 0:
                        mark_gift_withdrawal_waiting(
                            request_id,
                            wait_seconds=wait_seconds,
                            error=error_text,
                            note=f'waiting_transfer;retry_after_seconds={wait_seconds}',
                        )
                        _notify_bot_user(
                            int(item.get('user_id') or 0),
                            f"⏳ Telegram временно не даёт перевести подарок <b>{str(item.get('gift_name') or item.get('gift_code') or '')}</b>. Бот попробует снова автоматически через {_format_retry_after_text(wait_seconds) or str(wait_seconds) + 'с'}.",
                        )
                        logger.warning(
                            'Gift withdraw delayed by exception: request_id=%s retry_after_seconds=%s error=%s completed_qty=%s requested_qty=%s',
                            request_id,
                            wait_seconds,
                            error_text,
                            completed_qty,
                            requested_qty,
                        )
                    else:
                        fail_gift_withdrawal(request_id, error_text)
                        _notify_bot_user(
                            int(item.get('user_id') or 0),
                            f"❌ Не удалось вывести подарок <b>{str(item.get('gift_name') or item.get('gift_code') or '')}</b>. Комиссия за оставшиеся попытки возвращена на баланс.",
                        )
                        logger.exception(
                            'Gift withdraw exception: request_id=%s completed_qty=%s requested_qty=%s',
                            request_id,
                            completed_qty,
                            requested_qty,
                        )
        except Exception:
            logger.exception('Gift withdraw worker loop error')

        await asyncio.sleep(6)
async def main():
    if not AUTO_GIFT_SYNC_ENABLED:
        logger.info("AUTO_GIFT_SYNC_ENABLED=0, listener disabled")
        return

    if not TG_API_ID or not TG_API_HASH:
        raise RuntimeError("РЈРєР°Р¶Рё TG_API_ID Рё TG_API_HASH РІ .env")

    init()

    _telethon_proxy = build_telethon_proxy()
    listener_session_name = _prepare_listener_session_name(TG_SESSION_NAME)
    client = TelegramClient(
        listener_session_name,
        TG_API_ID,
        TG_API_HASH,
        sequential_updates=True,
        proxy=_telethon_proxy,
    )

    await ensure_authorized(client)

    me = await client.get_me()
    global LISTENER_SELF_ID
    LISTENER_SELF_ID = int(getattr(me, "id", 0) or 0)
    logger.info("Gift listener started as @%s (%s)", getattr(me, "username", None), getattr(me, "id", None))
    logger.info("Bank username from .env: %s", GIFT_BANK_USERNAME)

    if not _session_exists(TG_SESSION_NAME):
        logger.warning("Session file still not found on disk for %s", TG_SESSION_NAME)

    async def _handle_possible_gift_event(source: str, event_like: Any, message: Any) -> bool:
        handled = await _process_gift_event(client, event_like, message)
        if AUTO_GIFT_DEBUG:
            action = _extract_gift_action_from_message(message)
            if action:
                logger.info(
                    "Gift-like message via %s: msg_id=%s action_type=%s",
                    source,
                    getattr(message, "id", None),
                    type(action).__name__,
                )
            if handled:
                logger.info("Gift event handled via %s", source)
        return handled

    @client.on(events.NewMessage(incoming=True))
    async def on_new_message(event):
        await _handle_possible_gift_event("NewMessage", event, event.message)

    @client.on(events.MessageEdited(incoming=True))
    async def on_message_edited(event):
        await _handle_possible_gift_event("MessageEdited", event, event.message)

    await _refresh_existing_inventory_prices(client)
    withdraw_task = asyncio.create_task(_gift_withdraw_worker(client))

    @client.on(events.Raw())
    async def on_raw(update):
        text = repr(update)
        if AUTO_GIFT_DEBUG and ("Gift" in text or "gift" in text or "StarGift" in text):
            logger.info("RAW gift-like update: %s", text[:4000])

        try:
            message = getattr(update, "message", None)
            if message:
                await _handle_possible_gift_event("Raw.message", update, message)
                return

            nested_message = getattr(getattr(update, "original_update", None), "message", None)
            if nested_message is not None:
                await _handle_possible_gift_event("Raw.original_update.message", update, nested_message)
        except Exception as e:
            logger.exception("RAW handler error: %s", e)

    try:
        await client.run_until_disconnected()
    finally:
        try:
            if 'withdraw_task' in locals() and withdraw_task:
                withdraw_task.cancel()
                try:
                    await withdraw_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(main())

