import time
from contextlib import closing

from config import MIN_TON_DEPOSIT, TON_INVOICE_LIFETIME, TON_WALLET
from db_runtime import get_database_runtime
from db_tx import immediate_transaction


def _db():
    import database as database_module
    return database_module


def ensure_user(user_id):
    return _db().ensure_user(user_id)


def connect():
    return _db().connect()


def display_ton_wallet(wallet):
    return _db().display_ton_wallet(wallet)


def _round_ton(value):
    return _db()._round_ton(value)


def _safe_int(value, default=0):
    return _db()._safe_int(value, default)


def _safe_float(value, default=0.0):
    return _db()._safe_float(value, default)


def _ensure_gift_withdrawals_schema(cur):
    return _db()._ensure_gift_withdrawals_schema(cur)


def _canonical_wallet(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        canonical = _db().canonical_ton_wallet(raw)
        if canonical:
            return str(canonical).strip().lower()
    except Exception:
        pass
    try:
        displayed = display_ton_wallet(raw)
        canonical = _db().canonical_ton_wallet(displayed)
        if canonical:
            return str(canonical).strip().lower()
    except Exception:
        pass
    return raw.lower()


def _wallets_equal(left: str, right: str) -> bool:
    left_canonical = _canonical_wallet(left)
    right_canonical = _canonical_wallet(right)
    return bool(left_canonical and right_canonical and left_canonical == right_canonical)


def _invalidate_user_caches(user_id):
    try:
        from database_users import _invalidate_user_caches as invalidate
    except Exception:
        return
    invalidate(user_id)


def _is_postgresql_runtime():
    return str(get_database_runtime().engine or "sqlite").strip().lower() == "postgresql"


def _insert_withdraw_request(cur, values):
    sql = """
        INSERT INTO withdraw_requests(user_id, amount, wallet, status, created_at, fee_amount, amount_ton, fee_ton, source_amount_stars, source_fee_stars, source_currency)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)
    """
    if _is_postgresql_runtime():
        row = cur.execute(sql + " RETURNING id", values).fetchone()
        return int(row[0] if row else 0)
    cur.execute(sql, values)
    return int(cur.lastrowid or 0)


def _insert_transaction(cur, values):
    sql = """
        INSERT INTO transactions(user_id, type, amount, status, meta, created_at)
        VALUES(?,?,?,?,?,?)
    """
    if _is_postgresql_runtime():
        row = cur.execute(sql + " RETURNING id", values).fetchone()
        return int(row[0] if row else 0)
    cur.execute(sql, values)
    return int(cur.lastrowid or 0)


class _RollbackReturn(Exception):
    def __init__(self, payload):
        super().__init__("rollback return")
        self.payload = payload

def create_withdraw_request(user_id, amount, wallet, fee_amount=0, *, currency='stars', amount_ton=None, fee_ton=0.0, source_amount_stars=0, source_fee_stars=0):
    user_id = ensure_user(user_id)
    currency = 'ton' if str(currency or '').lower() == 'ton' else 'stars'
    wallet = display_ton_wallet(wallet)
    now = int(time.time())

    if currency == 'ton':
        amount_ton = _round_ton(amount_ton if amount_ton is not None else amount)
        fee_ton = _round_ton(fee_ton)
        source_amount_stars = int(source_amount_stars or 0)
        source_fee_stars = int(source_fee_stars or 0)
        if amount_ton <= 0 or not wallet or fee_ton < 0:
            return None
        total_ton = _round_ton(amount_ton + fee_ton)
        request_id = None
        with closing(connect()) as conn:
            with immediate_transaction(conn) as cur:
                cur.execute(
                    """
                    UPDATE users
                    SET balance_ton = ROUND(balance_ton - ?, 6)
                    WHERE id=? AND balance_ton >= ?
                    """,
                    (total_ton, user_id, total_ton),
                )
                if cur.rowcount == 0:
                    return None
                request_id = _insert_withdraw_request(
                    cur,
                    (user_id, 0, wallet, 'pending', now, 0, amount_ton, fee_ton, source_amount_stars, source_fee_stars, 'ton'),
                )
                _insert_transaction(
                    cur,
                    (
                        user_id,
                        'withdraw_request_ton',
                        0,
                        'pending',
                        f'wallet={wallet};currency=ton;amount_ton={-amount_ton};fee_ton={fee_ton};source_amount_stars={source_amount_stars};source_fee_stars={source_fee_stars};request={request_id}',
                        now,
                    ),
                )
        _invalidate_user_caches(user_id)
        return request_id

    amount = int(amount)
    fee_amount = int(fee_amount)
    if amount <= 0 or not wallet or fee_amount < 0:
        return None

    total = amount + fee_amount

    request_id = None
    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            cur.execute(
                """
                UPDATE users
                SET balance = balance - ?
                WHERE id=? AND balance >= ?
                """,
                (total, user_id, total),
            )

            if cur.rowcount == 0:
                return None

            request_id = _insert_withdraw_request(
                cur,
                (user_id, amount, wallet, 'pending', now, fee_amount, 0.0, 0.0, amount, fee_amount, 'stars'),
            )

            _insert_transaction(
                cur,
                (
                    user_id,
                    'withdraw_request',
                    -amount,
                    'pending',
                    f'wallet={wallet};request={request_id}',
                    now,
                ),
            )

            if fee_amount > 0:
                _insert_transaction(
                    cur,
                    (
                        user_id,
                        'withdraw_fee',
                        -fee_amount,
                        'done',
                        f'request={request_id}',
                        now,
                    ),
                )

    _invalidate_user_caches(user_id)
    return request_id


def get_pending_withdraws(limit=50):
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_gift_withdrawals_schema(cur)
        rows = conn.execute(
            """
            SELECT id, user_id, amount, wallet, status, created_at, processed_at, processed_by, note, fee_amount, amount_ton, fee_ton, source_amount_stars, source_fee_stars, source_currency
            FROM withdraw_requests
            WHERE status = 'pending'
               OR (status = 'approved' AND COALESCE(note, '') LIKE '%%manual_required=1%%')
            ORDER BY id DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        items = [dict(row) for row in rows]
        for item in items:
            item["wallet"] = display_ton_wallet(item.get("wallet", ""))
        return items


def get_withdraw_request(request_id):
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT id, user_id, amount, wallet, status, created_at, processed_at, processed_by, note, fee_amount, amount_ton, fee_ton, source_amount_stars, source_fee_stars, source_currency
            FROM withdraw_requests
            WHERE id=?
            """,
            (int(request_id),),
        ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["wallet"] = display_ton_wallet(item.get("wallet", ""))
        return item


def get_withdraws(limit=50, user_id=None, ton_only=False):
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_gift_withdrawals_schema(cur)
        where_parts = []
        params = []
        if user_id is not None:
            where_parts.append("user_id = ?")
            params.append(int(user_id))
        if ton_only:
            where_parts.append("(COALESCE(source_currency, 'ton') = 'ton' OR COALESCE(amount_ton, 0) > 0)")
        where_clause = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        rows = conn.execute(
            f"""
            SELECT id, user_id, amount, wallet, status, created_at, processed_at, processed_by, note, fee_amount, amount_ton, fee_ton, source_amount_stars, source_fee_stars, source_currency
            FROM withdraw_requests
            {where_clause}
            ORDER BY id DESC
            LIMIT ?
            """,
            (*params, int(limit)),
        ).fetchall()
        items = [dict(row) for row in rows]
        for item in items:
            item["wallet"] = display_ton_wallet(item.get("wallet", ""))
        return items


def get_auto_paid_withdraw_ton_since(user_id, since_ts):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(amount_ton), 0)
            FROM withdraw_requests
            WHERE user_id=?
              AND status='paid'
              AND COALESCE(amount_ton, 0) > 0
              AND COALESCE(note, '') LIKE '%%auto_withdraw=1%%'
              AND COALESCE(processed_at, created_at, 0) >= ?
            """,
            (int(user_id), int(since_ts or 0)),
        ).fetchone()
        return _round_ton(row[0] if row else 0.0)


def get_user_total_credited_ton(user_id):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(COALESCE(amount_ton, 0)), 0)
            FROM ton_invoices
            WHERE user_id=?
              AND COALESCE(credited_at, 0) > 0
            """,
            (int(user_id),),
        ).fetchone()
        return _round_ton(row[0] if row else 0.0)


