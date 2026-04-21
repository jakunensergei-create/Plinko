import time
from datetime import datetime, timedelta, timezone
from contextlib import closing
try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover - fallback for old Python runtimes
    ZoneInfo = None

from db_ddl import ddl_auto_pk
from db_sql import sql_in_list, sql_insert_or_ignore
from db_tx import immediate_transaction
from config import (
    STAKING_APR_PERCENT,
    STAKING_BASE_LIMIT_TON,
    STAKING_CLAIM_COOLDOWN_SECONDS,
    STAKING_LIMIT_STEP_GAMES,
    STAKING_LIMIT_STEP_TON,
    STAKING_PVP_FEE_BANK_ENABLED,
    STAKING_TOP_LIMIT,
    get_stars_per_ton,
)
from database_cases import hydrate_case_inventory
from database_gifts import get_gift_inventory
from database_users import get_public_user_profiles, get_user_balances


class _DbProxy:
    def __getattr__(self, name):
        import database as database_module
        return getattr(database_module, name)


_db = _DbProxy()


def connect():
    return _db.connect()


def ensure_user(user_id):
    return _db.ensure_user(user_id)


def ensure_user_with_cursor(cur, user_id):
    return _db.ensure_user_with_cursor(cur, user_id)


def mask_user(user_id):
    return _db.mask_user(user_id)


def _round_ton(value):
    return _db._round_ton(value)

_YEAR_SECONDS = 365 * 24 * 60 * 60
_STAKING_CACHE_TTL_SECONDS = 12
_STAKING_GAME_TX_TYPES = (
    "bet",
    "lucky_bet",
    "crash_bet",
    "pvp_join",
    "pvp_join_nft",
    "case_open_ton",
    "case_open_stars",
)
_STAKERS_CACHE = {"expires_at": 0, "rows": []}
_OVERVIEW_CACHE = {}


def _now() -> int:
    return int(time.time())


def _staking_week_start_ts(now_ts=None) -> int:
    now_ts = int(now_ts or _now())
    if ZoneInfo is not None:
        local_tz = ZoneInfo("Europe/Moscow")
    else:
        local_tz = timezone(timedelta(hours=3))
    local_now = datetime.fromtimestamp(now_ts, tz=local_tz)
    local_week_start = (local_now - timedelta(days=local_now.weekday())).replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )
    return int(local_week_start.timestamp())


def _invalidate_staking_cache(user_id=None):
    _STAKERS_CACHE["expires_at"] = 0
    _STAKERS_CACHE["rows"] = []
    if user_id is None:
        _OVERVIEW_CACHE.clear()
    else:
        _OVERVIEW_CACHE.pop(int(user_id), None)


def _apr_ratio() -> float:
    try:
        value = float(STAKING_APR_PERCENT or 0.0)
    except Exception:
        value = 0.0
    if value < 0:
        return 0.0
    if value > 1:
        value = value / 100.0
    return float(value)


def _stars_per_ton() -> float:
    try:
        return max(1.0, float(get_stars_per_ton() or 0.0))
    except Exception:
        return 88.0


