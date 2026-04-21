# -*- coding: utf-8 -*-
import json
import math
import re
import time
from typing import Optional, Tuple

import requests

from config import FRAGMENT_PRICE_TIMEOUT_SECONDS, FRAGMENT_PRICE_TTL_SECONDS


def get_gift_price_cache(gift_key):
    from database import get_gift_price_cache as _get_gift_price_cache
    return _get_gift_price_cache(gift_key)


def upsert_gift_price_cache(*args, **kwargs):
    from database import upsert_gift_price_cache as _upsert_gift_price_cache
    return _upsert_gift_price_cache(*args, **kwargs)

FRAGMENT_BASE = "https://fragment.com"
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    "Accept-Language": "ru,en-US;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


def slugify_gift_name(name: str) -> str:
    value = str(name or "").strip().lower().replace("’", "'")
    value = re.sub(r"['`]+", "", value)
    value = re.sub(r"[^a-z0-9]+", "", value)
    return value


def _gift_cache_key(gift_name: str, fragment_slug: str = "") -> str:
    return (fragment_slug or slugify_gift_name(gift_name) or str(gift_name or "").strip().lower())[:120]


def build_fragment_slug_candidates(gift_name: str = "", fragment_slug: str = "") -> list[str]:
    raw_slug = str(fragment_slug or '').strip().lower()
    title = str(gift_name or '').strip().lower()
    title_slug = slugify_gift_name(title)

    candidates: list[str] = []
    seen: set[str] = set()

    def _add(value: str):
        value = str(value or '').strip().lower()
        if not value:
            return
        value = split_gift_slug(value)[0] or value
        if value and value not in seen:
            seen.add(value)
            candidates.append(value)

    for value in [raw_slug, title_slug, title]:
        _add(value)

    words = re.findall(r"[a-z0-9]+", title)
    if words:
        compact_words = [re.sub(r"[^a-z0-9]+", "", w) for w in words if re.sub(r"[^a-z0-9]+", "", w)]
        for value in compact_words:
            _add(value)
        if len(compact_words) >= 2:
            _add(''.join(compact_words[-2:]))
            _add(''.join(compact_words[:2]))
        # На Fragment у части коллекций slug совпадает с главным существительным,
        # а в Telegram title содержит префикс/эпитет (например Instant Ramen -> ramen).
        _add(compact_words[-1])
        _add(compact_words[0])

    return candidates


def split_gift_slug(value: str) -> tuple[str, str]:
    value = str(value or "").strip().lower()
    compact = re.sub(r"[^a-z0-9]+", "", value)
    if not compact:
        return "", ""
    m = re.match(r"^([a-z]+)(\d+)$", compact)
    if m:
        return m.group(1), m.group(2)
    return compact, ""


def _extract_first_price_ton(html: str) -> Optional[float]:
    candidates: list[float] = []
    patterns = [
        r'([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:TON|Ton|ton)',
        r'~\s*\$[0-9,]+.*?([0-9][0-9,]*(?:\.[0-9]+)?)',
    ]
    for pat in patterns:
        for m in re.finditer(pat, html, flags=re.I | re.S):
            raw = (m.group(1) or '').replace(',', '')
            try:
                value = float(raw)
            except Exception:
                continue
            if value > 0:
                candidates.append(value)
    if not candidates:
        return None
    return min(candidates)


def _extract_first_price_stars(html: str) -> Optional[int]:
    candidates: list[int] = []
    patterns = [
        r'([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:⭐|Stars|XTR)',
        r'Floor[^0-9]{0,20}([0-9][0-9,]*(?:\.[0-9]+)?)',
        r'Min(?:imum)?[^0-9]{0,20}([0-9][0-9,]*(?:\.[0-9]+)?)',
        r'Price[^0-9]{0,20}([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:⭐|Stars|XTR)?',
        r'([0-9][0-9,]*(?:\.[0-9]+)?)\s*Sold',
    ]
    for pat in patterns:
        for m in re.finditer(pat, html, flags=re.I | re.S):
            raw = (m.group(1) or '').replace(',', '')
            try:
                value = float(raw)
            except Exception:
                continue
            if value > 1:
                candidates.append(int(round(value)))
    if not candidates:
        return None
    return min(candidates)