def get_user_total_paid_withdraw_ton(user_id):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(COALESCE(amount_ton, 0)), 0)
            FROM withdraw_requests
            WHERE user_id=?
              AND status='paid'
              AND COALESCE(amount_ton, 0) > 0
            """,
            (int(user_id),),
        ).fetchone()
        return _round_ton(row[0] if row else 0.0)


def get_user_withdraw_request_count_since(user_id, since_ts):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*)
            FROM withdraw_requests
            WHERE user_id=?
              AND COALESCE(created_at, 0) >= ?
              AND (COALESCE(source_currency, 'ton') = 'ton' OR COALESCE(amount_ton, 0) > 0)
            """,
            (int(user_id), int(since_ts or 0)),
        ).fetchone()
        return int(row[0] or 0) if row else 0


def get_user_first_confirmed_deposit_ts(user_id):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT MIN(ts)
            FROM (
                SELECT MIN(COALESCE(credited_at, 0)) AS ts
                FROM ton_invoices
                WHERE user_id=?
                  AND COALESCE(credited_at, 0) > 0
                UNION ALL
                SELECT MIN(COALESCE(created_at, 0)) AS ts
                FROM transactions
                WHERE user_id=?
                  AND type='buy_stars'
                  AND status='done'
                  AND COALESCE(amount, 0) > 0
                  AND COALESCE(created_at, 0) > 0
            ) s
            WHERE ts IS NOT NULL AND ts > 0
            """,
            (int(user_id), int(user_id)),
        ).fetchone()
        return int(row[0] or 0) if row else 0


def get_user_withdraw_requested_ton_since(user_id, since_ts):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(COALESCE(amount_ton, 0) + COALESCE(fee_ton, 0)), 0)
            FROM withdraw_requests
            WHERE user_id=?
              AND COALESCE(created_at, 0) >= ?
              AND status IN ('pending', 'approved', 'paid')
              AND (COALESCE(source_currency, 'ton') = 'ton' OR COALESCE(amount_ton, 0) > 0)
            """,
            (int(user_id), int(since_ts or 0)),
        ).fetchone()
        return _round_ton(row[0] if row else 0.0)