def ensure_staking_schema(cur=None):
    owns_conn = cur is None
    conn = None
    if owns_conn:
        conn = connect()
        cur = conn.cursor()

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS staking_accounts(
            user_id BIGINT PRIMARY KEY,
            created_at INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0,
            last_sync_at INTEGER NOT NULL DEFAULT 0,
            last_claim_at INTEGER NOT NULL DEFAULT 0,
            last_effective_stake_ton REAL NOT NULL DEFAULT 0,
            apr_accrued_ton REAL NOT NULL DEFAULT 0,
            fee_accrued_ton REAL NOT NULL DEFAULT 0,
            total_claimed_ton REAL NOT NULL DEFAULT 0,
            total_apr_claimed_ton REAL NOT NULL DEFAULT 0,
            total_fee_claimed_ton REAL NOT NULL DEFAULT 0
        )
        """
    )
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS staking_claims(
            id {ddl_auto_pk()},
            user_id BIGINT NOT NULL,
            claim_ton REAL NOT NULL DEFAULT 0,
            apr_ton REAL NOT NULL DEFAULT 0,
            fee_ton REAL NOT NULL DEFAULT 0,
            effective_stake_ton REAL NOT NULL DEFAULT 0,
            raw_stake_ton REAL NOT NULL DEFAULT 0,
            limit_ton REAL NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS staking_fee_bank_ledger(
            id {ddl_auto_pk()},
            source_type TEXT NOT NULL DEFAULT '',
            source_ref TEXT NOT NULL UNIQUE,
            fee_stars INTEGER NOT NULL DEFAULT 0,
            fee_ton REAL NOT NULL DEFAULT 0,
            rate_stars_per_ton REAL NOT NULL DEFAULT 0,
            deposited_ton REAL NOT NULL DEFAULT 0,
            distributed_ton REAL NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL DEFAULT 0,
            meta TEXT NOT NULL DEFAULT ''
        )
        """
    )
    if not _db._has_column(cur, "staking_accounts", "fee_accrued_ton"):
        cur.execute("ALTER TABLE staking_accounts ADD COLUMN fee_accrued_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_accounts", "last_effective_stake_ton"):
        cur.execute("ALTER TABLE staking_accounts ADD COLUMN last_effective_stake_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_accounts", "apr_accrued_ton"):
        cur.execute("ALTER TABLE staking_accounts ADD COLUMN apr_accrued_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_accounts", "total_claimed_ton"):
        cur.execute("ALTER TABLE staking_accounts ADD COLUMN total_claimed_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_accounts", "total_apr_claimed_ton"):
        cur.execute("ALTER TABLE staking_accounts ADD COLUMN total_apr_claimed_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_accounts", "total_fee_claimed_ton"):
        cur.execute("ALTER TABLE staking_accounts ADD COLUMN total_fee_claimed_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_accounts", "last_sync_at"):
        cur.execute("ALTER TABLE staking_accounts ADD COLUMN last_sync_at INTEGER NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_accounts", "last_claim_at"):
        cur.execute("ALTER TABLE staking_accounts ADD COLUMN last_claim_at INTEGER NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_accounts", "updated_at"):
        cur.execute("ALTER TABLE staking_accounts ADD COLUMN updated_at INTEGER NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_accounts", "created_at"):
        cur.execute("ALTER TABLE staking_accounts ADD COLUMN created_at INTEGER NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_claims", "claim_ton"):
        cur.execute("ALTER TABLE staking_claims ADD COLUMN claim_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_claims", "apr_ton"):
        cur.execute("ALTER TABLE staking_claims ADD COLUMN apr_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_claims", "fee_ton"):
        cur.execute("ALTER TABLE staking_claims ADD COLUMN fee_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_claims", "effective_stake_ton"):
        cur.execute("ALTER TABLE staking_claims ADD COLUMN effective_stake_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_claims", "raw_stake_ton"):
        cur.execute("ALTER TABLE staking_claims ADD COLUMN raw_stake_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_claims", "limit_ton"):
        cur.execute("ALTER TABLE staking_claims ADD COLUMN limit_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_fee_bank_ledger", "distributed_ton"):
        cur.execute("ALTER TABLE staking_fee_bank_ledger ADD COLUMN distributed_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_fee_bank_ledger", "fee_stars"):
        cur.execute("ALTER TABLE staking_fee_bank_ledger ADD COLUMN fee_stars INTEGER NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_fee_bank_ledger", "fee_ton"):
        cur.execute("ALTER TABLE staking_fee_bank_ledger ADD COLUMN fee_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_fee_bank_ledger", "rate_stars_per_ton"):
        cur.execute("ALTER TABLE staking_fee_bank_ledger ADD COLUMN rate_stars_per_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_fee_bank_ledger", "deposited_ton"):
        cur.execute("ALTER TABLE staking_fee_bank_ledger ADD COLUMN deposited_ton REAL NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_fee_bank_ledger", "created_at"):
        cur.execute("ALTER TABLE staking_fee_bank_ledger ADD COLUMN created_at INTEGER NOT NULL DEFAULT 0")
    if not _db._has_column(cur, "staking_fee_bank_ledger", "meta"):
        cur.execute("ALTER TABLE staking_fee_bank_ledger ADD COLUMN meta TEXT NOT NULL DEFAULT ''")
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_staking_claims_user_created ON staking_claims(user_id, created_at DESC)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_staking_fee_bank_created ON staking_fee_bank_ledger(created_at DESC)"
    )

    if owns_conn:
        conn.commit()
        conn.close()


