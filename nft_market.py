import json
import logging
import re
import time
from html import unescape
from urllib.parse import quote_plus

import requests

from config import (
    FRAGMENT_PRICE_TIMEOUT_SECONDS,
    GIFT_INVENTORY_EXACT_PRICE_ENABLED,
    GIFT_INVENTORY_PRICE_MULTIPLIER,
    NFT_MARKET_FRAGMENT_FALLBACK_ENABLED,
    NFT_MARKET_GETGEMS_ENABLED,
    NFT_MARKET_METADATA_TTL_SECONDS,
    NFT_MARKET_PRICE_TTL_SECONDS,
    NFT_MARKET_TIMEOUT_SECONDS,
    STARS_PER_TON,
    get_stars_per_ton,
)
from database_gift_sync import get_gift_price_cache, upsert_gift_price_cache
from fragment_prices import fetch_fragment_exact_price, fetch_fragment_price, slugify_gift_name, split_gift_slug


logger = logging.getLogger("nft-market")

REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    "Accept-Language": "ru,en-US;q=0.9,en;q=0.8",
}

_META_CACHE = {}


def safe_int_value(value, default=0):
    try:
        if value is None:
            return int(default)
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float)):
            return int(value)
        text = str(value).strip().replace(",", ".")
        if not text:
            return int(default)
        return int(float(text))
    except Exception:
        return int(default)


def gift_proxy_slug(value):
    value = str(value or "").strip().lower()
    return re.sub(r"[^a-z0-9]+", "", value)[:120]


def build_proxy_image_url(gift_code="", gift_name=""):
    raw_slug = gift_proxy_slug(gift_code or gift_name)
    raw_name = str(gift_name or gift_code or "").strip()
    if not raw_slug:
        return ""
    return f"/gift_image_proxy?slug={raw_slug}&name={quote_plus(raw_name)}"


def extract_payload_dict(raw_payload):
    try:
        if isinstance(raw_payload, str) and raw_payload.strip():
            payload = json.loads(raw_payload)
        elif isinstance(raw_payload, dict):
            payload = raw_payload
        else:
            payload = {}
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def extract_nft_page_url(raw_payload):
    return str(extract_payload_dict(raw_payload).get("nft_url") or "").strip()


def extract_preview_local_url(raw_payload):
    return str(extract_payload_dict(raw_payload).get("preview_local_url") or "").strip()


def extract_payload_gift_number(raw_payload):
    try:
        return int(extract_payload_dict(raw_payload).get("gift_number") or 0)
    except Exception:
        return 0


def extract_getgems_url(raw_payload):
    payload = extract_payload_dict(raw_payload)
    for key in ("getgems_url", "market_url", "item_url"):
        value = str(payload.get(key) or "").strip()
        if "getgems.io" in value:
            return value
    return ""


def extract_image_from_raw_payload(raw_payload):
    payload = extract_payload_dict(raw_payload)
    for key in ("gift_image_url", "image_url", "exact_image_url", "preview_local_url"):
        value = str(payload.get(key) or "").strip()
        if value:
            return value
    return ""


def _is_low_confidence_gift_image_url(value):
    url = str(value or "").strip().lower()
    if not url:
        return True
    return (
        "/gift_image_proxy?" in url
        or "telegram.org/img/t_logo" in url
        or "t.me/i/userpic/320/telegram" in url
        or url.endswith("/telegram.jpg")
    )


def gift_inventory_display_parts(gift_code: str = "", gift_name: str = "") -> tuple[str, int]:
    raw_code = str(gift_code or "").strip()
    raw_name = str(gift_name or "").strip()
    _, collectible_no = split_gift_slug(raw_code)
    number = int(collectible_no) if str(collectible_no or "").isdigit() else 0
    display_name = raw_name
    if number > 0 and raw_name and not re.search(rf"(?:#|№)\s*{number}\b", raw_name):
        display_name = f"{raw_name} #{number}"
    return display_name or raw_name or raw_code, number