def get_user_total_paid_stars(user_id):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(COALESCE(amount, 0)), 0)
            FROM transactions
            WHERE user_id=?
              AND type='buy_stars'
              AND status='done'
              AND COALESCE(amount, 0) > 0
            """,
            (int(user_id),),
        ).fetchone()
        return int(row[0] or 0) if row else 0


def get_user_credited_ton_since(user_id, since_ts):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(COALESCE(amount_ton, 0)), 0)
            FROM ton_invoices
            WHERE user_id=?
              AND COALESCE(credited_at, 0) > 0
              AND COALESCE(credited_at, 0) >= ?
            """,
            (int(user_id), int(since_ts or 0)),
        ).fetchone()
        return _round_ton(row[0] if row else 0.0)


def get_user_paid_stars_since(user_id, since_ts):
    user_id = ensure_user(user_id)
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(COALESCE(amount, 0)), 0)
            FROM transactions
            WHERE user_id=?
              AND type='buy_stars'
              AND status='done'
              AND COALESCE(amount, 0) > 0
              AND COALESCE(created_at, 0) >= ?
            """,
            (int(user_id), int(since_ts or 0)),
        ).fetchone()
        return int(row[0] or 0) if row else 0


def get_admin_wallet_overview(query="", limit=100):
    raw_query = str(query or "").strip()
    q = raw_query.lstrip("@").lower()
    sql = """
        SELECT
            u.id,
            u.username,
            u.first_name,
            u.last_name,
            u.ton_wallet,
            COALESCE(SUM(CASE WHEN wr.status='paid' THEN COALESCE(wr.amount_ton, 0) ELSE 0 END), 0) AS paid_withdraw_ton,
            COALESCE(SUM(CASE WHEN wr.status='paid' AND COALESCE(wr.note, '') LIKE '%%auto_withdraw=1%%' THEN COALESCE(wr.amount_ton, 0) ELSE 0 END), 0) AS auto_paid_withdraw_ton,
            COALESCE(SUM(CASE WHEN wr.status='paid' THEN 1 ELSE 0 END), 0) AS paid_withdraw_count,
            MAX(CASE WHEN wr.status='paid' THEN COALESCE(wr.processed_at, wr.created_at, 0) ELSE 0 END) AS last_paid_at,
            COALESCE((
                SELECT SUM(COALESCE(ti.amount_ton, 0))
                FROM ton_invoices ti
                WHERE ti.user_id = u.id AND COALESCE(ti.credited_at, 0) > 0
            ), 0) AS deposited_ton,
            COALESCE((
                SELECT COUNT(*)
                FROM ton_invoices ti
                WHERE ti.user_id = u.id AND COALESCE(ti.credited_at, 0) > 0
            ), 0) AS deposit_count_ton,
            COALESCE((
                SELECT MAX(COALESCE(ti.credited_at, 0))
                FROM ton_invoices ti
                WHERE ti.user_id = u.id AND COALESCE(ti.credited_at, 0) > 0
            ), 0) AS last_deposit_ton_at,
            COALESCE((
                SELECT SUM(COALESCE(t.amount, 0))
                FROM transactions t
                WHERE t.user_id = u.id
                  AND t.type='buy_stars'
                  AND t.status='done'
                  AND COALESCE(t.amount, 0) > 0
            ), 0) AS deposited_stars,
            COALESCE((
                SELECT COUNT(*)
                FROM transactions t
                WHERE t.user_id = u.id
                  AND t.type='buy_stars'
                  AND t.status='done'
                  AND COALESCE(t.amount, 0) > 0
            ), 0) AS deposit_count_stars,
            COALESCE((
                SELECT MAX(COALESCE(t.created_at, 0))
                FROM transactions t
                WHERE t.user_id = u.id
                  AND t.type='buy_stars'
                  AND t.status='done'
                  AND COALESCE(t.amount, 0) > 0
            ), 0) AS last_deposit_stars_at
        FROM users u
        LEFT JOIN withdraw_requests wr ON wr.user_id = u.id AND COALESCE(wr.amount_ton, 0) > 0
        WHERE TRIM(COALESCE(u.ton_wallet, '')) <> ''
    """
    params = []
    if q:
        sql += """
          AND (
              LOWER(COALESCE(u.username, '')) LIKE ?
              OR LOWER(COALESCE(u.first_name, '')) LIKE ?
              OR LOWER(COALESCE(u.last_name, '')) LIKE ?
              OR LOWER(COALESCE(u.ton_wallet, '')) LIKE ?
              OR CAST(u.id AS TEXT) LIKE ?
          )
        """
        like_value = f"%{q}%"
        params.extend([like_value, like_value, like_value, like_value, like_value])
    sql += """
        GROUP BY u.id, u.username, u.first_name, u.last_name, u.ton_wallet
        ORDER BY paid_withdraw_ton DESC, last_paid_at DESC, u.id DESC
        LIMIT ?
    """
    params.append(int(limit))

    with closing(connect()) as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["ton_wallet"] = display_ton_wallet(item.get("ton_wallet", ""))
            item["paid_withdraw_ton"] = _round_ton(item.get("paid_withdraw_ton", 0.0))
            item["auto_paid_withdraw_ton"] = _round_ton(item.get("auto_paid_withdraw_ton", 0.0))
            item["paid_withdraw_count"] = int(item.get("paid_withdraw_count") or 0)
            item["last_paid_at"] = int(item.get("last_paid_at") or 0)
            item["deposited_ton"] = _round_ton(item.get("deposited_ton", 0.0))
            item["deposited_stars"] = int(item.get("deposited_stars") or 0)
            item["deposit_count_ton"] = int(item.get("deposit_count_ton") or 0)
            item["deposit_count_stars"] = int(item.get("deposit_count_stars") or 0)
            item["deposit_count"] = item["deposit_count_ton"] + item["deposit_count_stars"]
            item["last_deposit_at"] = max(
                int(item.get("last_deposit_ton_at") or 0),
                int(item.get("last_deposit_stars_at") or 0),
            )
            result.append(item)
        return result


def update_withdraw_note(request_id, note="", processed_by=None):
    now = int(time.time())
    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            row = cur.execute("SELECT * FROM withdraw_requests WHERE id=?", (int(request_id),)).fetchone()
            if not row:
                return None

            current = dict(row)
            processed_by_value = current.get("processed_by")
            if processed_by is not None:
                try:
                    processed_by_value = int(processed_by)
                except Exception:
                    processed_by_value = current.get("processed_by")

            cur.execute(
                """
                UPDATE withdraw_requests
                SET note=?, processed_at=?, processed_by=?
                WHERE id=?
                """,
                (str(note or ""), now, processed_by_value, int(request_id)),
            )
        updated = conn.execute("SELECT * FROM withdraw_requests WHERE id=?", (int(request_id),)).fetchone()
        if not updated:
            return None
        item = dict(updated)
        item["wallet"] = display_ton_wallet(item.get("wallet", ""))
        return item


def set_withdraw_status(request_id, status, admin_user_id, note=""):
    status = str(status).strip().lower()
    if status not in {"approved", "rejected", "paid"}:
        raise ValueError("invalid withdraw status")

    now = int(time.time())

    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            row = cur.execute("SELECT * FROM withdraw_requests WHERE id=?", (int(request_id),)).fetchone()
            if not row:
                return None

            current = dict(row)
            current_status = str(current["status"]).strip().lower()

            allowed = {
                "pending": {"approved", "rejected"},
                "approved": {"paid", "rejected"},
            }

            if current_status not in allowed or status not in allowed[current_status]:
                current["wallet"] = display_ton_wallet(current.get("wallet", ""))
                return current

            cur.execute(
                """
                UPDATE withdraw_requests
                SET status=?, processed_at=?, processed_by=?, note=?
                WHERE id=?
                """,
                (status, now, int(admin_user_id), str(note or ""), int(request_id)),
            )

            user_id = int(current["user_id"])
            amount = int(current["amount"])
            fee_amount = int(current.get("fee_amount") or 0)
            source_currency = str(current.get("source_currency") or ("ton" if _safe_float(current.get("amount_ton")) > 0 else "stars")).strip().lower()
            amount_ton = _round_ton(current.get("amount_ton") or 0.0)
            fee_ton = _round_ton(current.get("fee_ton") or 0.0)

            if status == "rejected":
                if source_currency == "ton":
                    refund_ton = _round_ton(amount_ton + fee_ton)
                    cur.execute(
                        "UPDATE users SET balance_ton = ROUND(balance_ton + ?, 6) WHERE id=?",
                        (refund_ton, user_id),
                    )
                    cur.execute(
                        """
                        INSERT INTO transactions(user_id, type, amount, status, meta, created_at)
                        VALUES(?,?,?,?,?,?)
                        """,
                        (
                            user_id,
                            "withdraw_refund_ton",
                            0,
                            "done",
                            f"request={request_id};currency=ton;amount_ton={amount_ton};fee_ton={fee_ton};refund_ton={refund_ton}",
                            now,
                        ),
                    )
                else:
                    refund_total = amount + fee_amount
                    cur.execute(
                        "UPDATE users SET balance = balance + ? WHERE id=?",
                        (refund_total, user_id),
                    )
                    cur.execute(
                        """
                        INSERT INTO transactions(user_id, type, amount, status, meta, created_at)
                        VALUES(?,?,?,?,?,?)
                        """,
                        (
                            user_id,
                            "withdraw_refund",
                            refund_total,
                            "done",
                            f"request={request_id}",
                            now,
                        ),
                    )
            elif status == "approved":
                cur.execute(
                    """
                    INSERT INTO transactions(user_id, type, amount, status, meta, created_at)
                    VALUES(?,?,?,?,?,?)
                    """,
                    (
                        user_id,
                        "withdraw_approved",
                        0,
                        "done",
                        f"request={request_id}",
                        now,
                    ),
                )
            elif status == "paid":
                _insert_transaction(
                    cur,
                    (
                        user_id,
                        "withdraw_paid",
                        0,
                        "done",
                        f"request={request_id};wallet={current['wallet']};note={str(note or '')}",
                        now,
                    ),
                )

        if status == "rejected":
            _invalidate_user_caches(user_id)
        updated = conn.execute("SELECT * FROM withdraw_requests WHERE id=?", (int(request_id),)).fetchone()
        if not updated:
            return None
        item = dict(updated)
        item["wallet"] = display_ton_wallet(item.get("wallet", ""))
        return item


def create_ton_invoice(user_id, invoice_id, amount_ton, amount_nano, stars_credit, payment_link, pay_to_address=""):
    user_id = ensure_user(user_id)
    now = int(time.time())

    amount_ton = float(amount_ton)
    stars_credit = int(stars_credit)
    invoice_id = str(invoice_id).strip()
    amount_nano = str(amount_nano).strip()
    payment_link = str(payment_link).strip()
    pay_to_address = str(pay_to_address or "").strip()

    if not invoice_id:
        raise ValueError("invoice_id is required")

    if amount_ton < float(MIN_TON_DEPOSIT):
        raise ValueError(f"amount_ton must be >= {MIN_TON_DEPOSIT}")

    if stars_credit <= 0:
        raise ValueError("stars_credit must be > 0")

    if not amount_nano:
        raise ValueError("amount_nano is required")

    if not payment_link:
        raise ValueError("payment_link is required")

    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            existing = cur.execute("SELECT id, credited_at FROM ton_invoices WHERE invoice_id=?", (invoice_id,)).fetchone()
            if existing:
                if int(existing["credited_at"] or 0) > 0:
                    return

                cur.execute(
                    """
                    UPDATE ton_invoices
                    SET user_id=?,
                        amount_ton=?,
                        amount_nano=?,
                        stars_credit=?,
                        status='pending',
                        payment_link=?,
                        pay_to_address=?,
                        paid_by_address='',
                        updated_at=?
                    WHERE invoice_id=?
                    """,
                    (
                        user_id,
                        amount_ton,
                        amount_nano,
                        stars_credit,
                        payment_link,
                        pay_to_address,
                        now,
                        invoice_id,
                    ),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO ton_invoices(
                        user_id, invoice_id, amount_ton, amount_nano, stars_credit,
                        status, payment_link, pay_to_address, paid_by_address,
                        created_at, updated_at, credited_at, credit_tx_id
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        user_id,
                        invoice_id,
                        amount_ton,
                        amount_nano,
                        stars_credit,
                        "pending",
                        payment_link,
                        pay_to_address,
                        "",
                        now,
                        now,
                        0,
                        None,
                    ),
                )


def get_ton_invoice(invoice_id):
    with closing(connect()) as conn:
        row = conn.execute("SELECT * FROM ton_invoices WHERE invoice_id=?", (str(invoice_id).strip(),)).fetchone()
        return dict(row) if row else None


def update_ton_invoice_status(invoice_id, status, paid_by_address=""):
    invoice_id = str(invoice_id).strip()
    status = str(status or "pending").strip().lower()
    paid_by_address = str(paid_by_address or "").strip()
    now = int(time.time())

    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            row = cur.execute(
                "SELECT credited_at, status, paid_by_address FROM ton_invoices WHERE invoice_id=?",
                (invoice_id,),
            ).fetchone()

            if not row:
                return False

            if int(row["credited_at"] or 0) > 0:
                return True

            cur.execute(
                """
                UPDATE ton_invoices
                SET status=?, paid_by_address=?, updated_at=?
                WHERE invoice_id=?
                """,
                (
                    status,
                    paid_by_address or str(row["paid_by_address"] or ""),
                    now,
                    invoice_id,
                ),
            )
            return True


def has_pending_invoice(user_id, seconds=120):
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT id
            FROM ton_invoices
            WHERE user_id=? AND status='pending' AND created_at>?
            ORDER BY id DESC
            LIMIT 1
            """,
            (int(user_id), int(time.time()) - int(seconds)),
        ).fetchone()
        return bool(row)