def _extract_og_image(html: str) -> str:
    patterns = [
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
    ]
    for pat in patterns:
        m = re.search(pat, html, flags=re.I | re.S)
        if m:
            return str(m.group(1) or '').strip()
    return ''


def _extract_prices(html: str) -> Tuple[Optional[int], Optional[float], str]:
    stars_value = _extract_first_price_stars(html)
    ton_value = _extract_first_price_ton(html)
    image_url = _extract_og_image(html)

    json_match = re.search(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, flags=re.I | re.S)
    if json_match:
        payload = json_match.group(1) or ''
        try:
            data = json.loads(payload)
            offers = data.get('offers') if isinstance(data, dict) else None
            if isinstance(offers, dict):
                price = offers.get('price')
                currency = str(offers.get('priceCurrency') or '').upper()
                if price not in (None, ''):
                    if currency == 'TON' and ton_value is None:
                        ton_value = float(str(price).replace(',', '.'))
                    elif currency in ('XTR', 'STAR', 'STARS') and stars_value is None:
                        stars_value = int(round(float(str(price).replace(',', '.'))))
            if not image_url and isinstance(data, dict):
                img = data.get('image')
                if isinstance(img, list) and img:
                    image_url = str(img[0] or '').strip()
                elif isinstance(img, str):
                    image_url = img.strip()
        except Exception:
            pass

    if stars_value is None:
        for pat in [r'([0-9][0-9, ]{0,20})\s*(?:⭐|Stars|XTR)\b']:
            m = re.search(pat, html, flags=re.I | re.S)
            if not m:
                continue
            raw = re.sub(r'[^0-9.]', '', m.group(1) or '')
            if not raw:
                continue
            try:
                stars_value = int(round(float(raw)))
                if stars_value > 0:
                    break
            except Exception:
                continue

    if stars_value and stars_value <= 1:
        stars_value = None

    if stars_value and ton_value:
        approx = ton_value * 95
        if approx > 0 and stars_value > approx * 4:
            stars_value = int(round(approx))

    if image_url:
        low_img = image_url.lower()
        if 'usernames' in low_img or 'fragment' in low_img or 'tonnel' in low_img:
            image_url = ''

    return stars_value, ton_value, image_url



def _normalize_attr_token(value: str) -> str:
    value = str(value or '').strip().lower().replace("’", "'")
    value = re.sub(r"[\s_\-]+", "", value)
    value = re.sub(r"[^a-z0-9]+", "", value)
    return value


def _build_exact_cache_key(gift_name: str, fragment_slug: str = '', model: str = '', backdrop: str = '', symbol: str = '') -> str:
    base = _gift_cache_key(gift_name, fragment_slug)
    attrs = [
        _normalize_attr_token(model),
        _normalize_attr_token(backdrop),
        _normalize_attr_token(symbol),
    ]
    attrs = [value for value in attrs if value]
    if not attrs:
        return base
    return (base + '::' + ':'.join(attrs))[:120]


def _looks_like_listing_dict(node: dict) -> bool:
    if not isinstance(node, dict):
        return False
    keys = {str(key).strip().lower() for key in node.keys()}
    if {'model', 'backdrop', 'symbol'} & keys:
        return True
    if ('price' in keys or 'pricecurrency' in keys or 'auction' in keys) and ({'number', 'title', 'name'} & keys):
        return True
    return False


def _walk_listing_candidates(node, out: list[dict]) -> None:
    if isinstance(node, dict):
        if _looks_like_listing_dict(node):
            out.append(node)
        for value in node.values():
            _walk_listing_candidates(value, out)
    elif isinstance(node, list):
        for item in node:
            _walk_listing_candidates(item, out)


def _extract_json_objects(html: str) -> list[dict]:
    candidates: list[dict] = []
    for match in re.finditer(r'<script[^>]*>(.*?)</script>', html, flags=re.I | re.S):
        payload = (match.group(1) or '').strip()
        if not payload or ('{' not in payload and '[' not in payload):
            continue
        payload = payload.replace('&quot;', '"')
        for raw in [payload]:
            try:
                data = json.loads(raw)
            except Exception:
                continue
            _walk_listing_candidates(data, candidates)
    return candidates