def _inventory_anchor_ts(user_id: int, cur=None) -> int:
    owns_conn = cur is None
    conn = None
    try:
        if owns_conn:
            conn = connect()
            cur = conn.cursor()
            user_id = ensure_user(user_id)
        else:
            user_id = ensure_user_with_cursor(cur, user_id)
        ensure_staking_schema(cur)
        row = cur.execute(
            "SELECT MIN(updated_at) AS ts FROM gift_inventory WHERE user_id=? AND qty>0",
            (int(user_id),),
        ).fetchone()
        return int((row["ts"] if row else 0) or 0)
    finally:
        if conn is not None:
            conn.close()


def get_user_staking_games_played(user_id: int) -> int:
    user_id = ensure_user(user_id)
    week_start_ts = _staking_week_start_ts()
    with closing(connect()) as conn:
        cur = conn.cursor()
        ensure_staking_schema(cur)
        row = cur.execute(
            f"""
            SELECT COUNT(*) AS total
            FROM transactions
            WHERE user_id=?
              AND status='done'
              AND created_at>=?
              AND {sql_in_list('type', len(_STAKING_GAME_TX_TYPES))}
            """,
            [int(user_id), int(week_start_ts), *_STAKING_GAME_TX_TYPES],
        ).fetchone()
    return int((row["total"] if row else 0) or 0)


def get_user_staking_limit_ton(user_id: int) -> float:
    base_limit = max(0.0, float(STAKING_BASE_LIMIT_TON or 0.0))
    step_games = max(1, int(STAKING_LIMIT_STEP_GAMES or 1))
    step_ton = max(0.0, float(STAKING_LIMIT_STEP_TON or 0.0))
    played_games = get_user_staking_games_played(user_id)
    steps = played_games // step_games
    return _round_ton(base_limit + (steps * step_ton))


def get_user_staking_snapshot(user_id: int, *, include_games: bool = True) -> dict:
    user_id = ensure_user(user_id)
    stars_rate = _stars_per_ton()
    items = hydrate_case_inventory(get_gift_inventory(user_id), stars_rate)
    raw_stake_ton = 0.0
    gift_count = 0
    distinct_count = 0
    for item in list(items or []):
        qty = max(0, int(item.get("qty") or 0))
        ton_value = _round_ton(item.get("ton_value") or 0.0)
        if qty <= 0 or ton_value <= 0:
            continue
        distinct_count += 1
        gift_count += qty
        raw_stake_ton = _round_ton(raw_stake_ton + (ton_value * qty))
    limit_ton = get_user_staking_limit_ton(user_id)
    effective_stake_ton = _round_ton(min(raw_stake_ton, limit_ton))
    over_limit_ton = _round_ton(max(0.0, raw_stake_ton - effective_stake_ton))
    return {
        "user_id": int(user_id),
        "gift_count": int(gift_count),
        "gift_types": int(distinct_count),
        "raw_stake_ton": float(raw_stake_ton),
        "limit_ton": float(limit_ton),
        "effective_stake_ton": float(effective_stake_ton),
        "over_limit_ton": float(over_limit_ton),
        "games_played": int(get_user_staking_games_played(user_id)) if include_games else 0,
    }


def _select_fee_bank_balance(cur) -> float:
    deposited_row = cur.execute(
        "SELECT COALESCE(SUM(deposited_ton), 0) AS total FROM staking_fee_bank_ledger"
    ).fetchone()
    claimed_row = cur.execute(
        "SELECT COALESCE(SUM(fee_ton), 0) AS total FROM staking_claims"
    ).fetchone()
    deposited = _round_ton((deposited_row["total"] if deposited_row else 0.0) or 0.0)
    claimed = _round_ton((claimed_row["total"] if claimed_row else 0.0) or 0.0)
    return _round_ton(max(0.0, deposited - claimed))