def get_reusable_pending_ton_invoice(user_id, amount_ton, seconds=None):
    try:
        amount_ton = _round_ton(float(amount_ton or 0.0))
    except Exception:
        amount_ton = 0.0
    if amount_ton <= 0:
        return None

    if seconds is None:
        try:
            seconds = max(60, int(TON_INVOICE_LIFETIME or 300) - 15)
        except Exception:
            seconds = 285

    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT *
            FROM ton_invoices
            WHERE user_id=?
              AND status='pending'
              AND credited_at=0
              AND created_at>=?
              AND ABS(amount_ton - ?) < 0.000001
            ORDER BY id DESC
            LIMIT 1
            """,
            (int(user_id), int(time.time()) - int(seconds), float(amount_ton)),
        ).fetchone()
        return dict(row) if row else None


def mark_ton_invoice_paid_and_credit(invoice_id, paid_by_address="", source="poll", pay_to_address="", credit_meta=""):
    now = int(time.time())
    invoice_id = str(invoice_id).strip()
    paid_by_address = str(paid_by_address or "").strip()
    source = str(source or "poll").strip()
    pay_to_address = str(pay_to_address or "").strip()
    credit_meta = str(credit_meta or "").strip()

    with closing(connect()) as conn:
        try:
            with immediate_transaction(conn) as cur:
                row = cur.execute(
                    "SELECT * FROM ton_invoices WHERE invoice_id=?",
                    (invoice_id,),
                ).fetchone()

                if not row:
                    return {"ok": False, "error": "not_found"}

                inv = dict(row)

                if int(inv.get("credited_at") or 0) > 0:
                    return {
                        "ok": True,
                        "credited": False,
                        "already_done": True,
                        "invoice": inv,
                    }

                if float(inv["amount_ton"]) < float(MIN_TON_DEPOSIT):
                    return {
                        "ok": False,
                        "error": "amount_too_small",
                        "invoice": inv,
                    }

                expected_wallet = str(TON_WALLET or "").strip()
                invoice_wallet = str(inv.get("pay_to_address") or "").strip() or pay_to_address
                if pay_to_address and not str(inv.get("pay_to_address") or "").strip():
                    cur.execute(
                        "UPDATE ton_invoices SET pay_to_address=?, updated_at=? WHERE invoice_id=?",
                        (pay_to_address, now, invoice_id),
                    )
                    inv["pay_to_address"] = pay_to_address
                if expected_wallet:
                    if not invoice_wallet:
                        return {
                            "ok": False,
                            "error": "invoice_wallet_missing",
                            "invoice": inv,
                        }
                    if not _wallets_equal(invoice_wallet, expected_wallet):
                        return {
                            "ok": False,
                            "error": "invoice_wallet_mismatch",
                            "invoice": inv,
                        }

                cur.execute(
                    """
                    UPDATE ton_invoices
                    SET status='paid', paid_by_address=?, updated_at=?
                    WHERE invoice_id=? AND credited_at=0
                    """,
                    (paid_by_address, now, invoice_id),
                )

                amount_ton = _round_ton(inv.get("amount_ton") or 0.0)
                stars_credit = int(inv.get("stars_credit") or 0)

                cur.execute(
                    """
                    UPDATE users
                    SET balance_ton = ROUND(balance_ton + ?, 6)
                    WHERE id=?
                    """,
                    (amount_ton, int(inv["user_id"])),
                )

                tx_meta = f"invoice={invoice_id};source={source};paid_by_address={paid_by_address};currency=ton;amount_ton={amount_ton};stars_equiv={stars_credit}"
                if credit_meta:
                    tx_meta = f"{tx_meta};{credit_meta}"
                tx_id = _insert_transaction(
                    cur,
                    (
                        int(inv["user_id"]),
                        "deposit_ton",
                        0,
                        "done",
                        tx_meta,
                        now,
                    ),
                )

                cur.execute(
                    """
                    UPDATE ton_invoices
                    SET credited_at=?, credit_tx_id=?, updated_at=?
                    WHERE invoice_id=? AND credited_at=0
                    """,
                    (now, tx_id, now, invoice_id),
                )

                if cur.rowcount == 0:
                    raise _RollbackReturn(
                        {
                            "ok": True,
                            "credited": False,
                            "already_done": True,
                            "invoice": inv,
                        }
                    )

                _db().process_referral_milestone_rewards_for_referred(int(inv["user_id"]), cur=cur)
        except _RollbackReturn as exc:
            return exc.payload

        _invalidate_user_caches(int(inv["user_id"]))
        updated = get_ton_invoice(invoice_id)
        return {
            "ok": True,
            "credited": True,
            "already_done": False,
            "invoice": updated,
        }



def register_device_link(user_id, fingerprint, ip_address="", user_agent=""):
    user_id = ensure_user(user_id)
    fingerprint = str(fingerprint or "").strip()
    ip_address = str(ip_address or "").strip()
    user_agent = str(user_agent or "").strip()[:300]

    if not fingerprint:
        return {"ok": False, "fingerprint": ""}

    now = int(time.time())

    with closing(connect()) as conn:
        with immediate_transaction(conn) as cur:
            row = cur.execute(
                "SELECT id FROM device_links WHERE user_id=? AND fingerprint=?",
                (int(user_id), fingerprint),
            ).fetchone()

            if row:
                cur.execute(
                    "UPDATE device_links SET last_seen=?, ip_address=?, user_agent=? WHERE id=?",
                    (now, ip_address, user_agent, int(row["id"])),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO device_links(user_id, fingerprint, ip_address, user_agent, first_seen, last_seen)
                    VALUES(?,?,?,?,?,?)
                    """,
                    (int(user_id), fingerprint, ip_address, user_agent, now, now),
                )

    return {"ok": True, "fingerprint": fingerprint}


