import base64
import json
import math
import random
import os
import re
import secrets
import sqlite3
import struct
import time
import uuid
import threading
from contextlib import closing

from config import (
    ADMIN_ID,
    MIN_TON_DEPOSIT,
    GIFT_BANK_USERNAME,
    CASES_OPEN_FEE_PERCENT,
    REFERRAL_ACTIVE_REWARD_STEP,
    REFERRAL_ACTIVE_REWARD_TON,
    _normalize_percent,
)
from db_ddl import ddl_auto_pk
from db_runtime import connect_postgresql_runtime, connect_sqlite_runtime, get_database_runtime, is_sqlite_runtime
from db_schema import column_is_not_null as schema_column_is_not_null
from db_schema import has_column as schema_has_column
from db_schema import index_exists as schema_index_exists
from db_schema import table_columns as schema_table_columns
from db_schema import table_exists as schema_table_exists
from db_sql import sql_insert_or_ignore, sql_upsert_key_value

DB = get_database_runtime().sqlite_path

_REFERRAL_ACTIVITY_TX_TYPES = (
    "bet",
    "lucky_bet",
    "crash_bet",
    "pvp_join",
    "pvp_join_nft",
    "case_open_ton",
    "case_open_stars",
    "buy_stars",
)


_SQLITE_WRITE_LOCK = threading.RLock()


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _is_write_sql(sql: str) -> bool:
    sql = str(sql or '').lstrip().upper()
    if not sql:
        return False
    return sql.startswith((
        'INSERT', 'UPDATE', 'DELETE', 'REPLACE', 'ALTER', 'CREATE', 'DROP',
        'BEGIN', 'COMMIT', 'ROLLBACK', 'VACUUM'
    ))


class LockedCursor(sqlite3.Cursor):
    def execute(self, sql, parameters=()):
        conn = self.connection
        if _is_write_sql(sql):
            conn._acquire_write_lock()
        return super().execute(sql, parameters)

    def executemany(self, sql, seq_of_parameters):
        conn = self.connection
        if _is_write_sql(sql):
            conn._acquire_write_lock()
        return super().executemany(sql, seq_of_parameters)

    def executescript(self, sql_script):
        conn = self.connection
        if _is_write_sql(sql_script):
            conn._acquire_write_lock()
        return super().executescript(sql_script)


class LockedConnection(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._holds_write_lock = False

    def _acquire_write_lock(self):
        if not self._holds_write_lock:
            _SQLITE_WRITE_LOCK.acquire()
            self._holds_write_lock = True

    def _release_write_lock(self):
        if self._holds_write_lock:
            self._holds_write_lock = False
            _SQLITE_WRITE_LOCK.release()

    def cursor(self, *args, **kwargs):
        kwargs.setdefault('factory', LockedCursor)
        return super().cursor(*args, **kwargs)

    def execute(self, sql, parameters=()):
        if _is_write_sql(sql):
            self._acquire_write_lock()
        return super().execute(sql, parameters)

    def executemany(self, sql, seq_of_parameters):
        if _is_write_sql(sql):
            self._acquire_write_lock()
        return super().executemany(sql, seq_of_parameters)

    def executescript(self, sql_script):
        if _is_write_sql(sql_script):
            self._acquire_write_lock()
        return super().executescript(sql_script)

    def commit(self):
        try:
            return super().commit()
        finally:
            self._release_write_lock()

    def rollback(self):
        try:
            return super().rollback()
        finally:
            self._release_write_lock()

    def close(self):
        try:
            return super().close()
        finally:
            self._release_write_lock()



def normalize_ton_wallet(wallet):
    return str(wallet or "").strip()


def _crc16_xmodem(data: bytes) -> bytes:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc.to_bytes(2, "big")


def canonical_ton_wallet(wallet):
    wallet = normalize_ton_wallet(wallet)
    if not wallet:
        return ""

    raw_match = re.fullmatch(r"(0|-1):([a-fA-F0-9]{64})", wallet)
    if raw_match:
        return f"{raw_match.group(1)}:{raw_match.group(2).lower()}"

    if not re.fullmatch(r"[A-Za-z0-9_-]{48}", wallet):
        return ""

    padded = wallet.replace("-", "+").replace("_", "/")
    padded += "=" * ((4 - len(padded) % 4) % 4)

    try:
        decoded = base64.b64decode(padded)
    except Exception:
        return ""

    if len(decoded) != 36:
        return ""

    body, checksum = decoded[:-2], decoded[-2:]
    if _crc16_xmodem(body) != checksum:
        return ""

    tag = body[0]
    if (tag & 0x7F) not in {0x11, 0x51}:
        return ""

    workchain = struct.unpack("b", body[1:2])[0]
    account_hex = body[2:].hex()
    return f"{workchain}:{account_hex}"


def display_ton_wallet(wallet, bounceable: bool = False, urlsafe: bool = True):
    wallet = normalize_ton_wallet(wallet)
    if not wallet:
        return ""

    canonical = canonical_ton_wallet(wallet)
    if not canonical:
        return wallet

    workchain_text, account_hex = canonical.split(":", 1)
    workchain = int(workchain_text)
    account = bytes.fromhex(account_hex)
    tag = 0x11 if bounceable else 0x51
    body = bytes([tag]) + struct.pack("b", workchain) + account
    encoded = base64.b64encode(body + _crc16_xmodem(body)).decode()

    if urlsafe:
        encoded = encoded.replace("+", "-").replace("/", "_")

    return encoded


def ton_wallets_equal(left, right):
    left_norm = normalize_ton_wallet(left)
    right_norm = normalize_ton_wallet(right)
    if not left_norm or not right_norm:
        return left_norm == right_norm

    left_canonical = canonical_ton_wallet(left_norm)
    right_canonical = canonical_ton_wallet(right_norm)
    if left_canonical and right_canonical:
        return left_canonical == right_canonical

    return left_norm == right_norm



def connect():
    runtime = get_database_runtime()
    if is_sqlite_runtime(runtime):
        return connect_sqlite_runtime(factory=LockedConnection, row_factory=sqlite3.Row)
    if not str(os.getenv("PGCONNECT_TIMEOUT", "")).strip():
        try:
            timeout_seconds = max(1, int(float(os.getenv("POSTGRES_CONNECT_TIMEOUT_SECONDS", "3"))))
        except Exception:
            timeout_seconds = 3
        os.environ["PGCONNECT_TIMEOUT"] = str(timeout_seconds)
    try:
        retries = max(1, int(float(os.getenv("POSTGRES_CONNECT_RETRIES", "4"))))
    except Exception:
        retries = 4
    try:
        retry_delay = max(0.1, float(os.getenv("POSTGRES_CONNECT_RETRY_DELAY_SECONDS", "0.8")))
    except Exception:
        retry_delay = 0.8

    last_error = None
    for attempt in range(retries):
        try:
            return connect_postgresql_runtime()
        except Exception as exc:
            last_error = exc
            if attempt + 1 >= retries:
                break
            time.sleep(retry_delay)
    raise last_error


def _table_columns(cur, table):
    return schema_table_columns(cur, table)


def _table_exists(cur, table):
    return schema_table_exists(cur, table)


def _index_exists(cur, index_name):
    return schema_index_exists(cur, index_name)


def _has_column(cur, table, column):
    return schema_has_column(cur, table, column)


def _ensure_gift_withdrawals_schema(cur):
    ops = [
        ('source_event_id', "ALTER TABLE gift_withdrawals ADD COLUMN source_event_id INTEGER DEFAULT 0"),
        ('source_ref', "ALTER TABLE gift_withdrawals ADD COLUMN source_ref TEXT DEFAULT ''"),
        ('retry_after_ts', "ALTER TABLE gift_withdrawals ADD COLUMN retry_after_ts INTEGER DEFAULT 0"),
        ('retry_after_seconds', "ALTER TABLE gift_withdrawals ADD COLUMN retry_after_seconds INTEGER DEFAULT 0"),
        ('user_message', "ALTER TABLE gift_withdrawals ADD COLUMN user_message TEXT DEFAULT ''"),
    ]
    for column, sql in ops:
        if not _has_column(cur, 'gift_withdrawals', column):
            cur.execute(sql)


def _ensure_case_open_schema(cur):
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS user_cases(
            id {ddl_auto_pk()},
            user_id BIGINT NOT NULL,
            title TEXT NOT NULL,
            channel_username TEXT DEFAULT '',
            price_ton REAL NOT NULL DEFAULT 0,
            price_stars INTEGER NOT NULL DEFAULT 0,
            total_item_count INTEGER NOT NULL DEFAULT 0,
            remaining_item_count INTEGER NOT NULL DEFAULT 0,
            total_value_ton REAL NOT NULL DEFAULT 0,
            total_value_stars INTEGER NOT NULL DEFAULT 0,
            rtp REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active',
            post_status TEXT DEFAULT 'pending',
            post_error TEXT DEFAULT '',
            post_message_id BIGINT DEFAULT 0,
            created_at INTEGER NOT NULL,
            published_at INTEGER DEFAULT 0,
            last_opened_at INTEGER DEFAULT 0
        )
        """
    )

    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS user_case_items(
            id {ddl_auto_pk()},
            case_id INTEGER NOT NULL,
            item_type TEXT NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0,
            gift_code TEXT DEFAULT '',
            gift_name TEXT DEFAULT '',
            amount_ton REAL NOT NULL DEFAULT 0,
            ton_value REAL NOT NULL DEFAULT 0,
            stars_value INTEGER NOT NULL DEFAULT 0,
            image_url TEXT DEFAULT '',
            display_name TEXT DEFAULT '',
            rarity_weight REAL NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'available',
            won_by BIGINT DEFAULT 0,
            won_at INTEGER DEFAULT 0
        )
        """
    )

    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS user_case_create_intents(
            id {ddl_auto_pk()},
            token TEXT NOT NULL UNIQUE,
            user_id BIGINT NOT NULL,
            title TEXT NOT NULL,
            channel_username TEXT DEFAULT '',
            price_ton REAL NOT NULL DEFAULT 0,
            price_stars INTEGER NOT NULL DEFAULT 0,
            items_json TEXT NOT NULL DEFAULT '[]',
            preview_json TEXT NOT NULL DEFAULT '{{}}',
            fee_stars INTEGER NOT NULL DEFAULT 50,
            status TEXT NOT NULL DEFAULT 'pending',
            error TEXT DEFAULT '',
            created_at INTEGER NOT NULL,
            paid_at INTEGER DEFAULT 0,
            payment_payload TEXT DEFAULT '',
            case_id INTEGER DEFAULT 0
        )
        """
    )

    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS user_case_open_intents(
            id {ddl_auto_pk()},
            token TEXT NOT NULL UNIQUE,
            case_id INTEGER NOT NULL,
            opener_user_id BIGINT NOT NULL,
            owner_user_id BIGINT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'stars',
            price_ton REAL NOT NULL DEFAULT 0,
            price_stars INTEGER NOT NULL DEFAULT 0,
            fee_percent REAL NOT NULL DEFAULT 0,
            fee_stars INTEGER NOT NULL DEFAULT 0,
            fee_ton REAL NOT NULL DEFAULT 0,
            owner_net_stars INTEGER NOT NULL DEFAULT 0,
            owner_net_ton REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            error TEXT DEFAULT '',
            created_at INTEGER NOT NULL,
            paid_at INTEGER DEFAULT 0,
            payment_payload TEXT DEFAULT '',
            open_id INTEGER DEFAULT 0,
            result_json TEXT DEFAULT '{{}}'
        )
        """
    )

    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS user_case_opens(
            id {ddl_auto_pk()},
            case_id INTEGER NOT NULL,
            owner_user_id BIGINT NOT NULL,
            opener_user_id BIGINT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'ton',
            price_ton REAL NOT NULL DEFAULT 0,
            price_stars INTEGER NOT NULL DEFAULT 0,
            won_item_id INTEGER NOT NULL DEFAULT 0,
            won_item_type TEXT DEFAULT '',
            won_gift_code TEXT DEFAULT '',
            won_gift_name TEXT DEFAULT '',
            won_amount_ton REAL NOT NULL DEFAULT 0,
            fair_commit TEXT DEFAULT '',
            fair_seed TEXT DEFAULT '',
            fair_nonce TEXT DEFAULT '',
            fair_roll REAL NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL
        )
        """
    )

    cur.execute("CREATE INDEX IF NOT EXISTS idx_user_cases_status ON user_cases(status, created_at)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_user_case_items_case_status ON user_case_items(case_id, status)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_user_case_intents_token ON user_case_create_intents(token)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_user_case_open_intents_token ON user_case_open_intents(token)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_user_case_opens_case ON user_case_opens(case_id, created_at)")

    ops = [
        ('fee_percent', "ALTER TABLE user_case_opens ADD COLUMN fee_percent REAL NOT NULL DEFAULT 0"),
        ('fee_stars', "ALTER TABLE user_case_opens ADD COLUMN fee_stars INTEGER NOT NULL DEFAULT 0"),
        ('fee_ton', "ALTER TABLE user_case_opens ADD COLUMN fee_ton REAL NOT NULL DEFAULT 0"),
        ('owner_net_stars', "ALTER TABLE user_case_opens ADD COLUMN owner_net_stars INTEGER NOT NULL DEFAULT 0"),
        ('owner_net_ton', "ALTER TABLE user_case_opens ADD COLUMN owner_net_ton REAL NOT NULL DEFAULT 0"),
        ('payment_payload', "ALTER TABLE user_case_opens ADD COLUMN payment_payload TEXT DEFAULT ''"),
        ('fair_commit', "ALTER TABLE user_case_opens ADD COLUMN fair_commit TEXT DEFAULT ''"),
        ('fair_seed', "ALTER TABLE user_case_opens ADD COLUMN fair_seed TEXT DEFAULT ''"),
        ('fair_nonce', "ALTER TABLE user_case_opens ADD COLUMN fair_nonce TEXT DEFAULT ''"),
        ('fair_roll', "ALTER TABLE user_case_opens ADD COLUMN fair_roll REAL NOT NULL DEFAULT 0"),
    ]
    for column, sql in ops:
        if not _has_column(cur, 'user_case_opens', column):
            cur.execute(sql)


def record_pvp_fee_ledger(cur, *, round_id, winner_user_id=0, fee_percent=0.0, fee_stars=0, fee_ton=0.0, bank_type='stars', unique_players=0, created_at=0, meta=''):
    round_id = int(round_id or 0)
    if round_id <= 0:
        return False

    payload = (
        round_id,
        int(winner_user_id or 0),
        max(0.0, float(fee_percent or 0.0)),
        max(0, int(fee_stars or 0)),
        round(float(fee_ton or 0.0), 6),
        str(bank_type or 'stars')[:32],
        max(0, int(unique_players or 0)),
        int(created_at or 0) or int(time.time()),
        str(meta or ''),
    )
    cur.execute(
        sql_insert_or_ignore(
            "pvp_fee_ledger",
            (
                "round_id",
                "winner_user_id",
                "fee_percent",
                "fee_stars",
                "fee_ton",
                "bank_type",
                "unique_players",
                "created_at",
                "meta",
            ),
        ),
        payload,
    )
    cur.execute(
        """
        UPDATE pvp_fee_ledger
        SET winner_user_id=?,
            fee_percent=?,
            fee_stars=?,
            fee_ton=?,
            bank_type=?,
            unique_players=?,
            created_at=?,
            meta=?
        WHERE round_id=?
        """,
        payload[1:] + (round_id,),
    )
    return True


def ensure_user_with_cursor(cur, user_id):
    user_id = int(user_id or 0)
    if user_id <= 0:
        return 0

    row = cur.execute("SELECT id, referral_code FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        cur.execute(
            sql_insert_or_ignore(
                "users",
                ("id", "balance", "balance_ton", "last_daily", "total_win", "created_at", "referral_code", "ton_wallet"),
            ),
            (user_id, 0, 0.0, 0, 0, int(time.time()), _generate_ref_code(), ""),
        )
        row = cur.execute("SELECT id, referral_code FROM users WHERE id=?", (user_id,)).fetchone()

    if row and not row["referral_code"]:
        cur.execute("UPDATE users SET referral_code=? WHERE id=?", (_generate_ref_code(), user_id))

    return user_id


def credit_pvp_fee_to_admin(cur, *, round_id, fee_stars=0, fee_ton=0.0, created_at=0, payout_currency='stars'):
    try:
        admin_user_id = int(str(ADMIN_ID or "").strip())
    except Exception:
        admin_user_id = 0
    if admin_user_id <= 0:
        return False

    now = int(created_at or 0) or int(time.time())
    stars_amount = max(0, int(fee_stars or 0))
    ton_amount = round(float(fee_ton or 0.0), 6)
    if stars_amount <= 0 and ton_amount <= 0:
        return False

    ensure_user_with_cursor(cur, admin_user_id)

    if stars_amount > 0:
        cur.execute(
            "UPDATE users SET balance = balance + ?, total_win = total_win + ? WHERE id=?",
            (stars_amount, stars_amount, admin_user_id),
        )
        cur.execute(
            "INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)",
            (
                admin_user_id,
                'pvp_fee_income_stars',
                stars_amount,
                'done',
                f'round_id={int(round_id or 0)};fee_stars={stars_amount};payout_currency={str(payout_currency or "stars")}',
                now,
            ),
        )

    if ton_amount > 0:
        cur.execute(
            "UPDATE users SET balance_ton = ROUND(balance_ton + ?, 6) WHERE id=?",
            (ton_amount, admin_user_id),
        )
        cur.execute(
            "INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)",
            (
                admin_user_id,
                'pvp_fee_income_ton',
                0,
                'done',
                f'round_id={int(round_id or 0)};currency=ton;amount_ton={ton_amount};fee_ton={ton_amount};payout_currency={str(payout_currency or "ton")}',
                now,
            ),
        )

    return True


def _ensure_pvp_fee_ledger_schema(cur):
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS pvp_fee_ledger(
            id {ddl_auto_pk()},
            round_id INTEGER NOT NULL UNIQUE,
            winner_user_id BIGINT NOT NULL DEFAULT 0,
            fee_percent REAL NOT NULL DEFAULT 0,
            fee_stars INTEGER NOT NULL DEFAULT 0,
            fee_ton REAL NOT NULL DEFAULT 0,
            bank_type TEXT NOT NULL DEFAULT 'stars',
            unique_players INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL DEFAULT 0,
            meta TEXT DEFAULT ''
        )
        """
    )

    if not _table_exists(cur, 'pvp_rounds'):
        return

    columns = {row[1] for row in _table_columns(cur, 'pvp_rounds')}
    if 'id' not in columns or 'status' not in columns:
        return

    select_parts = ['id']
    for name in ('winner_user_id', 'fee_percent', 'fee_stars', 'finished_at', 'result_meta'):
        if name in columns:
            select_parts.append(name)

    rows = cur.execute(
        f"""
        SELECT {', '.join(select_parts)}
        FROM pvp_rounds
        WHERE status='finished'
          AND id NOT IN (SELECT round_id FROM pvp_fee_ledger)
        """
    ).fetchall()
    for row in rows:
        result_meta = _parse_json(row['result_meta'], {}) if 'result_meta' in columns else {}
        record_pvp_fee_ledger(
            cur,
            round_id=int(row['id']),
            winner_user_id=int((row['winner_user_id'] if 'winner_user_id' in columns else 0) or result_meta.get('winner_user_id') or 0),
            fee_percent=float((row['fee_percent'] if 'fee_percent' in columns else 0.0) or 0.0),
            fee_stars=int((row['fee_stars'] if 'fee_stars' in columns else 0) or result_meta.get('fee_stars') or 0),
            fee_ton=round(float(result_meta.get('fee_ton') or 0.0), 6),
            bank_type=str(result_meta.get('bank_type') or 'stars'),
            unique_players=int(result_meta.get('unique_players') or 0),
            created_at=int((row['finished_at'] if 'finished_at' in columns else 0) or 0),
            meta=f"source=backfill;status=finished;round_id={int(row['id'])}",
        )