def _title_case_slug(value: str) -> str:
    parts = re.split(r"[^a-zA-Z0-9]+", str(value or "").strip())
    return "".join(part[:1].upper() + part[1:] for part in parts if part)


def guess_nft_pages(slug: str = "", gift_name: str = "") -> list[str]:
    raw_slug = gift_proxy_slug(slug)
    base_slug, collectible_no = split_gift_slug(raw_slug)
    if not base_slug:
        base_slug = slugify_gift_name(gift_name)
    if not collectible_no:
        match = re.search(r"(\d+)$", raw_slug)
        collectible_no = match.group(1) if match else ""

    prefixes = []
    for prefix in [
        _title_case_slug(gift_name),
        _title_case_slug(base_slug),
        base_slug,
        slugify_gift_name(gift_name),
    ]:
        prefix = str(prefix or "").strip()
        if prefix and prefix not in prefixes:
            prefixes.append(prefix)

    urls = []
    numbers = [collectible_no] if collectible_no else ["1"]
    for number in numbers:
        for prefix in prefixes:
            urls.append(f"https://t.me/nft/{prefix}-{number}")
    return list(dict.fromkeys(urls))


def _extract_meta_content(html_text: str, prop: str) -> str:
    patterns = [
        rf'<meta[^>]+property=["\']{re.escape(prop)}["\'][^>]+content=["\']([^"\']+)',
        rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']{re.escape(prop)}["\']',
        rf'<meta[^>]+name=["\']{re.escape(prop)}["\'][^>]+content=["\']([^"\']+)',
        rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']{re.escape(prop)}["\']',
    ]
    for pattern in patterns:
        match = re.search(pattern, html_text, re.I)
        if match:
            return unescape(match.group(1)).strip()
    return ""


def _fetch_text(url: str, timeout: float | None = None) -> str:
    response = requests.get(
        url,
        headers=REQUEST_HEADERS,
        timeout=float(timeout or NFT_MARKET_TIMEOUT_SECONDS or FRAGMENT_PRICE_TIMEOUT_SECONDS or 8),
        allow_redirects=True,
    )
    response.raise_for_status()
    return response.text or ""


def _fetch_telegram_nft_meta(page_url: str) -> dict:
    page_url = str(page_url or "").strip()
    if not page_url:
        return {}

    now = int(time.time())
    cached = _META_CACHE.get(page_url)
    if cached and (now - int(cached.get("ts") or 0)) < max(300, int(NFT_MARKET_METADATA_TTL_SECONDS or 43200)):
        return dict(cached.get("meta") or {})

    result = {}
    try:
        html_text = _fetch_text(page_url)
        text_plain = re.sub(r"<[^>]+>", " ", html_text)
        text_plain = unescape(re.sub(r"\s+", " ", text_plain)).strip()

        def _clean_attr(value: str) -> str:
            value = unescape(str(value or "")).strip()
            value = re.sub(r"\s+", " ", value)
            value = re.sub(r"^(Model|Backdrop|Symbol)\s*[:\-]?\s*", "", value, flags=re.I)
            value = re.sub(r"\s*(Quantity|This NFT|Don.t have Telegram).*$", "", value, flags=re.I)
            return value.strip(" :-")

        def _attr(name: str) -> str:
            patterns = [
                rf"{name}\s*[:\-]\s*([^<\n\r]+)",
                rf"{name}\s+([^<\n\r]+?)(?:\s+\d+(?:[.,]\d+)?%|\s+Quantity|\s+This NFT|\s+Don.t have Telegram|$)",
                rf'"{name.lower()}"\s*:\s*"([^"]+)"',
                rf"'{name.lower()}'\s*:\s*'([^']+)'",
            ]
            for pattern in patterns:
                match = re.search(pattern, html_text, re.I | re.S) or re.search(pattern, text_plain, re.I | re.S)
                if match:
                    value = _clean_attr(match.group(1))
                    if value:
                        return value
            return ""

        result = {
            "model": _attr("Model"),
            "backdrop": _attr("Backdrop"),
            "symbol": _attr("Symbol"),
            "image_url": _extract_meta_content(html_text, "og:image") or _extract_meta_content(html_text, "twitter:image"),
        }
    except Exception as exc:
        logger.debug("Telegram NFT metadata fetch failed for %s: %s", page_url, exc)
        result = {}

    _META_CACHE[page_url] = {"ts": now, "meta": dict(result)}
    return result