def get_device_link_summary(fingerprint, exclude_user_id=None, seconds=2592000):
    fingerprint = str(fingerprint or "").strip()
    if not fingerprint:
        return {"users_count": 0, "user_ids": []}

    query = """
        SELECT DISTINCT user_id
        FROM device_links
        WHERE fingerprint=? AND last_seen>=?
    """
    params = [fingerprint, int(time.time()) - int(seconds)]

    if exclude_user_id is not None:
        query += " AND user_id != ?"
        params.append(int(exclude_user_id))

    with closing(connect()) as conn:
        rows = conn.execute(query, tuple(params)).fetchall()
        user_ids = [int(r["user_id"]) for r in rows]
        return {"users_count": len(user_ids), "user_ids": user_ids}


def count_recent_ton_invoice_attempts(user_id, seconds=3600):
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM ton_invoices
            WHERE user_id=? AND created_at>=?
            """,
            (int(user_id), int(time.time()) - int(seconds)),
        ).fetchone()
        return int(row["c"] or 0) if row else 0


def count_recent_paid_invoices(user_id, seconds=86400):
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM ton_invoices
            WHERE user_id=? AND credited_at>0 AND credited_at>=?
            """,
            (int(user_id), int(time.time()) - int(seconds)),
        ).fetchone()
        return int(row["c"] or 0) if row else 0