def _ensure_double_entry_ledger_schema(cur):
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS double_entry_ledger(
            id {ddl_auto_pk()},
            entry_key TEXT NOT NULL,
            entry_group TEXT NOT NULL DEFAULT '',
            currency TEXT NOT NULL DEFAULT 'ton',
            user_id BIGINT NOT NULL DEFAULT 0,
            counterparty_user_id BIGINT NOT NULL DEFAULT 0,
            amount REAL NOT NULL DEFAULT 0,
            reference_type TEXT DEFAULT '',
            reference_id BIGINT NOT NULL DEFAULT 0,
            meta TEXT DEFAULT '',
            created_at INTEGER NOT NULL DEFAULT 0
        )
        """
    )


def _record_double_entry_transfer_with_cursor(
    cur,
    *,
    from_user_id,
    to_user_id,
    amount,
    currency='ton',
    entry_group='',
    reference_type='',
    reference_id=0,
    meta='',
    created_at=0,
    entry_key='',
):
    _ensure_double_entry_ledger_schema(cur)
    amount_value = round(float(amount or 0.0), 6)
    if amount_value <= 0:
        return ''
    normalized_currency = 'ton' if str(currency or '').strip().lower() == 'ton' else 'stars'
    now = int(created_at or 0) or int(time.time())
    transfer_key = str(entry_key or '').strip() or f"{now}:{secrets.token_hex(8)}"
    source_user_id = int(from_user_id or 0)
    target_user_id = int(to_user_id or 0)
    base = (
        transfer_key,
        str(entry_group or '').strip(),
        normalized_currency,
        str(reference_type or '').strip(),
        int(reference_id or 0),
        str(meta or ''),
        now,
    )
    cur.execute(
        """
        INSERT INTO double_entry_ledger(
            entry_key, entry_group, currency, user_id, counterparty_user_id, amount,
            reference_type, reference_id, meta, created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?)
        """,
        base[:3] + (source_user_id, target_user_id, -amount_value) + base[3:],
    )
    cur.execute(
        """
        INSERT INTO double_entry_ledger(
            entry_key, entry_group, currency, user_id, counterparty_user_id, amount,
            reference_type, reference_id, meta, created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?)
        """,
        base[:3] + (target_user_id, source_user_id, amount_value) + base[3:],
    )
    return transfer_key


def record_double_entry_transfer(
    cur=None,
    *,
    from_user_id,
    to_user_id,
    amount,
    currency='ton',
    entry_group='',
    reference_type='',
    reference_id=0,
    meta='',
    created_at=0,
    entry_key='',
):
    if cur is not None:
        return _record_double_entry_transfer_with_cursor(
            cur,
            from_user_id=from_user_id,
            to_user_id=to_user_id,
            amount=amount,
            currency=currency,
            entry_group=entry_group,
            reference_type=reference_type,
            reference_id=reference_id,
            meta=meta,
            created_at=created_at,
            entry_key=entry_key,
        )

    with closing(connect()) as conn:
        with immediate_transaction(conn) as tx_cur:
            return _record_double_entry_transfer_with_cursor(
                tx_cur,
                from_user_id=from_user_id,
                to_user_id=to_user_id,
                amount=amount,
                currency=currency,
                entry_group=entry_group,
                reference_type=reference_type,
                reference_id=reference_id,
                meta=meta,
                created_at=created_at,
                entry_key=entry_key,
            )


def _init_postgresql_core_schema(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users(
            id BIGINT PRIMARY KEY,
            balance INTEGER DEFAULT 0,
            balance_ton REAL DEFAULT 0,
            last_daily INTEGER DEFAULT 0,
            total_win INTEGER DEFAULT 0,
            created_at INTEGER DEFAULT 0,
            referrer_id BIGINT DEFAULT NULL,
            referral_code TEXT DEFAULT '',
            referral_earnings INTEGER DEFAULT 0,
            referrals_count INTEGER DEFAULT 0,
            referral_rewarded_steps INTEGER DEFAULT 0,
            last_spin_at INTEGER DEFAULT 0,
            last_invoice_at INTEGER DEFAULT 0,
            last_withdraw_at INTEGER DEFAULT 0,
            ton_wallet TEXT DEFAULT '',
            username TEXT DEFAULT '',
            first_name TEXT DEFAULT '',
            last_name TEXT DEFAULT '',
            photo_url TEXT DEFAULT '',
            tg_updated_at INTEGER DEFAULT 0,
            welcome_sent INTEGER DEFAULT 0
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS app_meta(
            key TEXT PRIMARY KEY,
            value TEXT DEFAULT ''
        )
        """
    )

    for ddl in (
        f"""
        CREATE TABLE IF NOT EXISTS double_entry_ledger(
            id {ddl_auto_pk()},
            entry_key TEXT NOT NULL,
            entry_group TEXT NOT NULL DEFAULT '',
            currency TEXT NOT NULL DEFAULT 'ton',
            user_id BIGINT NOT NULL DEFAULT 0,
            counterparty_user_id BIGINT NOT NULL DEFAULT 0,
            amount REAL NOT NULL DEFAULT 0,
            reference_type TEXT DEFAULT '',
            reference_id BIGINT NOT NULL DEFAULT 0,
            meta TEXT DEFAULT '',
            created_at INTEGER NOT NULL DEFAULT 0
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS feed(
            id {ddl_auto_pk()},
            user_id BIGINT,
            multiplier REAL,
            win INTEGER,
            created INTEGER
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS transactions(
            id {ddl_auto_pk()},
            user_id BIGINT NOT NULL,
            type TEXT NOT NULL,
            amount INTEGER NOT NULL,
            status TEXT NOT NULL,
            meta TEXT DEFAULT '',
            created_at INTEGER NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS withdraw_requests(
            id {ddl_auto_pk()},
            user_id BIGINT NOT NULL,
            amount INTEGER NOT NULL,
            wallet TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL,
            processed_at INTEGER DEFAULT 0,
            processed_by BIGINT DEFAULT NULL,
            note TEXT DEFAULT '',
            fee_amount INTEGER DEFAULT 0,
            amount_ton REAL DEFAULT 0,
            fee_ton REAL DEFAULT 0,
            source_amount_stars INTEGER DEFAULT 0,
            source_fee_stars INTEGER DEFAULT 0,
            source_currency TEXT DEFAULT 'ton'
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS ton_invoices(
            id {ddl_auto_pk()},
            user_id BIGINT NOT NULL,
            invoice_id TEXT NOT NULL UNIQUE,
            amount_ton REAL NOT NULL,
            amount_nano TEXT NOT NULL,
            stars_credit INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            payment_link TEXT NOT NULL,
            pay_to_address TEXT DEFAULT '',
            paid_by_address TEXT DEFAULT '',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            credited_at INTEGER DEFAULT 0,
            credit_tx_id INTEGER DEFAULT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS gift_inventory(
            id {ddl_auto_pk()},
            user_id BIGINT NOT NULL,
            gift_code TEXT NOT NULL,
            gift_name TEXT NOT NULL,
            qty INTEGER NOT NULL DEFAULT 0,
            stars_value INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(user_id, gift_code)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS gift_requests(
            id {ddl_auto_pk()},
            user_id BIGINT NOT NULL,
            gift_code TEXT NOT NULL,
            gift_name TEXT NOT NULL,
            qty INTEGER NOT NULL DEFAULT 1,
            stars_value INTEGER NOT NULL DEFAULT 0,
            source_bot TEXT DEFAULT '@bankludki',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL,
            processed_at INTEGER DEFAULT 0,
            processed_by BIGINT DEFAULT NULL,
            note TEXT DEFAULT ''
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS gift_sync_events(
            id {ddl_auto_pk()},
            event_key TEXT NOT NULL UNIQUE,
            user_id BIGINT NOT NULL,
            sender_peer TEXT DEFAULT '',
            gift_code TEXT NOT NULL,
            gift_name TEXT NOT NULL,
            qty INTEGER NOT NULL DEFAULT 1,
            stars_value INTEGER NOT NULL DEFAULT 0,
            source_bot TEXT DEFAULT '@bankludki',
            fragment_url TEXT DEFAULT '',
            fragment_slug TEXT DEFAULT '',
            event_payload TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'credited',
            created_at INTEGER NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS gift_withdrawals(
            id {ddl_auto_pk()},
            user_id BIGINT NOT NULL,
            gift_code TEXT NOT NULL,
            gift_name TEXT NOT NULL,
            qty INTEGER NOT NULL DEFAULT 1,
            fee_stars INTEGER NOT NULL DEFAULT 30,
            status TEXT NOT NULL DEFAULT 'pending',
            transfer_stars INTEGER NOT NULL DEFAULT 0,
            target_peer TEXT DEFAULT '',
            note TEXT DEFAULT '',
            created_at INTEGER NOT NULL,
            processed_at INTEGER DEFAULT 0,
            tx_hash TEXT DEFAULT '',
            error TEXT DEFAULT '',
            source_event_id INTEGER DEFAULT 0,
            source_ref TEXT DEFAULT '',
            retry_after_ts INTEGER DEFAULT 0,
            retry_after_seconds INTEGER DEFAULT 0,
            user_message TEXT DEFAULT ''
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS gift_withdraw_payment_intents(
            id {ddl_auto_pk()},
            token TEXT NOT NULL UNIQUE,
            user_id BIGINT NOT NULL,
            gift_code TEXT NOT NULL,
            gift_name TEXT NOT NULL,
            qty INTEGER NOT NULL DEFAULT 1,
            fee_stars INTEGER NOT NULL DEFAULT 25,
            message_text TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL,
            paid_at INTEGER DEFAULT 0,
            payment_payload TEXT DEFAULT ''
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS crash_user_settings(
            user_id BIGINT PRIMARY KEY,
            auto_cashout_value REAL NOT NULL DEFAULT 1.0,
            auto_cashout_enabled INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS crash_round_events(
            id {ddl_auto_pk()},
            user_id BIGINT NOT NULL,
            round_id INTEGER NOT NULL,
            currency TEXT NOT NULL DEFAULT 'stars',
            bet_stars INTEGER NOT NULL DEFAULT 0,
            bet_ton REAL NOT NULL DEFAULT 0,
            payout_stars INTEGER NOT NULL DEFAULT 0,
            payout_ton REAL NOT NULL DEFAULT 0,
            crash_point REAL NOT NULL DEFAULT 1.0,
            result TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS crash_round_history(
            round_id BIGINT PRIMARY KEY,
            crash_point REAL NOT NULL DEFAULT 1.0,
            result TEXT NOT NULL DEFAULT 'empty',
            created_at INTEGER NOT NULL,
            total_bet_stars INTEGER NOT NULL DEFAULT 0,
            total_bet_ton REAL NOT NULL DEFAULT 0,
            total_payout_stars INTEGER NOT NULL DEFAULT 0,
            total_payout_ton REAL NOT NULL DEFAULT 0,
            has_bets INTEGER NOT NULL DEFAULT 0
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS gift_price_cache(
            id {ddl_auto_pk()},
            gift_key TEXT NOT NULL UNIQUE,
            gift_name TEXT NOT NULL,
            fragment_slug TEXT DEFAULT '',
            fragment_url TEXT DEFAULT '',
            stars_value INTEGER NOT NULL DEFAULT 0,
            ton_value REAL NOT NULL DEFAULT 0,
            source TEXT NOT NULL DEFAULT 'unknown',
            raw_payload TEXT DEFAULT '',
            updated_at INTEGER NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS media_cache(
            id {ddl_auto_pk()},
            cache_key TEXT NOT NULL UNIQUE,
            media_kind TEXT NOT NULL DEFAULT '',
            owner_user_id BIGINT NOT NULL DEFAULT 0,
            source_url TEXT DEFAULT '',
            content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
            body BYTEA,
            size_bytes INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS pvp_fee_ledger(
            id {ddl_auto_pk()},
            round_id INTEGER NOT NULL UNIQUE,
            winner_user_id INTEGER NOT NULL DEFAULT 0,
            fee_percent REAL NOT NULL DEFAULT 0,
            fee_stars INTEGER NOT NULL DEFAULT 0,
            fee_ton REAL NOT NULL DEFAULT 0,
            bank_type TEXT NOT NULL DEFAULT 'stars',
            unique_players INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL DEFAULT 0,
            meta TEXT DEFAULT ''
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS referrals(
            id {ddl_auto_pk()},
            referrer_id INTEGER NOT NULL,
            referred_id INTEGER NOT NULL UNIQUE,
            bonus_amount INTEGER DEFAULT 0,
            created_at INTEGER NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS device_links(
            id {ddl_auto_pk()},
            user_id INTEGER NOT NULL,
            fingerprint TEXT NOT NULL,
            ip_address TEXT DEFAULT '',
            user_agent TEXT DEFAULT '',
            first_seen INTEGER NOT NULL,
            last_seen INTEGER NOT NULL,
            UNIQUE(user_id, fingerprint)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS abuse_events(
            id {ddl_auto_pk()},
            user_id INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            score INTEGER DEFAULT 0,
            meta TEXT DEFAULT '',
            created_at INTEGER NOT NULL
        )
        """,
    ):
        cur.execute(ddl)