def _extract_getgems_prices(html_text: str) -> tuple[float, str]:
    candidates = []
    patterns = [
        r'"priceCurrency":"TON","price":"([0-9]+(?:\.[0-9]+)?)"',
        r'"currency":"TON","price":"([0-9]+(?:\.[0-9]+)?)"',
        r'"currency":"TON","fullPrice":"([0-9]+(?:\.[0-9]+)?)"',
        r'"fullPrice":"([0-9]+(?:\.[0-9]+)?)"',
        r'([0-9]+(?:\.[0-9]+)?)\s*TON',
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, html_text, re.I):
            raw = str(match.group(1) or "").replace(",", ".").strip()
            try:
                value = float(raw)
            except Exception:
                continue
            if value > 0:
                candidates.append(value)
    if not candidates:
        return 0.0, ""
    return round(min(candidates), 6), "getgems_page"


def _fetch_getgems_page_meta(getgems_url: str) -> dict:
    getgems_url = str(getgems_url or "").strip()
    if not getgems_url or not bool(NFT_MARKET_GETGEMS_ENABLED):
        return {}
    try:
        html_text = _fetch_text(getgems_url)
    except Exception as exc:
        logger.debug("Getgems page fetch failed for %s: %s", getgems_url, exc)
        return {}

    image_url = _extract_meta_content(html_text, "og:image") or _extract_meta_content(html_text, "twitter:image")
    ton_value, source = _extract_getgems_prices(html_text)
    return {
        "image_url": str(image_url or "").strip(),
        "ton_value": round(float(ton_value or 0.0), 6),
        "source": source,
    }


def _cache_record_payload(cached: dict | None) -> dict:
    return extract_payload_dict((cached or {}).get("raw_payload"))


def _cache_price_is_fresh(payload: dict, now_ts: int) -> bool:
    return (now_ts - safe_int_value(payload.get("price_updated_at"), 0)) < max(15, int(NFT_MARKET_PRICE_TTL_SECONDS or 45))


def _cache_meta_is_fresh(payload: dict, now_ts: int) -> bool:
    return (now_ts - safe_int_value(payload.get("metadata_updated_at"), 0)) < max(3600, int(NFT_MARKET_METADATA_TTL_SECONDS or 43200))


def _inventory_price_multiplier() -> float:
    try:
        value = float(GIFT_INVENTORY_PRICE_MULTIPLIER or 1.0)
    except Exception:
        value = 1.0
    return max(0.0, value)


def _apply_inventory_discount(stars_value: int) -> int:
    stars_value = max(0, int(stars_value or 0))
    if stars_value <= 0:
        return 0
    return max(1, int(stars_value * _inventory_price_multiplier()))


def _ton_to_stars(amount_ton: float, stars_per_ton: float) -> int:
    ton = max(0.0, float(amount_ton or 0.0))
    rate = max(0.0, float(stars_per_ton or 0.0))
    if ton <= 0 or rate <= 0:
        return 0
    return max(1, int(round(ton * rate)))


def _build_cache_keys(gift_name: str, gift_code: str) -> list[str]:
    keys = []
    base_slug, _ = split_gift_slug(gift_code)
    for value in [gift_code, base_slug, gift_name, slugify_gift_name(gift_name)]:
        key = gift_proxy_slug(value)
        if key and key not in keys:
            keys.append(key)
    return keys