def get_staking_bank_balance_ton() -> float:
    with closing(connect()) as conn:
        cur = conn.cursor()
        ensure_staking_schema(cur)
        return float(_select_fee_bank_balance(cur))


def _ensure_staking_account(cur, user_id: int, initial_effective_stake_ton: float | None = None) -> dict:
    ensure_staking_schema(cur)
    user_id = ensure_user_with_cursor(cur, user_id)
    row = cur.execute(
        "SELECT * FROM staking_accounts WHERE user_id=?",
        (int(user_id),),
    ).fetchone()
    if row:
        return dict(row)

    now = _now()
    # Do not backfill staking rewards from old inventory timestamps.
    # Accrual should start from the moment the staking account is created.
    created_at = now
    if initial_effective_stake_ton is None:
        initial_effective_stake_ton = float(get_user_staking_snapshot(user_id, include_games=False).get("effective_stake_ton") or 0.0)
    initial_effective_stake_ton = _round_ton(initial_effective_stake_ton)
    cur.execute(
        """
        INSERT INTO staking_accounts(
            user_id, created_at, updated_at, last_sync_at, last_claim_at,
            last_effective_stake_ton, apr_accrued_ton, fee_accrued_ton, total_claimed_ton,
            total_apr_claimed_ton, total_fee_claimed_ton
        )
        VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            int(user_id),
            int(created_at),
            int(now),
            int(created_at),
            0,
            float(initial_effective_stake_ton),
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
        ),
    )
    row = cur.execute(
        "SELECT * FROM staking_accounts WHERE user_id=?",
        (int(user_id),),
    ).fetchone()
    return dict(row) if row else {}


def _sync_account_with_snapshot(cur, user_id: int, snapshot: dict) -> dict:
    account = _ensure_staking_account(cur, user_id, snapshot.get("effective_stake_ton"))
    now = _now()
    previous_effective = _round_ton(account.get("last_effective_stake_ton") or 0.0)
    current_effective = _round_ton(snapshot.get("effective_stake_ton") or 0.0)
    fee_accrued_ton = 0.0

    # Existing accounts created during the earlier buggy rollout could inherit
    # very old inventory timestamps and accrue APR retroactively. If the user
    # has never claimed anything yet, reset their staking anchor to "now" once.
    if (
        int(account.get("last_claim_at") or 0) <= 0
        and _round_ton(account.get("total_claimed_ton") or 0.0) <= 0
        and _round_ton(account.get("total_apr_claimed_ton") or 0.0) <= 0
    ):
        account["created_at"] = int(now)
        account["last_sync_at"] = int(now)
        account["last_claim_at"] = int(now)
        account["apr_accrued_ton"] = 0.0
        account["fee_accrued_ton"] = 0.0

    # When a user gets stake for the first time after being empty, start a new
    # accrual window from the current moment instead of any historical gift date.
    if previous_effective <= 0 and current_effective > 0:
        account["created_at"] = int(now)
        account["last_sync_at"] = int(now)
        account["apr_accrued_ton"] = 0.0
        account["fee_accrued_ton"] = 0.0

    last_sync_at = int(account.get("last_sync_at") or account.get("created_at") or now)
    elapsed = max(0, now - last_sync_at)
    apr_accrued_ton = _round_ton(account.get("apr_accrued_ton") or 0.0)
    if elapsed > 0 and previous_effective > 0 and _apr_ratio() > 0:
        apr_accrued_ton = _round_ton(
            apr_accrued_ton + (previous_effective * _apr_ratio() * (elapsed / _YEAR_SECONDS))
        )
    cur.execute(
        """
        UPDATE staking_accounts
        SET created_at=?,
            apr_accrued_ton=?,
            fee_accrued_ton=?,
            last_claim_at=?,
            last_sync_at=?,
            last_effective_stake_ton=?,
            updated_at=?
        WHERE user_id=?
        """,
        (
            int(account.get("created_at") or now),
            float(apr_accrued_ton),
            float(fee_accrued_ton),
            int(account.get("last_claim_at") or 0),
            int(now),
            float(current_effective),
            int(now),
            int(user_id),
        ),
    )
    account.update(
        {
            "created_at": int(account.get("created_at") or now),
            "apr_accrued_ton": float(apr_accrued_ton),
            "fee_accrued_ton": float(fee_accrued_ton),
            "last_claim_at": int(account.get("last_claim_at") or 0),
            "last_sync_at": int(now),
            "last_effective_stake_ton": float(current_effective),
            "updated_at": int(now),
        }
    )
    return account


def _build_staker_rows(limit=None) -> list[dict]:
    now = _now()
    if limit is None and int(_STAKERS_CACHE.get("expires_at") or 0) > now:
        return [dict(item) for item in list(_STAKERS_CACHE.get("rows") or [])]

    with closing(connect()) as conn:
        cur = conn.cursor()
        items = _collect_staker_rows_from_cur(cur, include_profiles=True)
    items.sort(key=lambda item: (-float(item["stake_ton"]), -float(item["raw_stake_ton"]), int(item["user_id"])))
    for idx, item in enumerate(items, start=1):
        item["rank"] = idx
    if limit is None:
        _STAKERS_CACHE["expires_at"] = now + _STAKING_CACHE_TTL_SECONDS
        _STAKERS_CACHE["rows"] = [dict(item) for item in items]
    if limit is not None:
        return items[: max(1, int(limit))]
    return items


def _collect_staker_rows_from_cur(cur, *, include_profiles=False) -> list[dict]:
    ensure_staking_schema(cur)
    rate = _stars_per_ton()
    blocked_rows = cur.execute(
        """
        SELECT user_id, gift_code, COALESCE(SUM(qty), 0) AS blocked_qty
        FROM gift_withdrawals
        WHERE status IN ('pending', 'processing', 'waiting_transfer')
        GROUP BY user_id, gift_code
        """
    ).fetchall()
    blocked_map = {
        (int(row["user_id"] or 0), str(row["gift_code"] or "").strip()): max(0, int(row["blocked_qty"] or 0))
        for row in blocked_rows
    }
    rows = cur.execute(
        """
        SELECT user_id, gift_code, qty, stars_value
        FROM gift_inventory
        WHERE qty > 0
        ORDER BY user_id ASC
        """
    ).fetchall()
    if not rows:
        return []

    placeholders = ",".join("?" for _ in _STAKING_GAME_TX_TYPES)
    week_start_ts = _staking_week_start_ts()
    game_rows = cur.execute(
        f"""
        SELECT user_id, COUNT(*) AS total
        FROM transactions
        WHERE status='done'
          AND created_at>=?
          AND type IN ({placeholders})
        GROUP BY user_id
        """,
        [int(week_start_ts), *list(_STAKING_GAME_TX_TYPES)],
    ).fetchall()
    game_counts = {int(row["user_id"]): int(row["total"] or 0) for row in game_rows}

    acc = {}
    for row in rows:
        user_id = int(row["user_id"] or 0)
        if user_id <= 0:
            continue
        gift_code = str(row["gift_code"] or "").strip()
        visible_qty = max(0, int(row["qty"] or 0) - int(blocked_map.get((user_id, gift_code), 0) or 0))
        if visible_qty <= 0:
            continue
        bucket = acc.setdefault(
            user_id,
            {
                "user_id": user_id,
                "gift_count": 0,
                "gift_codes": set(),
                "raw_stake_ton": 0.0,
            },
        )
        qty = visible_qty
        stars_value = max(0, int(row["stars_value"] or 0))
        bucket["gift_count"] += qty
        if gift_code:
            bucket["gift_codes"].add(gift_code)
        if qty > 0 and stars_value > 0 and rate > 0:
            bucket["raw_stake_ton"] = _round_ton(bucket["raw_stake_ton"] + ((qty * stars_value) / rate))

    profile_map = get_public_user_profiles(list(acc.keys())) if include_profiles else {}
    items = []
    step_games = max(1, int(STAKING_LIMIT_STEP_GAMES or 1))
    step_ton = max(0.0, float(STAKING_LIMIT_STEP_TON or 0.0))
    base_limit = max(0.0, float(STAKING_BASE_LIMIT_TON or 0.0))

    for user_id, bucket in acc.items():
        raw_stake_ton = _round_ton(bucket.get("raw_stake_ton") or 0.0)
        played_games = int(game_counts.get(user_id, 0))
        limit_ton = _round_ton(base_limit + ((played_games // step_games) * step_ton))
        effective = _round_ton(min(raw_stake_ton, limit_ton))
        if effective <= 0:
            continue
        profile = profile_map.get(user_id) or {}
        items.append(
            {
                "user_id": int(user_id),
                "label": str(profile.get("label") or mask_user(user_id)),
                "photo_url": str(profile.get("photo_url") or ""),
                "gift_count": int(bucket.get("gift_count") or 0),
                "gift_types": int(len(bucket.get("gift_codes") or set())),
                "stake_ton": float(effective),
                "raw_stake_ton": float(raw_stake_ton),
                "limit_ton": float(limit_ton),
            }
        )
    return items


def _distribute_undistributed_fee_bank(cur):
    ensure_staking_schema(cur)
    ledger_rows = cur.execute(
        """
        SELECT id, deposited_ton, distributed_ton
        FROM staking_fee_bank_ledger
        WHERE ROUND(deposited_ton - distributed_ton, 6) > 0
        ORDER BY id ASC
        """
    ).fetchall()
    if not ledger_rows:
        return False

    stakers = _collect_staker_rows_from_cur(cur, include_profiles=False)
    total_staked_ton = _round_ton(sum(float(item.get("stake_ton") or 0.0) for item in stakers))
    if total_staked_ton <= 0:
        return False

    changed = False
    for ledger in ledger_rows:
        remaining_ton = _round_ton(float(ledger["deposited_ton"] or 0.0) - float(ledger["distributed_ton"] or 0.0))
        if remaining_ton <= 0:
            continue

        allocated_ton = 0.0
        for index, item in enumerate(stakers):
            user_id = int(item.get("user_id") or 0)
            if user_id <= 0:
                continue
            if index == len(stakers) - 1:
                share_ton = _round_ton(max(0.0, remaining_ton - allocated_ton))
            else:
                share_ton = _round_ton(remaining_ton * (float(item.get("stake_ton") or 0.0) / total_staked_ton))
                allocated_ton = _round_ton(allocated_ton + share_ton)
            if share_ton <= 0:
                continue
            _ensure_staking_account(cur, user_id, item.get("stake_ton"))
            cur.execute(
                """
                UPDATE staking_accounts
                SET fee_accrued_ton = ROUND(COALESCE(fee_accrued_ton, 0) + ?, 6),
                    updated_at = ?
                WHERE user_id = ?
                """,
                (float(share_ton), int(_now()), int(user_id)),
            )

        cur.execute(
            "UPDATE staking_fee_bank_ledger SET distributed_ton = ROUND(COALESCE(distributed_ton, 0) + ?, 6) WHERE id=?",
            (float(remaining_ton), int(ledger["id"])),
        )
        changed = True

    return changed


def get_staking_overview(user_id: int) -> dict:
    user_id = ensure_user(user_id)
    now = _now()
    cached = _OVERVIEW_CACHE.get(int(user_id)) or {}
    if int(cached.get("expires_at") or 0) > now:
        return dict(cached.get("payload") or {})
    snapshot = get_user_staking_snapshot(user_id)
    stakers = _build_staker_rows(limit=None)

    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            ensure_staking_schema(cur)
            account = _sync_account_with_snapshot(cur, user_id, snapshot)
            bank_balance_ton = _select_fee_bank_balance(cur)

    effective_stake_ton = _round_ton(snapshot.get("effective_stake_ton") or 0.0)
    apr_daily_ton = _round_ton(effective_stake_ton * _apr_ratio() / 365.0) if effective_stake_ton > 0 else 0.0
    pending_apr_ton = _round_ton(account.get("apr_accrued_ton") or 0.0)
    pending_fee_ton = 0.0
    pending_total_ton = float(pending_apr_ton)

    anchor_ts = int(account.get("last_claim_at") or 0) or int(account.get("created_at") or now)
    next_claim_at = int(anchor_ts + max(0, int(STAKING_CLAIM_COOLDOWN_SECONDS or 0)))
    cooldown_left = max(0, next_claim_at - now)
    can_claim = cooldown_left <= 0 and pending_apr_ton > 0
    user_rank = next((int(item.get("rank") or 0) for item in stakers if int(item.get("user_id") or 0) == int(user_id)), 0)
    top_limit = max(1, int(STAKING_TOP_LIMIT or 50))

    payload = {
        "enabled": True,
        "apr_percent": float(STAKING_APR_PERCENT or 0.0),
        "claim_cooldown_seconds": int(STAKING_CLAIM_COOLDOWN_SECONDS or 0),
        "base_limit_ton": float(STAKING_BASE_LIMIT_TON or 0.0),
        "current_stake_ton": float(effective_stake_ton),
        "raw_stake_ton": float(snapshot.get("raw_stake_ton") or 0.0),
        "over_limit_ton": float(snapshot.get("over_limit_ton") or 0.0),
        "stake_limit_ton": float(snapshot.get("limit_ton") or 0.0),
        "gift_count": int(snapshot.get("gift_count") or 0),
        "gift_types": int(snapshot.get("gift_types") or 0),
        "games_played": int(snapshot.get("games_played") or 0),
        "daily_earn_ton": float(apr_daily_ton),
        "pending_apr_ton": float(pending_apr_ton),
        "pending_fee_ton": float(pending_fee_ton),
        "pending_total_ton": float(pending_total_ton),
        "claimable_ton": float(pending_apr_ton if can_claim else 0.0),
        "total_earned_ton": float(_round_ton(account.get("total_claimed_ton") or 0.0)),
        "total_apr_earned_ton": float(_round_ton(account.get("total_apr_claimed_ton") or 0.0)),
        "total_fee_earned_ton": float(_round_ton(account.get("total_fee_claimed_ton") or 0.0)),
        "bank_balance_ton": float(bank_balance_ton),
        "can_claim": bool(can_claim),
        "next_claim_at": int(next_claim_at),
        "cooldown_left_seconds": int(cooldown_left),
        "rank": int(user_rank or 0),
        "total_stakers": int(len(stakers)),
        "top": stakers[:top_limit],
    }
    _OVERVIEW_CACHE[int(user_id)] = {
        "expires_at": now + _STAKING_CACHE_TTL_SECONDS,
        "payload": dict(payload),
    }
    return payload


def claim_staking_rewards(user_id: int) -> dict:
    user_id = ensure_user(user_id)
    snapshot = get_user_staking_snapshot(user_id)
    effective_stake_ton = _round_ton(snapshot.get("effective_stake_ton") or 0.0)

    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            ensure_staking_schema(cur)
            account = _sync_account_with_snapshot(cur, user_id, snapshot)

            now = _now()
            anchor_ts = int(account.get("last_claim_at") or 0) or int(account.get("created_at") or now)
            next_claim_at = int(anchor_ts + max(0, int(STAKING_CLAIM_COOLDOWN_SECONDS or 0)))
            cooldown_left = max(0, next_claim_at - now)
            if cooldown_left > 0:
                return {
                    "error": "staking_claim_cooldown",
                    "next_claim_at": int(next_claim_at),
                    "cooldown_left_seconds": int(cooldown_left),
                }

            apr_ton = _round_ton(account.get("apr_accrued_ton") or 0.0)
            fee_share_ton = 0.0
            claim_ton = float(apr_ton)
            if claim_ton <= 0:
                return {"error": "staking_no_rewards"}

            cur.execute(
                "UPDATE users SET balance_ton = ROUND(balance_ton + ?, 6) WHERE id=?",
                (float(claim_ton), int(user_id)),
            )
            cur.execute(
                "INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)",
                (
                    int(user_id),
                    "staking_claim",
                    0,
                    "done",
                    (
                        f"currency=ton;amount_ton={claim_ton};apr_ton={claim_ton};fee_ton=0;"
                        f"effective_stake_ton={effective_stake_ton};raw_stake_ton={_round_ton(snapshot.get('raw_stake_ton') or 0.0)};"
                        f"limit_ton={_round_ton(snapshot.get('limit_ton') or 0.0)}"
                    ),
                    int(now),
                ),
            )
            cur.execute(
                """
                INSERT INTO staking_claims(user_id, claim_ton, apr_ton, fee_ton, effective_stake_ton, raw_stake_ton, limit_ton, created_at)
                VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    int(user_id),
                    float(claim_ton),
                    float(claim_ton),
                    0.0,
                    float(effective_stake_ton),
                    float(_round_ton(snapshot.get("raw_stake_ton") or 0.0)),
                    float(_round_ton(snapshot.get("limit_ton") or 0.0)),
                    int(now),
                ),
            )
            cur.execute(
                """
                UPDATE staking_accounts
                SET last_claim_at=?,
                    last_sync_at=?,
                    last_effective_stake_ton=?,
                    apr_accrued_ton=ROUND(GREATEST(COALESCE(apr_accrued_ton, 0) - ?, 0.0), 6),
                    fee_accrued_ton=0,
                    total_claimed_ton=ROUND(total_claimed_ton + ?, 6),
                    total_apr_claimed_ton=ROUND(total_apr_claimed_ton + ?, 6),
                    total_fee_claimed_ton=ROUND(total_fee_claimed_ton + ?, 6),
                    updated_at=?
                WHERE user_id=?
                """,
                (
                    int(now),
                    int(now),
                    float(effective_stake_ton),
                    float(claim_ton),
                    float(claim_ton),
                    float(claim_ton),
                    0.0,
                    int(now),
                    int(user_id),
                ),
            )

    _invalidate_staking_cache(user_id)
    balances = get_user_balances(user_id)
    overview = get_staking_overview(user_id)
    return {
        "status": "success",
        "claim_ton": float(claim_ton),
        "apr_ton": float(apr_ton),
        "fee_ton": float(fee_share_ton),
        "balance_stars": int(balances.get("stars") or 0),
        "balance_ton": float(balances.get("ton") or 0.0),
        "overview": overview,
    }


