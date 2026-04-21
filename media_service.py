import hashlib
import time

import requests
from flask import Response

from database_media import get_media_cache, upsert_media_cache


_AVATAR_PROXY_CACHE = {}
_AVATAR_PROXY_TTL_SECONDS = 300
_MEDIA_CACHE_MAX_BYTES = 5 * 1024 * 1024


def build_avatar_response(user_id, photo_url: str, cache_buster: str = ""):
    photo_url = str(photo_url or "").strip()
    if not photo_url:
        return None, {"error": "avatar_not_found"}, 404

    now_ts = time.time()
    cache_key = f"{int(user_id or 0)}|{str(cache_buster or '').strip()}|{photo_url}"
    persistent_cache_key = hashlib.sha256(f"avatar|{int(user_id or 0)}|{photo_url}".encode("utf-8")).hexdigest()

    cached = _AVATAR_PROXY_CACHE.get(cache_key)
    if cached and (now_ts - float(cached.get("ts") or 0)) < _AVATAR_PROXY_TTL_SECONDS:
        return _response(cached.get("body") or b"", str(cached.get("content_type") or "image/jpeg")), None, None

    persistent_cached = get_media_cache(persistent_cache_key)
    if persistent_cached and persistent_cached.get("body"):
        body = bytes(persistent_cached.get("body") or b"")
        content_type = str(persistent_cached.get("content_type") or "image/jpeg")
        _AVATAR_PROXY_CACHE[cache_key] = {
            "ts": now_ts,
            "body": body,
            "content_type": content_type,
        }
        return _response(body, content_type), None, None

    try:
        resp = requests.get(
            photo_url,
            timeout=15,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://web.telegram.org/",
            },
            stream=True,
        )
        if resp.status_code >= 400:
            return None, {"error": "avatar_fetch_failed", "status": resp.status_code}, 404
        body = resp.content
        content_type = str(resp.headers.get("Content-Type") or "image/jpeg").split(";", 1)[0].strip() or "image/jpeg"
        _AVATAR_PROXY_CACHE[cache_key] = {
            "ts": now_ts,
            "body": body,
            "content_type": content_type,
        }
        if body and len(body) <= _MEDIA_CACHE_MAX_BYTES and content_type.startswith("image/"):
            try:
                upsert_media_cache(
                    persistent_cache_key,
                    media_kind="avatar",
                    owner_user_id=int(user_id or 0),
                    source_url=photo_url,
                    content_type=content_type,
                    body=body,
                )
            except Exception:
                pass
        return _response(body, content_type), None, None
    except Exception as exc:
        return None, {"error": str(exc)}, 404


def _response(body: bytes, content_type: str):
    response = Response(body, mimetype=content_type)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response