def _ensure_postgresql_compat_functions(cur):
    ddl = """
        CREATE OR REPLACE FUNCTION public.round(double precision, integer)
        RETURNS double precision
        LANGUAGE SQL
        IMMUTABLE
        AS $$
            SELECT pg_catalog.round($1::numeric, $2)::double precision
        $$;
        """
    last_error = None
    for _ in range(3):
        try:
            cur.execute(ddl)
            return
        except Exception as exc:
            last_error = exc
            if "tuple concurrently updated" not in str(exc).lower():
                raise
            time.sleep(0.05)
    if last_error:
        raise last_error


def _ensure_postgresql_core_columns(cur):
    statements = [
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS referrer_id BIGINT DEFAULT NULL",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_code TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_earnings INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS referrals_count INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_rewarded_steps INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_spin_at INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_invoice_at INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_withdraw_at INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS ton_wallet TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS username TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS first_name TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_name TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS photo_url TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS tg_updated_at INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS balance_ton REAL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS welcome_sent INTEGER DEFAULT 0",
        "ALTER TABLE withdraw_requests ADD COLUMN IF NOT EXISTS processed_at INTEGER DEFAULT 0",
        "ALTER TABLE withdraw_requests ADD COLUMN IF NOT EXISTS processed_by BIGINT DEFAULT NULL",
        "ALTER TABLE withdraw_requests ADD COLUMN IF NOT EXISTS note TEXT DEFAULT ''",
        "ALTER TABLE withdraw_requests ADD COLUMN IF NOT EXISTS fee_amount INTEGER DEFAULT 0",
        "ALTER TABLE withdraw_requests ADD COLUMN IF NOT EXISTS amount_ton REAL DEFAULT 0",
        "ALTER TABLE withdraw_requests ADD COLUMN IF NOT EXISTS fee_ton REAL DEFAULT 0",
        "ALTER TABLE withdraw_requests ADD COLUMN IF NOT EXISTS source_amount_stars INTEGER DEFAULT 0",
        "ALTER TABLE withdraw_requests ADD COLUMN IF NOT EXISTS source_fee_stars INTEGER DEFAULT 0",
        "ALTER TABLE withdraw_requests ADD COLUMN IF NOT EXISTS source_currency TEXT DEFAULT 'ton'",
        "ALTER TABLE ton_invoices ADD COLUMN IF NOT EXISTS credited_at INTEGER DEFAULT 0",
        "ALTER TABLE ton_invoices ADD COLUMN IF NOT EXISTS credit_tx_id INTEGER DEFAULT NULL",
        "ALTER TABLE gift_inventory ADD COLUMN IF NOT EXISTS gift_code TEXT DEFAULT ''",
        "ALTER TABLE gift_inventory ADD COLUMN IF NOT EXISTS gift_name TEXT DEFAULT ''",
        "ALTER TABLE gift_inventory ADD COLUMN IF NOT EXISTS qty INTEGER DEFAULT 0",
        "ALTER TABLE gift_inventory ADD COLUMN IF NOT EXISTS stars_value INTEGER DEFAULT 0",
        "ALTER TABLE gift_inventory ADD COLUMN IF NOT EXISTS created_at INTEGER DEFAULT 0",
        "ALTER TABLE gift_inventory ADD COLUMN IF NOT EXISTS updated_at INTEGER DEFAULT 0",
        "ALTER TABLE gift_requests ADD COLUMN IF NOT EXISTS gift_code TEXT DEFAULT ''",
        "ALTER TABLE gift_requests ADD COLUMN IF NOT EXISTS gift_name TEXT DEFAULT ''",
        "ALTER TABLE gift_requests ADD COLUMN IF NOT EXISTS qty INTEGER DEFAULT 1",
        "ALTER TABLE gift_requests ADD COLUMN IF NOT EXISTS stars_value INTEGER DEFAULT 0",
        "ALTER TABLE gift_requests ADD COLUMN IF NOT EXISTS source_bot TEXT DEFAULT '@bankludki'",
        "ALTER TABLE gift_requests ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'pending'",
        "ALTER TABLE gift_requests ADD COLUMN IF NOT EXISTS created_at INTEGER DEFAULT 0",
        "ALTER TABLE gift_requests ADD COLUMN IF NOT EXISTS processed_at INTEGER DEFAULT 0",
        "ALTER TABLE gift_requests ADD COLUMN IF NOT EXISTS processed_by BIGINT DEFAULT NULL",
        "ALTER TABLE gift_requests ADD COLUMN IF NOT EXISTS note TEXT DEFAULT ''",
        "ALTER TABLE gift_sync_events ADD COLUMN IF NOT EXISTS event_key TEXT DEFAULT ''",
        "ALTER TABLE gift_sync_events ADD COLUMN IF NOT EXISTS user_id BIGINT DEFAULT 0",
        "ALTER TABLE gift_sync_events ADD COLUMN IF NOT EXISTS sender_peer TEXT DEFAULT ''",
        "ALTER TABLE gift_sync_events ADD COLUMN IF NOT EXISTS gift_code TEXT DEFAULT ''",
        "ALTER TABLE gift_sync_events ADD COLUMN IF NOT EXISTS gift_name TEXT DEFAULT ''",
        "ALTER TABLE gift_sync_events ADD COLUMN IF NOT EXISTS qty INTEGER DEFAULT 1",
        "ALTER TABLE gift_sync_events ADD COLUMN IF NOT EXISTS stars_value INTEGER DEFAULT 0",
        "ALTER TABLE gift_sync_events ADD COLUMN IF NOT EXISTS source_bot TEXT DEFAULT '@bankludki'",
        "ALTER TABLE gift_sync_events ADD COLUMN IF NOT EXISTS fragment_url TEXT DEFAULT ''",
        "ALTER TABLE gift_sync_events ADD COLUMN IF NOT EXISTS fragment_slug TEXT DEFAULT ''",
        "ALTER TABLE gift_sync_events ADD COLUMN IF NOT EXISTS event_payload TEXT DEFAULT ''",
        "ALTER TABLE gift_sync_events ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'credited'",
        "ALTER TABLE gift_sync_events ADD COLUMN IF NOT EXISTS created_at INTEGER DEFAULT 0",
        "ALTER TABLE gift_withdrawals ADD COLUMN IF NOT EXISTS source_event_id INTEGER DEFAULT 0",
        "ALTER TABLE gift_withdrawals ADD COLUMN IF NOT EXISTS source_ref TEXT DEFAULT ''",
        "ALTER TABLE gift_withdrawals ADD COLUMN IF NOT EXISTS retry_after_ts INTEGER DEFAULT 0",
        "ALTER TABLE gift_withdrawals ADD COLUMN IF NOT EXISTS retry_after_seconds INTEGER DEFAULT 0",
        "ALTER TABLE gift_withdrawals ADD COLUMN IF NOT EXISTS user_message TEXT DEFAULT ''",
        "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN IF NOT EXISTS token TEXT DEFAULT ''",
        "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN IF NOT EXISTS user_id BIGINT DEFAULT 0",
        "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN IF NOT EXISTS nonce TEXT DEFAULT ''",
        "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN IF NOT EXISTS gift_code TEXT DEFAULT ''",
        "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN IF NOT EXISTS gift_name TEXT DEFAULT ''",
        "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN IF NOT EXISTS qty INTEGER DEFAULT 1",
        "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN IF NOT EXISTS fee_stars INTEGER DEFAULT 25",
        "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN IF NOT EXISTS message_text TEXT DEFAULT ''",
        "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN IF NOT EXISTS note TEXT DEFAULT ''",
        "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'pending'",
        "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN IF NOT EXISTS created_at INTEGER DEFAULT 0",
        "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN IF NOT EXISTS paid_at INTEGER DEFAULT 0",
        "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN IF NOT EXISTS payment_payload TEXT DEFAULT ''",
        "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN IF NOT EXISTS payload TEXT DEFAULT ''",
        "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN IF NOT EXISTS request_id INTEGER DEFAULT 0",
        "ALTER TABLE gift_price_cache ADD COLUMN IF NOT EXISTS gift_key TEXT DEFAULT ''",
        "ALTER TABLE gift_price_cache ADD COLUMN IF NOT EXISTS gift_name TEXT DEFAULT ''",
        "ALTER TABLE gift_price_cache ADD COLUMN IF NOT EXISTS fragment_slug TEXT DEFAULT ''",
        "ALTER TABLE gift_price_cache ADD COLUMN IF NOT EXISTS fragment_url TEXT DEFAULT ''",
        "ALTER TABLE gift_price_cache ADD COLUMN IF NOT EXISTS stars_value INTEGER DEFAULT 0",
        "ALTER TABLE gift_price_cache ADD COLUMN IF NOT EXISTS ton_value REAL DEFAULT 0",
        "ALTER TABLE gift_price_cache ADD COLUMN IF NOT EXISTS source TEXT DEFAULT 'unknown'",
        "ALTER TABLE gift_price_cache ADD COLUMN IF NOT EXISTS raw_payload TEXT DEFAULT ''",
        "ALTER TABLE gift_price_cache ADD COLUMN IF NOT EXISTS updated_at INTEGER DEFAULT 0",
        "ALTER TABLE media_cache ADD COLUMN IF NOT EXISTS cache_key TEXT DEFAULT ''",
        "ALTER TABLE media_cache ADD COLUMN IF NOT EXISTS media_kind TEXT DEFAULT ''",
        "ALTER TABLE media_cache ADD COLUMN IF NOT EXISTS owner_user_id BIGINT DEFAULT 0",
        "ALTER TABLE media_cache ADD COLUMN IF NOT EXISTS source_url TEXT DEFAULT ''",
        "ALTER TABLE media_cache ADD COLUMN IF NOT EXISTS content_type TEXT DEFAULT 'application/octet-stream'",
        "ALTER TABLE media_cache ADD COLUMN IF NOT EXISTS body BYTEA",
        "ALTER TABLE media_cache ADD COLUMN IF NOT EXISTS size_bytes INTEGER DEFAULT 0",
        "ALTER TABLE media_cache ADD COLUMN IF NOT EXISTS updated_at INTEGER DEFAULT 0",
        "ALTER TABLE referrals ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'pending'",
        "ALTER TABLE referrals ADD COLUMN IF NOT EXISTS risk_flags TEXT DEFAULT ''",
        "ALTER TABLE referrals ADD COLUMN IF NOT EXISTS review_reason TEXT DEFAULT ''",
        "ALTER TABLE referrals ADD COLUMN IF NOT EXISTS activated_at INTEGER DEFAULT 0",
    ]
    for sql in statements:
        cur.execute(sql)


