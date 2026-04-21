from contextlib import closing


def _db():
    import database as database_module

    return database_module


def _ensure_media_cache_schema(cur):
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS media_cache(
            id {_db().ddl_auto_pk()},
            cache_key TEXT NOT NULL UNIQUE,
            media_kind TEXT NOT NULL DEFAULT '',
            owner_user_id BIGINT NOT NULL DEFAULT 0,
            source_url TEXT DEFAULT '',
            content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
            body BYTEA,
            size_bytes INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0
        )
        """
    )


def get_media_cache(cache_key: str):
    cache_key = str(cache_key or "").strip()
    if not cache_key:
        return None

    with closing(_db().connect()) as conn:
        cur = conn.cursor()
        _ensure_media_cache_schema(cur)
        row = cur.execute(
            """
            SELECT cache_key, media_kind, owner_user_id, source_url, content_type, body, size_bytes, updated_at
            FROM media_cache
            WHERE cache_key=?
            """,
            (cache_key,),
        ).fetchone()

    if not row:
        return None

    body = row["body"]
    if isinstance(body, memoryview):
        body = body.tobytes()
    elif body is None:
        body = b""
    elif not isinstance(body, (bytes, bytearray)):
        body = bytes(body)

    return {
        "cache_key": str(row["cache_key"] or ""),
        "media_kind": str(row["media_kind"] or ""),
        "owner_user_id": int(row["owner_user_id"] or 0),
        "source_url": str(row["source_url"] or ""),
        "content_type": str(row["content_type"] or "application/octet-stream"),
        "body": bytes(body),
        "size_bytes": int(row["size_bytes"] or 0),
        "updated_at": int(row["updated_at"] or 0),
    }


def upsert_media_cache(
    cache_key: str,
    *,
    media_kind: str,
    body,
    content_type: str = "",
    source_url: str = "",
    owner_user_id=0,
):
    cache_key = str(cache_key or "").strip()
    media_kind = str(media_kind or "").strip()
    source_url = str(source_url or "").strip()
    content_type = str(content_type or "application/octet-stream").strip() or "application/octet-stream"
    owner_user_id = int(owner_user_id or 0)

    if not cache_key or not media_kind:
        return False

    if isinstance(body, memoryview):
        body = body.tobytes()
    elif isinstance(body, bytearray):
        body = bytes(body)
    elif not isinstance(body, bytes):
        body = bytes(body or b"")

    with closing(_db().connect()) as conn:
        cur = conn.cursor()
        _ensure_media_cache_schema(cur)
        cur.execute(
            _db().sql_upsert(
                "media_cache",
                ("cache_key", "media_kind", "owner_user_id", "source_url", "content_type", "body", "size_bytes", "updated_at"),
                ("cache_key",),
                ("media_kind", "owner_user_id", "source_url", "content_type", "body", "size_bytes", "updated_at"),
            ),
            (
                cache_key,
                media_kind,
                owner_user_id,
                source_url,
                content_type,
                body,
                len(body),
                int(_db().time.time()),
            ),
        )
        conn.commit()
    return True


__all__ = [
    "get_media_cache",
    "upsert_media_cache",
]