def _coerce_listing_price(node: dict, stars_per_ton: float = 0.0) -> tuple[int, float]:
    stars_value = 0
    ton_value = 0.0
    if not isinstance(node, dict):
        return stars_value, ton_value
    currency = str(node.get('priceCurrency') or node.get('currency') or node.get('cur') or '').upper()
    raw_price = node.get('price')
    if raw_price in (None, ''):
        for key in ('amount', 'value', 'minPrice', 'askPrice', 'startingPrice'):
            if node.get(key) not in (None, ''):
                raw_price = node.get(key)
                break
    try:
        numeric = float(str(raw_price).replace(',', '.')) if raw_price not in (None, '') else 0.0
    except Exception:
        numeric = 0.0
    if numeric > 0:
        if currency == 'TON':
            ton_value = numeric
        else:
            stars_value = int(round(numeric))
    if stars_value <= 0:
        for key in ('stars', 'starsValue', 'xtr', 'xtrValue'):
            value = node.get(key)
            try:
                value = int(round(float(str(value).replace(',', '.')))) if value not in (None, '') else 0
            except Exception:
                value = 0
            if value > 0:
                stars_value = value
                break
    if ton_value <= 0:
        for key in ('ton', 'tonValue'):
            value = node.get(key)
            try:
                value = float(str(value).replace(',', '.')) if value not in (None, '') else 0.0
            except Exception:
                value = 0.0
            if value > 0:
                ton_value = value
                break
    if stars_value <= 0 and ton_value > 0 and stars_per_ton and float(stars_per_ton) > 0:
        stars_value = int(round(float(ton_value) * float(stars_per_ton)))
    if ton_value <= 0 and stars_value > 0 and stars_per_ton and float(stars_per_ton) > 0:
        ton_value = round(float(stars_value) / float(stars_per_ton), 6)
    return max(0, int(stars_value or 0)), max(0.0, float(ton_value or 0.0))


def _extract_exact_model_price_from_html(html: str, *, model: str = '', backdrop: str = '', symbol: str = '', stars_per_ton: float = 0.0) -> Optional[dict]:
    expected_model = _normalize_attr_token(model)
    expected_backdrop = _normalize_attr_token(backdrop)
    expected_symbol = _normalize_attr_token(symbol)
    if not expected_model:
        return None

    best = None
    for node in _extract_json_objects(html):
        node_model = _normalize_attr_token(node.get('model') or node.get('Model') or '')
        node_backdrop = _normalize_attr_token(node.get('backdrop') or node.get('Backdrop') or '')
        node_symbol = _normalize_attr_token(node.get('symbol') or node.get('Symbol') or '')
        if not node_model or node_model != expected_model:
            continue
        if expected_backdrop and node_backdrop and node_backdrop != expected_backdrop:
            continue
        if expected_symbol and node_symbol and node_symbol != expected_symbol:
            continue
        stars_value, ton_value = _coerce_listing_price(node, stars_per_ton)
        if stars_value <= 0 and ton_value <= 0:
            continue
        current = {
            'stars_value': stars_value,
            'ton_value': ton_value,
            'model': str(node.get('model') or node.get('Model') or model or ''),
            'backdrop': str(node.get('backdrop') or node.get('Backdrop') or backdrop or ''),
            'symbol': str(node.get('symbol') or node.get('Symbol') or symbol or ''),
            'matched_from': 'fragment_model_json',
        }
        rank = (ton_value if ton_value > 0 else float('inf'), stars_value if stars_value > 0 else 10**18)
        if best is None:
            best = (rank, current)
        elif rank < best[0]:
            best = (rank, current)
    return best[1] if best else None