def count_recent_paid_invoices_by_fingerprint(fingerprint, seconds=86400):
    fingerprint = str(fingerprint or "").strip()
    if not fingerprint:
        return 0

    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT COUNT(DISTINCT t.invoice_id) AS c
            FROM ton_invoices t
            JOIN device_links d ON d.user_id = t.user_id
            WHERE d.fingerprint=? AND t.credited_at>0 AND t.credited_at>=?
            """,
            (fingerprint, int(time.time()) - int(seconds)),
        ).fetchone()
        return int(row["c"] or 0) if row else 0


def add_abuse_event(user_id, event_type, score=0, meta=""):
    with closing(connect()) as conn:
        cur = conn.cursor()
        _ensure_gift_withdrawals_schema(cur)
        conn.execute(
            """
            INSERT INTO abuse_events(user_id, event_type, score, meta, created_at)
            VALUES(?,?,?,?,?)
            """,
            (int(user_id), str(event_type), int(score), str(meta or "")[:500], int(time.time())),
        )
        conn.commit()


def has_recent_abuse_event(user_id, event_type, seconds=3600):
    event_type = str(event_type or "").strip()
    if not event_type:
        return False
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT 1
            FROM abuse_events
            WHERE user_id=? AND event_type=? AND created_at>=?
            LIMIT 1
            """,
            (int(user_id), event_type, int(time.time()) - int(seconds)),
        ).fetchone()
        return bool(row)