def credit_pvp_fee_to_staking_bank(cur, *, round_id, fee_stars=0, fee_ton=0.0, created_at=0, payout_currency="stars"):
    if not bool(STAKING_PVP_FEE_BANK_ENABLED):
        return False
    ensure_staking_schema(cur)
    round_id = int(round_id or 0)
    if round_id <= 0:
        return False
    stars_amount = max(0, int(fee_stars or 0))
    ton_amount = _round_ton(fee_ton or 0.0)
    rate = _stars_per_ton()
    deposited_ton = _round_ton(ton_amount + ((stars_amount / rate) if stars_amount > 0 and rate > 0 else 0.0))
    if deposited_ton <= 0:
        return False
    now = int(created_at or 0) or _now()
    cur.execute(
        sql_insert_or_ignore(
            "staking_fee_bank_ledger",
            (
                "source_type",
                "source_ref",
                "fee_stars",
                "fee_ton",
                "rate_stars_per_ton",
                "deposited_ton",
                "distributed_ton",
                "created_at",
                "meta",
            ),
        ),
        (
            "pvp",
            f"pvp_round:{round_id}",
            int(stars_amount),
            float(ton_amount),
            float(rate),
            float(deposited_ton),
            0.0,
            int(now),
            f"round_id={round_id};payout_currency={str(payout_currency or 'stars')}",
        ),
    )
    if cur.rowcount > 0:
        _distribute_undistributed_fee_bank(cur)
    _invalidate_staking_cache()
    return cur.rowcount > 0