def fetch_fragment_price(gift_name: str, fragment_slug: str = "", stars_per_ton: float = 0.0, force: bool = False):
    gift_name = str(gift_name or "").strip()
    cache_key = _gift_cache_key(gift_name, fragment_slug)
    now = int(time.time())
    if not force:
        cached = get_gift_price_cache(cache_key)
        if cached and (now - int(cached.get("updated_at") or 0)) < max(60, int(FRAGMENT_PRICE_TTL_SECONDS or 1800)):
            return cached

    raw_slug = str(fragment_slug or '').strip()
    base_slug, collectible_no = split_gift_slug(raw_slug or gift_name)
    title_slug = slugify_gift_name(gift_name)

    candidates = []
    seen = set()
    slug_candidates = build_fragment_slug_candidates(gift_name, fragment_slug)
    if slug_candidates:
        base_slug = slug_candidates[0]
    elif title_slug:
        base_slug = title_slug

    for slug_candidate in slug_candidates or [base_slug, title_slug, raw_slug]:
        slug_candidate = str(slug_candidate or '').strip()
        if not slug_candidate:
            continue
        page_slug = split_gift_slug(slug_candidate)[0] or slug_candidate
        # Сначала смотрим страницу, отсортированную по возрастанию цены,
        # чтобы брать именно флор подарка, а не дорогую модель/редкий экземпляр.
        for url in [f"{FRAGMENT_BASE}/gifts/{page_slug}?sort=price_asc", f"{FRAGMENT_BASE}/gifts/{page_slug}"]:
            if url not in seen:
                seen.add(url)
                candidates.append(url)

    best = None
    last_error = None
    expected_name = (gift_name or base_slug).strip().lower()

    def _candidate_rank(row: dict) -> tuple:
        ton = float((row or {}).get("ton_value") or 0.0)
        stars = int((row or {}).get("stars_value") or 0)
        # Предпочитаем минимальную TON-цену как флор коллекции.
        # Если TON нет, используем Stars.
        ton_rank = ton if ton > 0 else float("inf")
        stars_rank = stars if stars > 0 else 10**18
        sorted_bonus = 0 if "sort=price_asc" in str((row or {}).get("fragment_url") or "") else 1
        return (ton_rank, stars_rank, sorted_bonus)

    for url in candidates:
        try:
            response = requests.get(url, headers=DEFAULT_HEADERS, timeout=float(FRAGMENT_PRICE_TIMEOUT_SECONDS or 12), allow_redirects=True)
            if response.status_code >= 400:
                last_error = f"http_{response.status_code}"
                continue
            html = response.text or ""
            html_l = html.lower()
            compact_html = re.sub(r'[^a-z0-9]+', '', html_l)
            if expected_name and expected_name not in html_l and title_slug and title_slug not in compact_html:
                last_error = 'gift_name_not_matched'
                continue
            stars_value, ton_value, image_url = _extract_prices(html)
            if stars_value is not None and stars_value <= 1:
                stars_value = None
            if stars_value is None and ton_value and stars_per_ton and float(stars_per_ton) > 0:
                stars_value = int(round(float(ton_value) * float(stars_per_ton)))
            if not ton_value and stars_value and stars_per_ton and float(stars_per_ton) > 0:
                ton_value = round(float(stars_value) / float(stars_per_ton), 6)
            if not stars_value and not ton_value:
                continue
            current = {
                "gift_key": cache_key,
                "gift_name": gift_name or base_slug,
                "fragment_slug": base_slug or title_slug or raw_slug,
                "fragment_url": url,
                "stars_value": int(stars_value or 0),
                "ton_value": float(ton_value or 0.0),
                "source": "fragment_scrape",
                "raw_payload": json.dumps({
                    "url": url,
                    "image_url": image_url or "",
                    "nft_url": f"https://t.me/nft/{(base_slug or title_slug)}-{collectible_no}" if (base_slug or title_slug) and collectible_no else "",
                }, ensure_ascii=False),
                "updated_at": now,
            }
            if best is None or _candidate_rank(current) < _candidate_rank(best):
                best = current
        except Exception as exc:
            last_error = str(exc)
            continue

    if not best:
        cached = get_gift_price_cache(cache_key)
        if cached:
            return cached
        best = {
            "gift_key": cache_key,
            "gift_name": gift_name or base_slug,
            "fragment_slug": base_slug or title_slug or raw_slug,
            "fragment_url": f"{FRAGMENT_BASE}/gifts/{(base_slug or title_slug or raw_slug)}" if (base_slug or title_slug or raw_slug) else f"{FRAGMENT_BASE}/gifts",
            "stars_value": 0,
            "ton_value": 0.0,
            "source": "fragment_unavailable",
            "raw_payload": json.dumps({"error": last_error, "image_url": ""}, ensure_ascii=False),
            "updated_at": now,
        }

    upsert_gift_price_cache(
        best["gift_key"],
        best["gift_name"],
        stars_value=best.get("stars_value") or 0,
        ton_value=best.get("ton_value") or 0.0,
        source=best.get("source") or "unknown",
        fragment_slug=best.get("fragment_slug") or base_slug or title_slug or raw_slug,
        fragment_url=best.get("fragment_url") or "",
        raw_payload=best.get("raw_payload") or "",
    )
    return get_gift_price_cache(cache_key) or best