def has_ton_deposit_chain_reference(chain_tx_hash="", chain_msg_hash=""):
    chain_tx_hash = str(chain_tx_hash or "").strip()
    chain_msg_hash = str(chain_msg_hash or "").strip()
    if not chain_tx_hash and not chain_msg_hash:
        return False

    where_parts = ["type='deposit_ton'", "status='done'"]
    params = []
    if chain_tx_hash:
        where_parts.append("meta LIKE ?")
        params.append(f"%chain_tx_hash={chain_tx_hash}%")
    if chain_msg_hash:
        where_parts.append("meta LIKE ?")
        params.append(f"%chain_msg_hash={chain_msg_hash}%")

    with closing(connect()) as conn:
        row = conn.execute(
            f"""
            SELECT 1
            FROM transactions
            WHERE {' OR '.join(f'({part})' for part in where_parts[2:])}
              AND {where_parts[0]}
              AND {where_parts[1]}
            LIMIT 1
            """,
            tuple(params),
        ).fetchone()
        return bool(row)


def get_recent_abuse_score(user_id, seconds=86400):
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(score), 0) AS total
            FROM abuse_events
            WHERE user_id=? AND created_at>=?
            """,
            (int(user_id), int(time.time()) - int(seconds)),
        ).fetchone()
        return int(row["total"] or 0) if row else 0


__all__ = [
    'create_withdraw_request',
    'get_pending_withdraws',
    'get_withdraw_request',
    'get_withdraws',
    'get_auto_paid_withdraw_ton_since',
    'get_user_total_credited_ton',
    'get_user_total_paid_withdraw_ton',
    'get_user_withdraw_request_count_since',
    'get_user_first_confirmed_deposit_ts',
    'get_user_withdraw_requested_ton_since',
    'get_user_total_paid_stars',
    'get_user_credited_ton_since',
    'get_user_paid_stars_since',
    'get_admin_wallet_overview',
    'update_withdraw_note',
    'set_withdraw_status',
    'create_ton_invoice',
    'get_ton_invoice',
    'update_ton_invoice_status',
    'has_pending_invoice',
    'mark_ton_invoice_paid_and_credit',
    'register_device_link',
    'get_device_link_summary',
    'count_recent_ton_invoice_attempts',
    'count_recent_paid_invoices',
    'count_recent_paid_invoices_by_fingerprint',
    'add_abuse_event',
    'has_recent_abuse_event',
    'get_recent_abuse_score',
]