def _upsert_cache_snapshot(cache_keys, *, gift_name, ton_value, stars_value, source, fragment_slug, fragment_url, payload):
    raw_payload = json.dumps(payload, ensure_ascii=False)
    for key in list(cache_keys or []):
        upsert_gift_price_cache(
            key,
            gift_name,
            stars_value=stars_value,
            ton_value=ton_value,
            source=source,
            fragment_slug=fragment_slug,
            fragment_url=fragment_url,
            raw_payload=raw_payload,
        )


def _pick_cached_record(cache_keys: list[str]) -> tuple[dict, dict]:
    for key in cache_keys:
        cached = get_gift_price_cache(key) or {}
        if cached:
            return cached, _cache_record_payload(cached)
    return {}, {}


def _resolve_market_snapshot(item: dict, *, stars_per_ton: float, force_refresh: bool = False, include_discount: bool = True, allow_network: bool = True) -> dict:
    now_ts = int(time.time())
    gift_name = str(item.get("gift_name") or "").strip()
    gift_code = str(item.get("gift_code") or "").strip()
    display_name, gift_number = gift_inventory_display_parts(gift_code, gift_name)
    stored_stars_value = max(0, safe_int_value(item.get("stars_value"), 0))
    preview_local_url = extract_preview_local_url(item.get("event_payload_raw")) or str(item.get("preview_local_url") or "").strip()
    item_image_url = (
        str(item.get("gift_image_url") or "").strip()
        or str(item.get("image_url") or "").strip()
        or str(item.get("exact_image_url") or "").strip()
        or extract_image_from_raw_payload(item.get("event_payload_raw"))
    )
    if _is_low_confidence_gift_image_url(item_image_url):
        item_image_url = ""
    payload_number = extract_payload_gift_number(item.get("event_payload_raw"))
    cache_keys = _build_cache_keys(gift_name, gift_code)
    fragment_slug = cache_keys[0] if cache_keys else gift_proxy_slug(gift_name or gift_code)
    cached_row, cached_payload = _pick_cached_record(cache_keys)
    price_updated_at = safe_int_value((cached_payload or {}).get("price_updated_at"), safe_int_value((cached_row or {}).get("updated_at"), 0))

    page_candidates = guess_nft_pages(gift_code, gift_name) or [""]
    if payload_number > 0:
        base_slug, _ = split_gift_slug(gift_code)
        exact_code = f"{base_slug}-{payload_number}" if base_slug else gift_code
        page_candidates = (guess_nft_pages(exact_code, gift_name) or []) + page_candidates
    nft_page_url = extract_nft_page_url((cached_payload or {})) or extract_nft_page_url(item.get("event_payload_raw")) or next((url for url in page_candidates if url), "")
    getgems_url = extract_getgems_url(cached_payload) or extract_getgems_url(item.get("event_payload_raw"))

    meta = {}
    if cached_payload and _cache_meta_is_fresh(cached_payload, now_ts) and not force_refresh:
        meta = {
            "image_url": str(cached_payload.get("image_url") or "").strip(),
            "model": str(cached_payload.get("model") or "").strip(),
            "backdrop": str(cached_payload.get("backdrop") or "").strip(),
            "symbol": str(cached_payload.get("symbol") or "").strip(),
        }
    elif allow_network:
        meta = _fetch_telegram_nft_meta(nft_page_url) if nft_page_url else {}
        if not meta.get("image_url") and getgems_url:
            getgems_meta = _fetch_getgems_page_meta(getgems_url)
            if getgems_meta.get("image_url"):
                meta["image_url"] = str(getgems_meta.get("image_url") or "").strip()

    ton_value = 0.0
    price_source = "cache_pending"
    fragment_url = str((cached_row or {}).get("fragment_url") or "")
    exact_found = False

    if cached_payload and _cache_price_is_fresh(cached_payload, now_ts) and not force_refresh:
        ton_value = round(float(cached_payload.get("price_ton") or (cached_row or {}).get("ton_value") or 0.0), 6)
        price_source = str(cached_payload.get("price_source") or (cached_row or {}).get("source") or "cache")
    else:
        if allow_network and getgems_url:
            getgems_meta = _fetch_getgems_page_meta(getgems_url)
            if float(getgems_meta.get("ton_value") or 0.0) > 0:
                ton_value = round(float(getgems_meta.get("ton_value") or 0.0), 6)
                price_source = str(getgems_meta.get("source") or "getgems_page")
                exact_found = True

        if ton_value <= 0:
            cached_ton = float((cached_row or {}).get("ton_value") or 0.0)
            cached_source = str((cached_row or {}).get("source") or "")
            if cached_ton > 0:
                ton_value = round(cached_ton, 6)
                price_source = cached_source or "cache"

        if ton_value <= 0 and allow_network and bool(NFT_MARKET_FRAGMENT_FALLBACK_ENABLED):
            try:
                if bool(GIFT_INVENTORY_EXACT_PRICE_ENABLED) and str(meta.get("model") or "").strip():
                    exact_price = fetch_fragment_exact_price(
                        gift_name,
                        fragment_slug=fragment_slug,
                        model=str(meta.get("model") or ""),
                        backdrop=str(meta.get("backdrop") or ""),
                        symbol=str(meta.get("symbol") or ""),
                        stars_per_ton=0.0,
                    )
                    exact_ton = float((exact_price or {}).get("ton_value") or 0.0)
                    if exact_ton > 0:
                        ton_value = round(exact_ton, 6)
                        price_source = str((exact_price or {}).get("source") or "fragment_exact_model")
                        fragment_url = str((exact_price or {}).get("fragment_url") or fragment_url or "")
                        exact_found = True
            except Exception as exc:
                logger.debug("Fragment exact fallback failed for %s: %s", gift_code or gift_name, exc)

            if ton_value <= 0:
                try:
                    floor_price = fetch_fragment_price(
                        gift_name or fragment_slug,
                        fragment_slug=fragment_slug,
                        stars_per_ton=0.0,
                    )
                    floor_ton = float((floor_price or {}).get("ton_value") or 0.0)
                    if floor_ton > 0:
                        ton_value = round(floor_ton, 6)
                        price_source = str((floor_price or {}).get("source") or "fragment_floor_fallback")
                        fragment_url = str((floor_price or {}).get("fragment_url") or fragment_url or "")
                except Exception as exc:
                    logger.debug("Fragment floor fallback failed for %s: %s", gift_code or gift_name, exc)

    market_ton_value = round(max(0.0, float(ton_value or 0.0)), 6)
    market_stars_value = _ton_to_stars(market_ton_value, stars_per_ton)
    discounted_ton = round(market_ton_value * _inventory_price_multiplier(), 6) if include_discount else market_ton_value
    discounted_stars = _apply_inventory_discount(market_stars_value) if include_discount else market_stars_value
    proxy_image_url = ""
    if gift_code or gift_name:
        proxy_image_url = f"/gift_image_proxy?slug={gift_proxy_slug(fragment_slug or gift_code)}&name={quote_plus(gift_name)}"
    meta_image_url = str(meta.get("image_url") or "").strip()
    cached_image_url = extract_image_from_raw_payload(cached_payload)
    preview_image_url = preview_local_url if not _is_low_confidence_gift_image_url(preview_local_url) else ""
    image_url = (
        meta_image_url
        or cached_image_url
        or item_image_url
        or preview_image_url
        or proxy_image_url
    )

    cache_payload = dict(cached_payload or {})
    cache_payload.update({
        "nft_url": nft_page_url,
        "getgems_url": getgems_url,
        "image_url": str(meta.get("image_url") or image_url or "").strip(),
        "model": str(meta.get("model") or "").strip(),
        "backdrop": str(meta.get("backdrop") or "").strip(),
        "symbol": str(meta.get("symbol") or "").strip(),
        "metadata_updated_at": now_ts if meta else safe_int_value(cache_payload.get("metadata_updated_at"), 0),
        "price_ton": market_ton_value,
        "price_source": price_source,
        "price_updated_at": now_ts if market_ton_value > 0 else price_updated_at,
        "preview_local_url": preview_local_url,
        "gift_number": gift_number,
    })

    _upsert_cache_snapshot(
        cache_keys,
        gift_name=gift_name or display_name or fragment_slug,
        ton_value=market_ton_value,
        stars_value=market_stars_value,
        source=price_source,
        fragment_slug=fragment_slug,
        fragment_url=fragment_url,
        payload=cache_payload,
    )

    result = dict(item)
    result["gift_number"] = gift_number
    result["display_name"] = display_name
    result["stored_stars_value"] = stored_stars_value
    result["market_stars_value"] = market_stars_value
    result["market_ton_value"] = market_ton_value
    result["stars_value"] = discounted_stars
    result["ton_value"] = discounted_ton
    result["fragment_slug"] = fragment_slug
    result["fragment_url"] = fragment_url
    result["gift_image_url"] = image_url
    result["image_url"] = image_url
    result["preview_local_url"] = preview_local_url or str(item.get("preview_local_url") or "")
    result["exact_image_url"] = str(meta.get("image_url") or "").strip()
    result["nft_page_url"] = nft_page_url
    result["nft_model"] = str(meta.get("model") or "")
    result["nft_backdrop"] = str(meta.get("backdrop") or "")
    result["nft_symbol"] = str(meta.get("symbol") or "")
    result["exact_price_found"] = bool(exact_found)
    result["price_source"] = price_source
    result["price_updated_at"] = safe_int_value(cache_payload.get("price_updated_at"), price_updated_at)
    return result