def fetch_fragment_exact_price(gift_name: str, fragment_slug: str = '', *, model: str = '', backdrop: str = '', symbol: str = '', stars_per_ton: float = 0.0, force: bool = False):
    gift_name = str(gift_name or '').strip()
    fragment_slug = str(fragment_slug or '').strip()
    model = str(model or '').strip()
    backdrop = str(backdrop or '').strip()
    symbol = str(symbol or '').strip()

    if not model:
        return fetch_fragment_price(gift_name, fragment_slug=fragment_slug, stars_per_ton=stars_per_ton, force=force)

    cache_key = _build_exact_cache_key(gift_name, fragment_slug, model=model, backdrop=backdrop, symbol=symbol)
    now = int(time.time())
    if not force:
        cached = get_gift_price_cache(cache_key)
        if cached and (now - int(cached.get('updated_at') or 0)) < max(60, int(FRAGMENT_PRICE_TTL_SECONDS or 1800)):
            return cached

    raw_slug = str(fragment_slug or '').strip()
    base_slug, _collectible_no = split_gift_slug(raw_slug or gift_name)
    title_slug = slugify_gift_name(gift_name)
    slug_candidates = build_fragment_slug_candidates(gift_name, fragment_slug)

    urls = []
    seen = set()
    for slug_candidate in slug_candidates or [base_slug, title_slug, raw_slug]:
        slug_candidate = str(slug_candidate or '').strip()
        if not slug_candidate:
            continue
        page_slug = split_gift_slug(slug_candidate)[0] or slug_candidate
        for url in [f"{FRAGMENT_BASE}/gifts/{page_slug}?sort=price_asc", f"{FRAGMENT_BASE}/gifts/{page_slug}"]:
            if url not in seen:
                seen.add(url)
                urls.append(url)

    best = None
    last_error = None
    for url in urls:
        try:
            response = requests.get(url, headers=DEFAULT_HEADERS, timeout=float(FRAGMENT_PRICE_TIMEOUT_SECONDS or 12), allow_redirects=True)
            if response.status_code >= 400:
                last_error = f'http_{response.status_code}'
                continue
            html = response.text or ''
            matched = _extract_exact_model_price_from_html(
                html,
                model=model,
                backdrop=backdrop,
                symbol=symbol,
                stars_per_ton=stars_per_ton,
            )
            if not matched:
                continue
            best = {
                'gift_key': cache_key,
                'gift_name': gift_name or base_slug,
                'fragment_slug': base_slug or title_slug or raw_slug,
                'fragment_url': url,
                'stars_value': int(matched.get('stars_value') or 0),
                'ton_value': float(matched.get('ton_value') or 0.0),
                'source': 'fragment_exact_model',
                'raw_payload': json.dumps({
                    'url': url,
                    'match': matched.get('matched_from') or 'fragment_model_json',
                    'model': matched.get('model') or model,
                    'backdrop': matched.get('backdrop') or backdrop,
                    'symbol': matched.get('symbol') or symbol,
                }, ensure_ascii=False),
                'updated_at': now,
            }
            break
        except Exception as exc:
            last_error = str(exc)
            continue

    if not best:
        best = {
            'gift_key': cache_key,
            'gift_name': gift_name or base_slug,
            'fragment_slug': base_slug or title_slug or raw_slug,
            'fragment_url': f"{FRAGMENT_BASE}/gifts/{(base_slug or title_slug or raw_slug)}" if (base_slug or title_slug or raw_slug) else f"{FRAGMENT_BASE}/gifts",
            'stars_value': 0,
            'ton_value': 0.0,
            'source': 'fragment_exact_unavailable',
            'raw_payload': json.dumps({'error': last_error, 'model': model, 'backdrop': backdrop, 'symbol': symbol}, ensure_ascii=False),
            'updated_at': now,
        }

    upsert_gift_price_cache(
        cache_key,
        best['gift_name'],
        stars_value=best.get('stars_value') or 0,
        ton_value=best.get('ton_value') or 0.0,
        source=best.get('source') or 'fragment_exact_model',
        fragment_slug=best.get('fragment_slug') or fragment_slug,
        fragment_url=best.get('fragment_url') or '',
        raw_payload=best.get('raw_payload') or '',
    )
    return get_gift_price_cache(cache_key) or best