def _ensure_postgresql_bigint_columns(cur):
    bigint_columns = {
        "users": ("id", "referrer_id"),
        "feed": ("user_id",),
        "transactions": ("user_id",),
        "withdraw_requests": ("user_id", "processed_by"),
        "ton_invoices": ("user_id",),
        "gift_inventory": ("user_id",),
        "gift_requests": ("user_id", "processed_by"),
        "gift_sync_events": ("user_id",),
        "gift_withdrawals": ("user_id",),
        "gift_withdraw_payment_intents": ("user_id",),
        "crash_user_settings": ("user_id",),
        "crash_round_events": ("user_id",),
        "referrals": ("referrer_id", "referred_id"),
        "device_links": ("user_id",),
        "abuse_events": ("user_id",),
        "pvp_fee_ledger": ("winner_user_id",),
        "pvp_rounds": ("winner_user_id",),
        "pvp_entries": ("user_id",),
        "user_cases": ("user_id", "post_message_id"),
        "user_case_items": ("won_by",),
        "user_case_create_intents": ("user_id",),
        "user_case_open_intents": ("opener_user_id", "owner_user_id"),
        "user_case_opens": ("owner_user_id", "opener_user_id"),
        "nft_store_items": ("source_user_id", "buyer_user_id"),
        "staking_accounts": ("user_id",),
        "staking_claims": ("user_id",),
    }
    for table, columns in bigint_columns.items():
        if not _table_exists(cur, table):
            continue
        existing_columns = {row[1] for row in _table_columns(cur, table)}
        for column in columns:
            if column not in existing_columns:
                continue
            cur.execute(
                """
                SELECT data_type
                FROM information_schema.columns
                WHERE table_schema='public' AND table_name=%s AND column_name=%s
                """,
                (table, column),
            )
            row = cur.fetchone()
            data_type = str((row[0] if row else "") or "").strip().lower()
            if data_type == "bigint":
                continue
            cur.execute(
                f"ALTER TABLE {_quote_ident(table)} ALTER COLUMN {_quote_ident(column)} TYPE BIGINT "
                f"USING {_quote_ident(column)}::bigint"
            )