def hydrate_inventory_items(items, *, stars_per_ton: float | None = None, force_refresh: bool = False, include_discount: bool = True, allow_network: bool = True):
    if stars_per_ton is None:
        try:
            stars_per_ton = float(get_stars_per_ton() or STARS_PER_TON or 0.0)
        except Exception:
            stars_per_ton = float(STARS_PER_TON or 0.0)
    stars_per_ton = max(0.0, float(stars_per_ton or 0.0))
    return [
        _resolve_market_snapshot(
            dict(raw_item or {}),
            stars_per_ton=stars_per_ton,
            force_refresh=force_refresh,
            include_discount=include_discount,
            allow_network=allow_network,
        )
        for raw_item in list(items or [])
    ]


def resolve_market_price(gift_name: str = "", fragment_slug: str = "", *, force_refresh: bool = False, allow_network: bool = True) -> dict:
    items = hydrate_inventory_items(
        [{
            "gift_name": str(gift_name or fragment_slug or "").strip(),
            "gift_code": str(fragment_slug or gift_name or "").strip(),
            "qty": 1,
            "stars_value": 0,
        }],
        force_refresh=force_refresh,
        include_discount=False,
        allow_network=allow_network,
    )
    item = items[0] if items else {}
    return {
        "gift_key": gift_proxy_slug(fragment_slug or gift_name),
        "gift_name": str(item.get("gift_name") or gift_name or ""),
        "fragment_slug": str(item.get("fragment_slug") or fragment_slug or ""),
        "fragment_url": str(item.get("fragment_url") or ""),
        "stars_value": int(item.get("market_stars_value") or 0),
        "ton_value": float(item.get("market_ton_value") or item.get("ton_value") or 0.0),
        "source": str(item.get("price_source") or "unknown"),
        "raw_payload": json.dumps({
            "image_url": str(item.get("gift_image_url") or ""),
            "nft_url": str(item.get("nft_page_url") or ""),
            "getgems_url": extract_getgems_url(item),
            "model": str(item.get("nft_model") or ""),
            "backdrop": str(item.get("nft_backdrop") or ""),
            "symbol": str(item.get("nft_symbol") or ""),
        }, ensure_ascii=False),
        "updated_at": int(item.get("price_updated_at") or time.time()),
    }
