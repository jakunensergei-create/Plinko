import hashlib
from html import unescape
import re
from urllib.parse import urljoin

import requests
from flask import Response

from database_media import get_media_cache, upsert_media_cache


_MEDIA_CACHE_MAX_BYTES = 8 * 1024 * 1024
_NFT_IMAGE_PATTERNS = [
    "<meta[^>]+property=['\"]og:image['\"][^>]+content=['\"]([^'\"]+)['\"]",
    "<meta[^>]+property=['\"]og:image:secure_url['\"][^>]+content=['\"]([^'\"]+)['\"]",
    "<meta[^>]+content=['\"]([^'\"]+)['\"][^>]+property=['\"]og:image['\"]",
    "<meta[^>]+content=['\"]([^'\"]+)['\"][^>]+property=['\"]og:image:secure_url['\"]",
    "<meta[^>]+name=['\"]twitter:image['\"][^>]+content=['\"]([^'\"]+)['\"]",
    "<meta[^>]+content=['\"]([^'\"]+)['\"][^>]+name=['\"]twitter:image['\"]",
]
_GETGEMS_URL_PATTERNS = [
    r"https://getgems\.io/[^\s\"'<>]+",
    r"https:\\/\\/getgems\.io\\/[^\s\"'<>]+",
]
_REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept-Language": "ru,en-US;q=0.9,en;q=0.8",
}


def _is_low_confidence_image_url(value):
    url = str(value or "").strip().lower()
    if not url:
        return True
    return (
        "telegram.org/img/t_logo" in url
        or "t.me/i/userpic/320/telegram" in url
        or url.endswith("/telegram.jpg")
    )


def _normalize_candidate_url(url, base_url=""):
    raw = unescape(str(url or "").strip())
    if not raw:
        return ""
    raw = raw.replace("\\/", "/")
    if raw.startswith("//"):
        raw = f"https:{raw}"
    if base_url:
        raw = urljoin(base_url, raw)
    return raw.strip()


def _extract_image_candidates(html, base_url=""):
    candidates = []
    for pattern in _NFT_IMAGE_PATTERNS:
        for match in re.finditer(pattern, html or "", flags=re.I | re.S):
            candidate = _normalize_candidate_url(match.group(1), base_url)
            if candidate and candidate not in candidates:
                candidates.append(candidate)
    return candidates


def _extract_getgems_url(html, base_url=""):
    for pattern in _GETGEMS_URL_PATTERNS:
        match = re.search(pattern, html or "", flags=re.I | re.S)
        if not match:
            continue
        candidate = _normalize_candidate_url(match.group(0), base_url)
        if candidate:
            return candidate
    return ""


def _download_image(image_url, referer=""):
    image_url = _normalize_candidate_url(image_url)
    if not image_url or _is_low_confidence_image_url(image_url):
        return None

    image_resp = requests.get(
        image_url,
        timeout=10,
        headers={
            **_REQUEST_HEADERS,
            "Referer": str(referer or "").strip(),
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        },
        allow_redirects=True,
    )
    if image_resp.status_code >= 400:
        return None

    final_url = str(getattr(image_resp, "url", "") or image_url).strip()
    if _is_low_confidence_image_url(final_url):
        return None

    content_type = str(image_resp.headers.get("Content-Type") or "image/jpeg").split(";", 1)[0].strip() or "image/jpeg"
    body = image_resp.content or b""
    if not body or not content_type.startswith("image/"):
        return None

    return {
        "image_url": final_url,
        "content_type": content_type,
        "body": body,
    }


def build_gift_image_response(pages):
    for nft_page in list(pages or []):
        page_cache_key = hashlib.sha256(f"gift_nft_image|{str(nft_page or '').strip()}".encode("utf-8")).hexdigest()
        cached_media = get_media_cache(page_cache_key)
        cached_source = str((cached_media or {}).get("source_url") or "").strip()
        if cached_media and cached_media.get("body") and not _is_low_confidence_image_url(cached_source):
            body = bytes(cached_media.get("body") or b"")
            content_type = str(cached_media.get("content_type") or "image/jpeg")
            return _response(body, content_type), None, None

        resp = requests.get(
            nft_page,
            timeout=10,
            headers=_REQUEST_HEADERS,
            allow_redirects=True,
        )
        if resp.status_code >= 400:
            continue

        html = resp.text or ""
        resolved = None
        page_url = str(getattr(resp, "url", "") or nft_page).strip()
        for candidate in _extract_image_candidates(html, page_url):
            resolved = _download_image(candidate, page_url)
            if resolved:
                break
        if not resolved:
            getgems_url = _extract_getgems_url(html, page_url)
            if getgems_url:
                getgems_resp = requests.get(
                    getgems_url,
                    timeout=10,
                    headers=_REQUEST_HEADERS,
                    allow_redirects=True,
                )
                if getgems_resp.status_code < 400:
                    getgems_html = getgems_resp.text or ""
                    getgems_page_url = str(getattr(getgems_resp, "url", "") or getgems_url).strip()
                    for candidate in _extract_image_candidates(getgems_html, getgems_page_url):
                        resolved = _download_image(candidate, getgems_page_url)
                        if resolved:
                            break
        if not resolved:
            continue

        content_type = str(resolved.get("content_type") or "image/jpeg")
        body = bytes(resolved.get("body") or b"")
        source_url = str(resolved.get("image_url") or "").strip()

        if len(body) <= _MEDIA_CACHE_MAX_BYTES and content_type.startswith("image/"):
            try:
                upsert_media_cache(
                    page_cache_key,
                    media_kind="gift_nft_image",
                    owner_user_id=0,
                    source_url=source_url,
                    content_type=content_type,
                    body=body,
                )
            except Exception:
                pass

        return _response(body, content_type), None, None

    return None, {"error": "image_not_found"}, 404


def _response(body: bytes, content_type: str):
    return Response(body, mimetype=content_type, headers={"Cache-Control": "public, max-age=86400"})