def _ensure_postgresql_core_indexes(cur):
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_referral_code ON users(referral_code)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_gift_inventory_user_code ON gift_inventory(user_id, gift_code)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_gift_requests_user_status ON gift_requests(user_id, status)")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_gift_sync_events_event_key ON gift_sync_events(event_key)")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_gift_price_cache_key ON gift_price_cache(gift_key)")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_media_cache_key ON media_cache(cache_key)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_media_cache_kind_owner ON media_cache(media_kind, owner_user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_transactions_user_id ON transactions(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_feed_created ON feed(created)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_withdraw_requests_status ON withdraw_requests(status)")
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_gift_withdraw_payment_intents_token "
        "ON gift_withdraw_payment_intents(token)"
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_gift_withdraw_payment_intents_user_status ON gift_withdraw_payment_intents(user_id, status)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_ton_invoices_user_status ON ton_invoices(user_id, status)")
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_ton_invoices_invoice_id "
        "ON ton_invoices(invoice_id)"
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_crash_round_events_user_round ON crash_round_events(user_id, round_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_crash_round_history_created ON crash_round_history(created_at DESC, round_id DESC)")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_referrals_referred_id ON referrals(referred_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_referrals_referrer_status ON referrals(referrer_id, status)")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_device_links_user_fingerprint ON device_links(user_id, fingerprint)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_device_links_fingerprint ON device_links(fingerprint)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_abuse_events_user_type ON abuse_events(user_id, event_type)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_pvp_fee_ledger_created_at ON pvp_fee_ledger(created_at DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_pvp_fee_ledger_winner_user_id ON pvp_fee_ledger(winner_user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_double_entry_ledger_entry_key ON double_entry_ledger(entry_key)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_double_entry_ledger_user_id ON double_entry_ledger(user_id, created_at DESC)")


def _column_is_not_null(cur, table, column):
    return schema_column_is_not_null(cur, table, column)


def _get_meta(cur, key, default=''):
    row = cur.execute("SELECT value FROM app_meta WHERE key=?", (str(key),)).fetchone()
    if not row:
        return default
    return str(row[0] or default)


def _set_meta(cur, key, value):
    cur.execute(
        sql_upsert_key_value("app_meta", "key", "value"),
        (str(key), str(value)),
    )


def _parse_meta_pairs(meta: str):
    result = {}
    for chunk in str(meta or '').split(';'):
        if '=' not in chunk:
            continue
        key, value = chunk.split('=', 1)
        key = str(key or '').strip()
        if not key:
            continue
        result[key] = str(value or '').strip()
    return result


def _parse_json(value, default=None):
    if default is None:
        default = {}
    if value in (None, ''):
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except Exception:
        return default


def _safe_int(value, default=0):
    try:
        return int(float(value))
    except Exception:
        return int(default)


def _safe_float(value, default=0.0):
    try:
        return float(value)
    except Exception:
        return float(default)


def _round_ton(value):
    return round(float(value or 0.0), 6)


def _round_stars_to_ton(stars_amount, stars_rate):
    stars_rate = _safe_float(stars_rate, 0.0)
    if stars_rate <= 0:
        return 0.0
    return _round_ton(float(stars_amount or 0) / stars_rate)


def _round_ton_to_stars(ton_amount, stars_rate):
    stars_rate = _safe_float(stars_rate, 0.0)
    if stars_rate <= 0:
        return 0
    return max(0, int(round(float(ton_amount or 0.0) * stars_rate)))


def _case_open_fee_percent():
    return max(0.0, _normalize_percent(CASES_OPEN_FEE_PERCENT))


def _case_open_fee_stars(price_stars, fee_percent=None):
    gross = max(0, _safe_int(price_stars, 0))
    fee_percent = _case_open_fee_percent() if fee_percent is None else max(0.0, _normalize_percent(fee_percent))
    if gross <= 0 or fee_percent <= 0:
        return 0
    return max(0, min(gross, max(1, int(math.ceil(gross * fee_percent)))))


def _case_open_fee_ton(price_ton, fee_percent=None):
    gross = max(0.0, _round_ton(price_ton))
    fee_percent = _case_open_fee_percent() if fee_percent is None else max(0.0, _normalize_percent(fee_percent))
    return max(0.0, min(gross, _round_ton(gross * fee_percent)))


def _extract_ton_balance_from_history(cur, user_id, stars_rate):
    user_id = int(user_id)
    ton_balance = 0.0

    try:
        row = cur.execute(
            "SELECT COALESCE(SUM(amount_ton), 0) FROM ton_invoices WHERE user_id=? AND credited_at>0",
            (user_id,),
        ).fetchone()
        ton_balance += _safe_float(row[0] if row else 0.0)
    except Exception:
        pass

    try:
        rows = cur.execute(
            "SELECT currency, bet_ton, payout_ton, result FROM crash_round_events WHERE user_id=?",
            (user_id,),
        ).fetchall()
        for row in rows:
            if str(row['currency'] or '') != 'ton':
                continue
            ton_balance -= _safe_float(row['bet_ton'])
            ton_balance += _safe_float(row['payout_ton'])
    except Exception:
        pass

    try:
        rows = cur.execute(
            "SELECT meta, type, amount, status FROM transactions WHERE user_id=? ORDER BY id ASC",
            (user_id,),
        ).fetchall()
        seen_paid_invoices = set()
        for row in rows:
            tx_type = str(row['type'] or '')
            status = str(row['status'] or '').lower()
            if status in {'rejected', 'cancelled', 'failed'}:
                continue
            meta = _parse_meta_pairs(row['meta'])
            if tx_type == 'deposit_ton':
                invoice_id = meta.get('invoice')
                if invoice_id:
                    if invoice_id in seen_paid_invoices:
                        continue
                    seen_paid_invoices.add(invoice_id)
                # deposit already counted via ton_invoices when available
                continue
            explicit_ton = None
            if 'amount_ton' in meta:
                explicit_ton = _safe_float(meta.get('amount_ton'))
            elif 'credited_ton' in meta:
                explicit_ton = _safe_float(meta.get('credited_ton'))
            elif 'payout_ton' in meta:
                explicit_ton = _safe_float(meta.get('payout_ton'))
            elif 'win_ton' in meta:
                explicit_ton = _safe_float(meta.get('win_ton'))
            elif 'bet_ton' in meta:
                explicit_ton = _safe_float(meta.get('bet_ton'))
            elif 'ton' in meta and tx_type in {'promo'}:
                explicit_ton = _safe_float(meta.get('ton'))

            meta_currency = str(meta.get('currency') or '')
            if meta_currency == 'ton' or tx_type in {'convert_to_ton_credit', 'withdraw_request_ton', 'withdraw_refund_ton', 'promo_ton'}:
                sign = 1.0
                if explicit_ton is None:
                    explicit_ton = _safe_float(row['amount'])
                if explicit_ton < 0:
                    ton_balance += explicit_ton
                else:
                    if tx_type in {'bet', 'lucky_bet', 'crash_bet', 'pvp_join', 'withdraw_request_ton'}:
                        sign = -1.0
                    if _safe_float(row['amount']) < 0 and tx_type not in {'withdraw_refund_ton'}:
                        sign = -1.0
                    ton_balance += sign * abs(explicit_ton)
            elif tx_type == 'promo':
                ton_reward = _safe_float(meta.get('ton'))
                if ton_reward > 0:
                    ton_balance += ton_reward
    except Exception:
        pass

    try:
        rows = cur.execute(
            "SELECT * FROM pvp_rounds WHERE status='finished'"
        ).fetchall()
        for round_row in rows:
            result_meta = _parse_json(round_row['result_meta'], {})
            winner_user_id = _safe_int(result_meta.get('winner_user_id'))
            entries = cur.execute(
                "SELECT user_id, currency, amount_stars, amount_ton FROM pvp_entries WHERE round_id=?",
                (int(round_row['id']),),
            ).fetchall()
            if not entries:
                continue
            bank_type = str(result_meta.get('bank_type') or '')
            if bank_type not in {'ton', 'mixed'}:
                continue
            if user_id == winner_user_id:
                credited_ton = _safe_float((result_meta.get('display_payout') or {}).get('ton'))
                if credited_ton > 0:
                    ton_balance += credited_ton
            for entry in entries:
                if int(entry['user_id']) != user_id:
                    continue
                if str(entry['currency'] or '') == 'ton':
                    ton_balance -= _safe_float(entry['amount_ton'])
                elif str(entry['currency'] or '') == 'stars' and bank_type == 'mixed':
                    ton_balance -= _round_stars_to_ton(_safe_int(entry['amount_stars']), stars_rate)
    except Exception:
        pass

    return max(0.0, _round_ton(ton_balance))


def _migrate_balances_to_two_currencies(cur):
    if _get_meta(cur, 'balance_currency_migration_v2_done', '0') == '1':
        return
    try:
        from config import get_stars_per_ton
        stars_rate = _safe_float(get_stars_per_ton(), 0.0)
    except Exception:
        stars_rate = 0.0
    if stars_rate <= 0:
        stars_rate = 88.0

    rows = cur.execute("SELECT id, balance, COALESCE(balance_ton, 0) AS balance_ton FROM users").fetchall()
    for row in rows:
        user_id = int(row['id'])
        current_stars = _safe_int(row['balance'])
        current_ton = _safe_float(row['balance_ton'])
        if current_ton > 0:
            continue
        migrated_ton = _extract_ton_balance_from_history(cur, user_id, stars_rate)
        if migrated_ton <= 0:
            continue
        stars_equiv = _round_ton_to_stars(migrated_ton, stars_rate)
        if stars_equiv > current_stars:
            migrated_ton = _round_stars_to_ton(current_stars, stars_rate)
            stars_equiv = current_stars
        cur.execute(
            "UPDATE users SET balance=?, balance_ton=? WHERE id=?",
            (max(0, current_stars - stars_equiv), migrated_ton, user_id),
        )
    _set_meta(cur, 'balance_currency_migration_v2_done', '1')


def _normalize_gift_id(gift_id, gift_code='', gift_name=''):
    gift_id = str(gift_id or '').strip()
    if gift_id:
        return gift_id
    fallback = str(gift_code or '').strip() or _gift_code_from_name(gift_name)
    return fallback or 'unknown_gift'


def _legacy_gift_title(gift_name='', gift_code=''):
    return str(gift_name or '').strip() or str(gift_code or '').strip() or 'Unknown gift'


def _split_exact_gift_code(value: str) -> tuple[str, int]:
    raw = str(value or '').strip().lower()
    compact = re.sub(r'[^a-z0-9]+', '', raw)
    if not compact:
        return '', 0
    m = re.match(r'^([a-z]+)(\d+)$', compact)
    if not m:
        return compact, 0
    return m.group(1), int(m.group(2) or 0)


def _insert_gift_inventory_row(cur, user_id, gift_code, gift_name, qty, stars_value, now, gift_id=''):
    cols = ['user_id']
    vals = [user_id]

    if _has_column(cur, 'gift_inventory', 'gift_id'):
        cols.append('gift_id')
        vals.append(_normalize_gift_id(gift_id, gift_code, gift_name))

    cols.extend(['gift_code', 'gift_name'])
    vals.extend([gift_code, gift_name])

    if _has_column(cur, 'gift_inventory', 'title'):
        cols.append('title')
        vals.append(_legacy_gift_title(gift_name, gift_code))

    cols.extend(['qty', 'stars_value', 'created_at', 'updated_at'])
    vals.extend([qty, stars_value, now, now])

    placeholders = ','.join(['?'] * len(cols))
    sql = f"INSERT INTO gift_inventory({', '.join(cols)}) VALUES({placeholders})"
    cur.execute(sql, tuple(vals))


def _generate_ref_code():
    while True:
        code = secrets.token_hex(4)
        with closing(connect()) as conn:
            row = conn.execute("SELECT id FROM users WHERE referral_code=?", (code,)).fetchone()
            if not row:
                return code


def init():
    with closing(connect()) as conn:
        cur = conn.cursor()

        if not is_sqlite_runtime():
            # Heavy PostgreSQL bootstrap is not required on every cold start
            # when schema is already present. Set POSTGRES_BOOTSTRAP_ON_START=1
            # to force full bootstrap.
            bootstrap_on_start = str(os.getenv("POSTGRES_BOOTSTRAP_ON_START", "0")).strip().lower() in {"1", "true", "yes", "on"}
            if not bootstrap_on_start:
                try:
                    if schema_table_exists(cur, "users"):
                        return
                except Exception:
                    pass
            _ensure_postgresql_compat_functions(cur)
            _init_postgresql_core_schema(cur)
            _ensure_postgresql_core_columns(cur)
            _ensure_postgresql_bigint_columns(cur)
            _ensure_postgresql_core_indexes(cur)
            try:
                conn.commit()
            except Exception:
                pass
            return

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY,
                balance INTEGER DEFAULT 0,
                balance_ton REAL DEFAULT 0,
                last_daily INTEGER DEFAULT 0,
                total_win INTEGER DEFAULT 0,
                created_at INTEGER DEFAULT 0,
                referrer_id INTEGER DEFAULT NULL,
                referral_code TEXT DEFAULT '',
                referral_earnings INTEGER DEFAULT 0,
                referrals_count INTEGER DEFAULT 0,
                referral_rewarded_steps INTEGER DEFAULT 0,
                last_spin_at INTEGER DEFAULT 0,
                last_invoice_at INTEGER DEFAULT 0,
                last_withdraw_at INTEGER DEFAULT 0,
                ton_wallet TEXT DEFAULT '',
                username TEXT DEFAULT '',
                first_name TEXT DEFAULT '',
                last_name TEXT DEFAULT '',
                photo_url TEXT DEFAULT '',
                tg_updated_at INTEGER DEFAULT 0
            )
            """
        )

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS app_meta(
                key TEXT PRIMARY KEY,
                value TEXT DEFAULT ''
            )
            """
        )

        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS double_entry_ledger(
                id {ddl_auto_pk()},
                entry_key TEXT NOT NULL,
                entry_group TEXT NOT NULL DEFAULT '',
                currency TEXT NOT NULL DEFAULT 'ton',
                user_id BIGINT NOT NULL DEFAULT 0,
                counterparty_user_id BIGINT NOT NULL DEFAULT 0,
                amount REAL NOT NULL DEFAULT 0,
                reference_type TEXT DEFAULT '',
                reference_id BIGINT NOT NULL DEFAULT 0,
                meta TEXT DEFAULT '',
                created_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )

        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS feed(
                id {ddl_auto_pk()},
                user_id INTEGER,
                multiplier REAL,
                win INTEGER,
                created INTEGER
            )
            """
        )

        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS transactions(
                id {ddl_auto_pk()},
                user_id INTEGER NOT NULL,
                type TEXT NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL,
                meta TEXT DEFAULT '',
                created_at INTEGER NOT NULL
            )
            """
        )

        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS withdraw_requests(
                id {ddl_auto_pk()},
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                wallet TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at INTEGER NOT NULL,
                processed_at INTEGER DEFAULT 0,
                processed_by INTEGER DEFAULT NULL,
                note TEXT DEFAULT '',
                fee_amount INTEGER DEFAULT 0,
                amount_ton REAL DEFAULT 0,
                fee_ton REAL DEFAULT 0,
                source_amount_stars INTEGER DEFAULT 0,
                source_fee_stars INTEGER DEFAULT 0,
                source_currency TEXT DEFAULT 'ton'
            )
            """
        )

        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS ton_invoices(
                id {ddl_auto_pk()},
                user_id INTEGER NOT NULL,
                invoice_id TEXT NOT NULL UNIQUE,
                amount_ton REAL NOT NULL,
                amount_nano TEXT NOT NULL,
                stars_credit INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                payment_link TEXT NOT NULL,
                pay_to_address TEXT DEFAULT '',
                paid_by_address TEXT DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                credited_at INTEGER DEFAULT 0,
                credit_tx_id INTEGER DEFAULT NULL
            )
            """
        )


        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS gift_inventory(
                id {ddl_auto_pk()},
                user_id INTEGER NOT NULL,
                gift_code TEXT NOT NULL,
                gift_name TEXT NOT NULL,
                qty INTEGER NOT NULL DEFAULT 0,
                stars_value INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                UNIQUE(user_id, gift_code)
            )
            """
        )

        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS gift_requests(
                id {ddl_auto_pk()},
                user_id INTEGER NOT NULL,
                gift_code TEXT NOT NULL,
                gift_name TEXT NOT NULL,
                qty INTEGER NOT NULL DEFAULT 1,
                stars_value INTEGER NOT NULL DEFAULT 0,
                source_bot TEXT DEFAULT '@bankludki',
                status TEXT NOT NULL DEFAULT 'pending',
                created_at INTEGER NOT NULL,
                processed_at INTEGER DEFAULT 0,
                processed_by INTEGER DEFAULT NULL,
                note TEXT DEFAULT ''
            )
            """
        )
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS gift_sync_events(
                id {ddl_auto_pk()},
                event_key TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL,
                sender_peer TEXT DEFAULT '',
                gift_code TEXT NOT NULL,
                gift_name TEXT NOT NULL,
                qty INTEGER NOT NULL DEFAULT 1,
                stars_value INTEGER NOT NULL DEFAULT 0,
                source_bot TEXT DEFAULT '@bankludki',
                fragment_url TEXT DEFAULT '',
                fragment_slug TEXT DEFAULT '',
                event_payload TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'credited',
                created_at INTEGER NOT NULL
            )
            """
        )

        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS gift_withdrawals(
                id {ddl_auto_pk()},
                user_id INTEGER NOT NULL,
                gift_code TEXT NOT NULL,
                gift_name TEXT NOT NULL,
                qty INTEGER NOT NULL DEFAULT 1,
                fee_stars INTEGER NOT NULL DEFAULT 30,
                status TEXT NOT NULL DEFAULT 'pending',
                transfer_stars INTEGER NOT NULL DEFAULT 0,
                target_peer TEXT DEFAULT '',
                note TEXT DEFAULT '',
                created_at INTEGER NOT NULL,
                processed_at INTEGER DEFAULT 0,
                tx_hash TEXT DEFAULT '',
                error TEXT DEFAULT '',
                source_event_id INTEGER DEFAULT 0,
                source_ref TEXT DEFAULT '',
                retry_after_ts INTEGER DEFAULT 0,
                retry_after_seconds INTEGER DEFAULT 0,
                user_message TEXT DEFAULT ''
            )
            """
        )

        cur.execute(
            f"""
        CREATE TABLE IF NOT EXISTS gift_withdraw_payment_intents(
            id {ddl_auto_pk()},
            token TEXT NOT NULL UNIQUE,
            user_id INTEGER NOT NULL,
            nonce TEXT DEFAULT '',
            gift_code TEXT NOT NULL,
            gift_name TEXT NOT NULL,
            qty INTEGER NOT NULL DEFAULT 1,
            fee_stars INTEGER NOT NULL DEFAULT 25,
            message_text TEXT DEFAULT '',
            note TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL,
            paid_at INTEGER DEFAULT 0,
            payment_payload TEXT DEFAULT '',
            payload TEXT DEFAULT '',
            request_id INTEGER DEFAULT 0
        )
        """
    )


        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS user_cases(
                id {ddl_auto_pk()},
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                channel_username TEXT DEFAULT '',
                price_ton REAL NOT NULL DEFAULT 0,
                price_stars INTEGER NOT NULL DEFAULT 0,
                total_item_count INTEGER NOT NULL DEFAULT 0,
                remaining_item_count INTEGER NOT NULL DEFAULT 0,
                total_value_ton REAL NOT NULL DEFAULT 0,
                total_value_stars INTEGER NOT NULL DEFAULT 0,
                rtp REAL NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                post_status TEXT DEFAULT 'pending',
                post_error TEXT DEFAULT '',
                post_message_id INTEGER DEFAULT 0,
                created_at INTEGER NOT NULL,
                published_at INTEGER DEFAULT 0,
                last_opened_at INTEGER DEFAULT 0
            )
            """
        )

        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS user_case_items(
                id {ddl_auto_pk()},
                case_id INTEGER NOT NULL,
                item_type TEXT NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0,
                gift_code TEXT DEFAULT '',
                gift_name TEXT DEFAULT '',
                amount_ton REAL NOT NULL DEFAULT 0,
                ton_value REAL NOT NULL DEFAULT 0,
                stars_value INTEGER NOT NULL DEFAULT 0,
                image_url TEXT DEFAULT '',
                display_name TEXT DEFAULT '',
                rarity_weight REAL NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'available',
                won_by INTEGER DEFAULT 0,
                won_at INTEGER DEFAULT 0
            )
            """
        )

        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS user_case_create_intents(
                id {ddl_auto_pk()},
                token TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                channel_username TEXT DEFAULT '',
                price_ton REAL NOT NULL DEFAULT 0,
                price_stars INTEGER NOT NULL DEFAULT 0,
                items_json TEXT NOT NULL DEFAULT '[]',
                preview_json TEXT NOT NULL DEFAULT '{{}}',
                fee_stars INTEGER NOT NULL DEFAULT 50,
                status TEXT NOT NULL DEFAULT 'pending',
                error TEXT DEFAULT '',
                created_at INTEGER NOT NULL,
                paid_at INTEGER DEFAULT 0,
                payment_payload TEXT DEFAULT '',
                case_id INTEGER DEFAULT 0
            )
            """
        )

        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS user_case_opens(
                id {ddl_auto_pk()},
                case_id INTEGER NOT NULL,
                owner_user_id INTEGER NOT NULL,
                opener_user_id INTEGER NOT NULL,
                currency TEXT NOT NULL DEFAULT 'ton',
                price_ton REAL NOT NULL DEFAULT 0,
                price_stars INTEGER NOT NULL DEFAULT 0,
                won_item_id INTEGER NOT NULL DEFAULT 0,
                won_item_type TEXT DEFAULT '',
                won_gift_code TEXT DEFAULT '',
                won_gift_name TEXT DEFAULT '',
                won_amount_ton REAL NOT NULL DEFAULT 0,
                fair_commit TEXT DEFAULT '',
                fair_seed TEXT DEFAULT '',
                fair_nonce TEXT DEFAULT '',
                fair_roll REAL NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            )
            """
        )
        _ensure_case_open_schema(cur)

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS crash_user_settings(
                user_id INTEGER PRIMARY KEY,
                auto_cashout_value REAL NOT NULL DEFAULT 1.0,
                auto_cashout_enabled INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )

        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS crash_round_events(
                id {ddl_auto_pk()},
                user_id INTEGER NOT NULL,
                round_id INTEGER NOT NULL,
                currency TEXT NOT NULL DEFAULT 'stars',
                bet_stars INTEGER NOT NULL DEFAULT 0,
                bet_ton REAL NOT NULL DEFAULT 0,
                payout_stars INTEGER NOT NULL DEFAULT 0,
                payout_ton REAL NOT NULL DEFAULT 0,
                crash_point REAL NOT NULL DEFAULT 1.0,
                result TEXT NOT NULL DEFAULT 'pending',
                created_at INTEGER NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS crash_round_history(
                round_id INTEGER PRIMARY KEY,
                crash_point REAL NOT NULL DEFAULT 1.0,
                result TEXT NOT NULL DEFAULT 'empty',
                created_at INTEGER NOT NULL,
                total_bet_stars INTEGER NOT NULL DEFAULT 0,
                total_bet_ton REAL NOT NULL DEFAULT 0,
                total_payout_stars INTEGER NOT NULL DEFAULT 0,
                total_payout_ton REAL NOT NULL DEFAULT 0,
                has_bets INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS gift_price_cache(
                id {ddl_auto_pk()},
                gift_key TEXT NOT NULL UNIQUE,
                gift_name TEXT NOT NULL,
                fragment_slug TEXT DEFAULT '',
                fragment_url TEXT DEFAULT '',
                stars_value INTEGER NOT NULL DEFAULT 0,
                ton_value REAL NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'unknown',
                raw_payload TEXT DEFAULT '',
                updated_at INTEGER NOT NULL
            )
            """
        )

        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS media_cache(
                id {ddl_auto_pk()},
                cache_key TEXT NOT NULL UNIQUE,
                media_kind TEXT NOT NULL DEFAULT '',
                owner_user_id BIGINT NOT NULL DEFAULT 0,
                source_url TEXT DEFAULT '',
                content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
                body BLOB,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )

        cur.execute(
            f"""
        CREATE TABLE IF NOT EXISTS pvp_rounds(
            id {ddl_auto_pk()},
                status TEXT NOT NULL DEFAULT 'waiting',
                total_tickets INTEGER NOT NULL DEFAULT 0,
                total_stars INTEGER NOT NULL DEFAULT 0,
                fee_percent REAL NOT NULL DEFAULT 0.05,
                min_players INTEGER NOT NULL DEFAULT 2,
            winner_user_id BIGINT DEFAULT 0,
                winner_entry_id INTEGER DEFAULT 0,
                winner_ticket INTEGER DEFAULT 0,
                prize_stars INTEGER NOT NULL DEFAULT 0,
                fee_stars INTEGER NOT NULL DEFAULT 0,
                started_at INTEGER NOT NULL DEFAULT 0,
                expires_at INTEGER NOT NULL DEFAULT 0,
                spin_started_at INTEGER NOT NULL DEFAULT 0,
                finished_at INTEGER NOT NULL DEFAULT 0,
                result_meta TEXT DEFAULT ''
            )
            """
        )

        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS pvp_entries(
                id {ddl_auto_pk()},
                round_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                currency TEXT NOT NULL DEFAULT 'stars',
                amount_stars INTEGER NOT NULL DEFAULT 0,
                amount_ton REAL NOT NULL DEFAULT 0,
                gift_code TEXT DEFAULT '',
                gift_name TEXT DEFAULT '',
                gift_stars_value INTEGER NOT NULL DEFAULT 0,
                tickets INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                created_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )

        cur.execute(
            f"""
        CREATE TABLE IF NOT EXISTS referrals(
            id {ddl_auto_pk()},
            referrer_id BIGINT NOT NULL,
            referred_id BIGINT NOT NULL UNIQUE,
                bonus_amount INTEGER DEFAULT 0,
                created_at INTEGER NOT NULL
            )
            """
        )

        cur.execute(
            f"""
        CREATE TABLE IF NOT EXISTS device_links(
            id {ddl_auto_pk()},
            user_id BIGINT NOT NULL,
                fingerprint TEXT NOT NULL,
                ip_address TEXT DEFAULT '',
                user_agent TEXT DEFAULT '',
                first_seen INTEGER NOT NULL,
                last_seen INTEGER NOT NULL,
                UNIQUE(user_id, fingerprint)
            )
            """
        )

        cur.execute(
            f"""
        CREATE TABLE IF NOT EXISTS abuse_events(
            id {ddl_auto_pk()},
            user_id BIGINT NOT NULL,
                event_type TEXT NOT NULL,
                score INTEGER DEFAULT 0,
                meta TEXT DEFAULT '',
                created_at INTEGER NOT NULL
            )
            """
        )

        migrations = {
            "users": [
                ("referrer_id", "ALTER TABLE users ADD COLUMN referrer_id INTEGER DEFAULT NULL"),
                ("referral_code", "ALTER TABLE users ADD COLUMN referral_code TEXT DEFAULT ''"),
                ("referral_earnings", "ALTER TABLE users ADD COLUMN referral_earnings INTEGER DEFAULT 0"),
                ("referrals_count", "ALTER TABLE users ADD COLUMN referrals_count INTEGER DEFAULT 0"),
                ("referral_rewarded_steps", "ALTER TABLE users ADD COLUMN referral_rewarded_steps INTEGER DEFAULT 0"),
                ("last_spin_at", "ALTER TABLE users ADD COLUMN last_spin_at INTEGER DEFAULT 0"),
                ("last_invoice_at", "ALTER TABLE users ADD COLUMN last_invoice_at INTEGER DEFAULT 0"),
                ("last_withdraw_at", "ALTER TABLE users ADD COLUMN last_withdraw_at INTEGER DEFAULT 0"),
                ("ton_wallet", "ALTER TABLE users ADD COLUMN ton_wallet TEXT DEFAULT ''"),
                ("username", "ALTER TABLE users ADD COLUMN username TEXT DEFAULT ''"),
                ("first_name", "ALTER TABLE users ADD COLUMN first_name TEXT DEFAULT ''"),
                ("last_name", "ALTER TABLE users ADD COLUMN last_name TEXT DEFAULT ''"),
                ("photo_url", "ALTER TABLE users ADD COLUMN photo_url TEXT DEFAULT ''"),
                ("tg_updated_at", "ALTER TABLE users ADD COLUMN tg_updated_at INTEGER DEFAULT 0"),
                ("balance_ton", "ALTER TABLE users ADD COLUMN balance_ton REAL DEFAULT 0"),
                ("welcome_sent", "ALTER TABLE users ADD COLUMN welcome_sent INTEGER DEFAULT 0"),
            ],
            "withdraw_requests": [
                ("processed_at", "ALTER TABLE withdraw_requests ADD COLUMN processed_at INTEGER DEFAULT 0"),
                ("processed_by", "ALTER TABLE withdraw_requests ADD COLUMN processed_by INTEGER DEFAULT NULL"),
                ("note", "ALTER TABLE withdraw_requests ADD COLUMN note TEXT DEFAULT ''"),
                ("fee_amount", "ALTER TABLE withdraw_requests ADD COLUMN fee_amount INTEGER DEFAULT 0"),
                ("amount_ton", "ALTER TABLE withdraw_requests ADD COLUMN amount_ton REAL DEFAULT 0"),
                ("fee_ton", "ALTER TABLE withdraw_requests ADD COLUMN fee_ton REAL DEFAULT 0"),
                ("source_amount_stars", "ALTER TABLE withdraw_requests ADD COLUMN source_amount_stars INTEGER DEFAULT 0"),
                ("source_fee_stars", "ALTER TABLE withdraw_requests ADD COLUMN source_fee_stars INTEGER DEFAULT 0"),
                ("source_currency", "ALTER TABLE withdraw_requests ADD COLUMN source_currency TEXT DEFAULT 'ton'"),
            ],
            "ton_invoices": [
                ("credited_at", "ALTER TABLE ton_invoices ADD COLUMN credited_at INTEGER DEFAULT 0"),
                ("credit_tx_id", "ALTER TABLE ton_invoices ADD COLUMN credit_tx_id INTEGER DEFAULT NULL"),
            ],
            "gift_inventory": [
                ("gift_code", "ALTER TABLE gift_inventory ADD COLUMN gift_code TEXT DEFAULT ''"),
                ("gift_name", "ALTER TABLE gift_inventory ADD COLUMN gift_name TEXT DEFAULT ''"),
                ("qty", "ALTER TABLE gift_inventory ADD COLUMN qty INTEGER DEFAULT 0"),
                ("stars_value", "ALTER TABLE gift_inventory ADD COLUMN stars_value INTEGER DEFAULT 0"),
                ("created_at", "ALTER TABLE gift_inventory ADD COLUMN created_at INTEGER DEFAULT 0"),
                ("updated_at", "ALTER TABLE gift_inventory ADD COLUMN updated_at INTEGER DEFAULT 0"),
            ],
            "gift_requests": [
                ("gift_code", "ALTER TABLE gift_requests ADD COLUMN gift_code TEXT DEFAULT ''"),
                ("gift_name", "ALTER TABLE gift_requests ADD COLUMN gift_name TEXT DEFAULT ''"),
                ("qty", "ALTER TABLE gift_requests ADD COLUMN qty INTEGER DEFAULT 1"),
                ("stars_value", "ALTER TABLE gift_requests ADD COLUMN stars_value INTEGER DEFAULT 0"),
                ("source_bot", "ALTER TABLE gift_requests ADD COLUMN source_bot TEXT DEFAULT '@bankludki'"),
                ("status", "ALTER TABLE gift_requests ADD COLUMN status TEXT DEFAULT 'pending'"),
                ("created_at", "ALTER TABLE gift_requests ADD COLUMN created_at INTEGER DEFAULT 0"),
                ("processed_at", "ALTER TABLE gift_requests ADD COLUMN processed_at INTEGER DEFAULT 0"),
                ("processed_by", "ALTER TABLE gift_requests ADD COLUMN processed_by INTEGER DEFAULT NULL"),
                ("note", "ALTER TABLE gift_requests ADD COLUMN note TEXT DEFAULT ''"),
            ],
            "gift_sync_events": [
                ("event_key", "ALTER TABLE gift_sync_events ADD COLUMN event_key TEXT DEFAULT ''"),
                ("user_id", "ALTER TABLE gift_sync_events ADD COLUMN user_id INTEGER DEFAULT 0"),
                ("sender_peer", "ALTER TABLE gift_sync_events ADD COLUMN sender_peer TEXT DEFAULT ''"),
                ("gift_code", "ALTER TABLE gift_sync_events ADD COLUMN gift_code TEXT DEFAULT ''"),
                ("gift_name", "ALTER TABLE gift_sync_events ADD COLUMN gift_name TEXT DEFAULT ''"),
                ("qty", "ALTER TABLE gift_sync_events ADD COLUMN qty INTEGER DEFAULT 1"),
                ("stars_value", "ALTER TABLE gift_sync_events ADD COLUMN stars_value INTEGER DEFAULT 0"),
                ("source_bot", "ALTER TABLE gift_sync_events ADD COLUMN source_bot TEXT DEFAULT '@bankludki'"),
                ("fragment_url", "ALTER TABLE gift_sync_events ADD COLUMN fragment_url TEXT DEFAULT ''"),
                ("fragment_slug", "ALTER TABLE gift_sync_events ADD COLUMN fragment_slug TEXT DEFAULT ''"),
                ("event_payload", "ALTER TABLE gift_sync_events ADD COLUMN event_payload TEXT DEFAULT ''"),
                ("status", "ALTER TABLE gift_sync_events ADD COLUMN status TEXT DEFAULT 'credited'"),
                ("created_at", "ALTER TABLE gift_sync_events ADD COLUMN created_at INTEGER DEFAULT 0"),
            ],
            "gift_withdrawals": [
                ("source_event_id", "ALTER TABLE gift_withdrawals ADD COLUMN source_event_id INTEGER DEFAULT 0"),
                ("source_ref", "ALTER TABLE gift_withdrawals ADD COLUMN source_ref TEXT DEFAULT ''"),
                ("retry_after_ts", "ALTER TABLE gift_withdrawals ADD COLUMN retry_after_ts INTEGER DEFAULT 0"),
                ("retry_after_seconds", "ALTER TABLE gift_withdrawals ADD COLUMN retry_after_seconds INTEGER DEFAULT 0"),
                ("user_message", "ALTER TABLE gift_withdrawals ADD COLUMN user_message TEXT DEFAULT ''"),
            ],
            "gift_withdraw_payment_intents": [
                ("token", "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN token TEXT DEFAULT ''"),
                ("user_id", "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN user_id INTEGER DEFAULT 0"),
                ("nonce", "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN nonce TEXT DEFAULT ''"),
                ("gift_code", "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN gift_code TEXT DEFAULT ''"),
                ("gift_name", "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN gift_name TEXT DEFAULT ''"),
                ("qty", "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN qty INTEGER DEFAULT 1"),
                ("fee_stars", "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN fee_stars INTEGER DEFAULT 25"),
                ("message_text", "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN message_text TEXT DEFAULT ''"),
                ("note", "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN note TEXT DEFAULT ''"),
                ("status", "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN status TEXT DEFAULT 'pending'"),
                ("created_at", "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN created_at INTEGER DEFAULT 0"),
                ("paid_at", "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN paid_at INTEGER DEFAULT 0"),
                ("payment_payload", "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN payment_payload TEXT DEFAULT ''"),
                ("payload", "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN payload TEXT DEFAULT ''"),
                ("request_id", "ALTER TABLE gift_withdraw_payment_intents ADD COLUMN request_id INTEGER DEFAULT 0"),
            ],
            "gift_price_cache": [
                ("gift_key", "ALTER TABLE gift_price_cache ADD COLUMN gift_key TEXT DEFAULT ''"),
                ("gift_name", "ALTER TABLE gift_price_cache ADD COLUMN gift_name TEXT DEFAULT ''"),
                ("fragment_slug", "ALTER TABLE gift_price_cache ADD COLUMN fragment_slug TEXT DEFAULT ''"),
                ("fragment_url", "ALTER TABLE gift_price_cache ADD COLUMN fragment_url TEXT DEFAULT ''"),
                ("stars_value", "ALTER TABLE gift_price_cache ADD COLUMN stars_value INTEGER DEFAULT 0"),
                ("ton_value", "ALTER TABLE gift_price_cache ADD COLUMN ton_value REAL DEFAULT 0"),
                ("source", "ALTER TABLE gift_price_cache ADD COLUMN source TEXT DEFAULT 'unknown'"),
                ("raw_payload", "ALTER TABLE gift_price_cache ADD COLUMN raw_payload TEXT DEFAULT ''"),
                ("updated_at", "ALTER TABLE gift_price_cache ADD COLUMN updated_at INTEGER DEFAULT 0"),
            ],
            "referrals": [
                ("status", "ALTER TABLE referrals ADD COLUMN status TEXT DEFAULT 'pending'"),
                ("risk_flags", "ALTER TABLE referrals ADD COLUMN risk_flags TEXT DEFAULT ''"),
                ("review_reason", "ALTER TABLE referrals ADD COLUMN review_reason TEXT DEFAULT ''"),
                ("activated_at", "ALTER TABLE referrals ADD COLUMN activated_at INTEGER DEFAULT 0"),
            ],
        }

        for table, ops in migrations.items():
            for column, sql in ops:
                if not _has_column(cur, table, column):
                    cur.execute(sql)

        # Backfill legacy gift tables that existed before the gift_code migration.
        if _has_column(cur, "gift_inventory", "gift_code"):
            has_gift_id = _has_column(cur, "gift_inventory", "gift_id")
            has_title = _has_column(cur, "gift_inventory", "title")
            select_cols = ['id']
            if has_gift_id:
                select_cols.append('gift_id')
            select_cols.extend(['gift_name', 'gift_code'])
            if has_title:
                select_cols.append('title')
            select_cols.extend(['created_at', 'updated_at'])
            rows = cur.execute(f"SELECT {', '.join(select_cols)} FROM gift_inventory").fetchall()
            for row in rows:
                idx = 0
                row_id = row[idx]; idx += 1
                legacy_gift_id = row[idx] if has_gift_id else ''
                if has_gift_id:
                    idx += 1
                gift_name = row[idx]; idx += 1
                gift_code = row[idx]; idx += 1
                legacy_title = row[idx] if has_title else ''
                if has_title:
                    idx += 1
                created_at = row[idx]; idx += 1
                updated_at = row[idx]

                gift_name = str(gift_name or '').strip() or str(legacy_title or '').strip()
                gift_code = str(gift_code or '').strip() or _gift_code_from_name(gift_name)
                legacy_title = _legacy_gift_title(legacy_title or gift_name, gift_code)
                created_at = int(created_at or 0) or int(time.time())
                updated_at = int(updated_at or 0) or created_at

                updates = ['gift_code=?', 'gift_name=?']
                params = [gift_code, gift_name or gift_code]
                if has_gift_id:
                    updates.insert(0, 'gift_id=?')
                    params.insert(0, _normalize_gift_id(legacy_gift_id, gift_code, gift_name))
                if has_title:
                    updates.append('title=?')
                    params.append(legacy_title)
                updates.extend(['created_at=?', 'updated_at=?'])
                params.extend([created_at, updated_at, int(row_id)])
                cur.execute(
                    f"UPDATE gift_inventory SET {', '.join(updates)} WHERE id=?",
                    tuple(params)
                )

        if _has_column(cur, "gift_requests", "gift_code"):
            rows = cur.execute("SELECT id, gift_name, gift_code, created_at FROM gift_requests").fetchall()
            for row in rows:
                gift_name = str(row[1] or '').strip()
                gift_code = str(row[2] or '').strip() or _gift_code_from_name(gift_name)
                created_at = int(row[3] or 0) or int(time.time())
                cur.execute(
                    "UPDATE gift_requests SET gift_code=?, gift_name=?, created_at=? WHERE id=?",
                    (gift_code, gift_name or gift_code, created_at, int(row[0]))
                )

        if _has_column(cur, "gift_sync_events", "gift_code"):
            rows = cur.execute("SELECT id, gift_name, gift_code, created_at FROM gift_sync_events").fetchall()
            for row in rows:
                gift_name = str(row[1] or '').strip()
                gift_code = str(row[2] or '').strip() or _gift_code_from_name(gift_name)
                created_at = int(row[3] or 0) or int(time.time())
                cur.execute(
                    "UPDATE gift_sync_events SET gift_code=?, gift_name=?, created_at=? WHERE id=?",
                    (gift_code, gift_name or gift_code, created_at, int(row[0]))
                )

        _ensure_pvp_fee_ledger_schema(cur)
        _ensure_double_entry_ledger_schema(cur)

        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_referral_code ON users(referral_code)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_gift_inventory_user_code ON gift_inventory(user_id, gift_code)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_user_cases_status ON user_cases(status, created_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_user_case_items_case_status ON user_case_items(case_id, status)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_user_case_intents_token ON user_case_create_intents(token)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_user_case_open_intents_token ON user_case_open_intents(token)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_user_case_opens_case ON user_case_opens(case_id, created_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_gift_requests_user_status ON gift_requests(user_id, status)")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_gift_sync_events_event_key ON gift_sync_events(event_key)")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_gift_price_cache_key ON gift_price_cache(gift_key)")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_media_cache_key ON media_cache(cache_key)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_media_cache_kind_owner ON media_cache(media_kind, owner_user_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_transactions_user_id ON transactions(user_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_feed_created ON feed(created)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_withdraw_requests_status ON withdraw_requests(status)")
        if _has_column(cur, "gift_withdraw_payment_intents", "token"):
            cur.execute("CREATE INDEX IF NOT EXISTS idx_gift_withdraw_payment_intents_token ON gift_withdraw_payment_intents(token)")
        if _has_column(cur, "gift_withdraw_payment_intents", "user_id") and _has_column(cur, "gift_withdraw_payment_intents", "status"):
            cur.execute("CREATE INDEX IF NOT EXISTS idx_gift_withdraw_payment_intents_user_status ON gift_withdraw_payment_intents(user_id, status)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ton_invoices_user_status ON ton_invoices(user_id, status)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ton_invoices_invoice_id ON ton_invoices(invoice_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_crash_round_events_user_round ON crash_round_events(user_id, round_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_crash_round_history_created ON crash_round_history(created_at DESC, round_id DESC)")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_referrals_referred_id ON referrals(referred_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_referrals_referrer_status ON referrals(referrer_id, status)")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_device_links_user_fingerprint ON device_links(user_id, fingerprint)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_device_links_fingerprint ON device_links(fingerprint)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_abuse_events_user_type ON abuse_events(user_id, event_type)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_pvp_rounds_status_expires ON pvp_rounds(status, expires_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_pvp_entries_round_id ON pvp_entries(round_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_pvp_entries_user_id ON pvp_entries(user_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_pvp_fee_ledger_created_at ON pvp_fee_ledger(created_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_pvp_fee_ledger_winner_user_id ON pvp_fee_ledger(winner_user_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_double_entry_ledger_entry_key ON double_entry_ledger(entry_key)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_double_entry_ledger_user_id ON double_entry_ledger(user_id, created_at DESC)")

        _migrate_balances_to_two_currencies(cur)
        conn.commit()


def probe_postgresql_bootstrap():
    runtime = get_database_runtime()
    if is_sqlite_runtime(runtime):
        return {
            "ok": False,
            "engine": str(runtime.engine),
            "error": "postgresql_runtime_not_enabled",
        }

    conn = None
    try:
        conn = connect_postgresql_runtime()
        cur = conn.cursor()
        _ensure_postgresql_compat_functions(cur)
        _init_postgresql_core_schema(cur)
        _ensure_postgresql_core_columns(cur)
        _ensure_postgresql_bigint_columns(cur)
        _ensure_postgresql_core_indexes(cur)
        schema_row = cur.execute("SELECT current_schema() AS schema_name").fetchone()
        schema_name = ""
        if schema_row:
            try:
                schema_name = str(schema_row["schema_name"] or "")
            except Exception:
                schema_name = str(schema_row[0] or "")
        conn.commit()
        return {
            "ok": True,
            "engine": str(runtime.engine),
            "schema": schema_name,
            "tables": {
                "users": _table_exists(cur, "users"),
                "app_meta": _table_exists(cur, "app_meta"),
                "transactions": _table_exists(cur, "transactions"),
                "gift_inventory": _table_exists(cur, "gift_inventory"),
                "ton_invoices": _table_exists(cur, "ton_invoices"),
                "crash_round_history": _table_exists(cur, "crash_round_history"),
            },
            "columns": {
                "users.referral_code": _has_column(cur, "users", "referral_code"),
                "users.balance_ton": _has_column(cur, "users", "balance_ton"),
                "ton_invoices.invoice_id": _has_column(cur, "ton_invoices", "invoice_id"),
                "gift_sync_events.event_key": _has_column(cur, "gift_sync_events", "event_key"),
                "gift_price_cache.gift_key": _has_column(cur, "gift_price_cache", "gift_key"),
                "gift_withdraw_payment_intents.token": _has_column(cur, "gift_withdraw_payment_intents", "token"),
                "referrals.referred_id": _has_column(cur, "referrals", "referred_id"),
                "device_links.fingerprint": _has_column(cur, "device_links", "fingerprint"),
            },
            "indexes": {
                "idx_users_referral_code": _index_exists(cur, "idx_users_referral_code"),
                "idx_gift_sync_events_event_key": _index_exists(cur, "idx_gift_sync_events_event_key"),
                "idx_gift_price_cache_key": _index_exists(cur, "idx_gift_price_cache_key"),
                "idx_gift_withdraw_payment_intents_token": _index_exists(cur, "idx_gift_withdraw_payment_intents_token"),
                "idx_ton_invoices_invoice_id": _index_exists(cur, "idx_ton_invoices_invoice_id"),
                "idx_referrals_referred_id": _index_exists(cur, "idx_referrals_referred_id"),
                "idx_device_links_user_fingerprint": _index_exists(cur, "idx_device_links_user_fingerprint"),
            },
        }
    except Exception as exc:
        try:
            if conn is not None:
                conn.rollback()
        except Exception:
            pass
        return {
            "ok": False,
            "engine": str(runtime.engine),
            "error": str(exc),
        }
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass


def _gift_code_from_name(name):
    slug = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ]+", "_", str(name or "").strip().lower(), flags=re.UNICODE)
    return slug.strip("_")[:64] or secrets.token_hex(4)


# Facade re-exports

# Users and balances
from database_users import (
    apply_atomic_balance_tx_ledger,
    add_transaction,
    ensure_user,
    get_public_user_profile,
    get_public_user_profiles,
    get_transactions,
    get_user,
    get_user_balances,
    get_user_profile,
    get_user_ton_balance,
    get_user_ton_wallet,
    mark_start_welcome_sent,
    mask_user,
    save_telegram_profile,
    set_user_ton_wallet,
    should_send_start_welcome,
    update_balance,
)


# Gifts and inventory
from database_gifts import (
    complete_gift_withdrawal,
    complete_gift_withdrawal_step,
    create_gift_request,
    create_gift_withdraw_payment_intent,
    create_gift_withdrawal,
    fail_gift_withdrawal,
    get_active_gift_withdrawal,
    get_active_gift_withdrawals_map,
    get_gift_inventory,
    get_gift_request,
    get_gift_requests,
    get_gift_withdraw_payment_intent,
    get_gift_withdrawals,
    get_pending_gift_requests,
    get_pending_gift_withdrawals,
    mark_gift_withdraw_payment_intent_paid,
    mark_gift_withdrawal_waiting,
    requeue_gift_withdrawal,
    set_gift_request_status,
    set_gift_withdrawal_processing,
    update_gift_inventory,
)


# Daily activity and feed
from database_engagement import (
    add_feed,
    claim_daily,
    get_daily_bonus_config,
    get_feed_data,
    get_next_daily_claim_at,
    get_user_timestamps,
    roll_daily_bonus,
    set_user_timestamp,
    top_users,
)


# Payments, invoices and anti-abuse
from database_payments import (
    add_abuse_event,
    count_recent_paid_invoices,
    count_recent_paid_invoices_by_fingerprint,
    count_recent_ton_invoice_attempts,
    create_ton_invoice,
    create_withdraw_request,
    get_admin_wallet_overview,
    get_auto_paid_withdraw_ton_since,
    get_device_link_summary,
    has_recent_abuse_event,
    get_pending_withdraws,
    get_recent_abuse_score,
    get_reusable_pending_ton_invoice,
    get_ton_invoice,
    get_withdraw_request,
    get_withdraws,
    has_pending_invoice,
    mark_ton_invoice_paid_and_credit,
    register_device_link,
    set_withdraw_status,
    update_ton_invoice_status,
    update_withdraw_note,
)


# Referrals
from database_referrals import (
    award_referral,
    award_referral_loss_ton,
    convert_stars_to_ton,
    get_referral_stats,
    get_referrer_id,
    process_referral_milestone_rewards_for_referred,
    process_referral_milestone_rewards_for_referrer,
    refresh_referral_statuses_for_user,
    register_referral,
)


# Gift sync and price cache
from database_gift_sync import (
    add_auto_gift_event,
    get_gift_price_cache,
    get_recent_gift_sync_events,
    upsert_gift_price_cache,
)


# Media cache
from database_media import (
    get_media_cache,
    upsert_media_cache,
)


# Crash
from database_crash import (
    add_crash_round_event,
    add_crash_round_summary,
    get_crash_bankroll,
    get_crash_user_settings,
    list_crash_events_for_round_ids,
    list_recent_crash_events,
    list_recent_crash_rounds,
    set_crash_user_settings,
)


# Cases
from database_cases import (
    create_case_create_intent,
    create_case_open_intent,
    delete_case_admin,
    finalize_case_create_intent,
    finalize_case_open_intent,
    get_case_create_intent,
    get_case_market_stats,
    get_case_open_intent,
    get_case_public,
    hydrate_case_inventory,
    list_all_cases_admin,
    list_cases_by_owner,
    list_public_cases,
    mark_case_create_intent_paid,
    mark_case_open_intent_paid,
    open_user_case,
    preview_case_payload,
    set_case_intent_error,
    set_case_open_intent_error,
)


