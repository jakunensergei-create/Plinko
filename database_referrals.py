import time
from contextlib import closing

from config import REFERRAL_ACTIVE_REWARD_STEP, REFERRAL_ACTIVE_REWARD_TON, _normalize_percent

from db_sql import sql_in_list, sql_insert_or_ignore
from db_tx import immediate_transaction


class _DbProxy:
    def __getattr__(self, name):
        import database as database_module
        return getattr(database_module, name)


_db = _DbProxy()


_REFERRAL_STATUS_PENDING = "pending"
_REFERRAL_STATUS_ACTIVE = "active"
_REFERRAL_STATUS_BLOCKED = "blocked"
_REFERRAL_RECHECK_SECONDS = 2592000
_REFERRAL_ACTIVITY_MIN_TON = 1.0
_REFERRAL_PLAY_TX_TYPES = (
    "bet",
    "lucky_bet",
    "crash_bet",
    "pvp_join",
    "case_open_ton",
    "mines_bet",
)


def _split_risk_flags(value):
    return {part.strip() for part in str(value or "").split(",") if part.strip()}


def _join_risk_flags(flags):
    return ",".join(sorted({str(flag).strip() for flag in (flags or []) if str(flag).strip()}))


def _extract_referral_ton_activity_from_tx(row):
    tx_type = str(row["type"] or "")
    if tx_type not in _REFERRAL_PLAY_TX_TYPES:
        return 0.0

    meta = _db._parse_meta_pairs(row["meta"] if "meta" in row.keys() else "")
    currency = str(meta.get("currency") or "").strip().lower()

    amount_ton = _db._safe_float(meta.get("bet_ton"), 0.0)
    if amount_ton <= 0:
        amount_ton = _db._safe_float(meta.get("amount_ton"), 0.0)
    if amount_ton <= 0:
        amount_ton = _db._safe_float(meta.get("ton"), 0.0)
    if amount_ton <= 0 and currency == "ton":
        amount_ton = abs(_db._safe_float(row["amount"], 0.0))
    if amount_ton <= 0:
        return 0.0
    return _db._round_ton(amount_ton)


def _user_has_referral_activity(cur, user_id, *, min_started_at=0):
    user_id = int(user_id or 0)
    min_started_at = int(min_started_at or 0)
    if user_id <= 0:
        return False

    deposit_row = cur.execute(
        """
        SELECT COALESCE(SUM(amount_ton), 0) AS total_deposit_ton
        FROM ton_invoices
        WHERE user_id = ?
          AND credited_at > 0
          AND credited_at >= ?
        """,
        (user_id, min_started_at),
    ).fetchone()
    total_deposit_ton = _db._round_ton(_db._safe_float(deposit_row["total_deposit_ton"] if deposit_row else 0.0, 0.0))
    if total_deposit_ton >= _REFERRAL_ACTIVITY_MIN_TON:
        return True

    tx_rows = cur.execute(
        f"""
        SELECT type, amount, meta
        FROM transactions
        WHERE user_id = ?
          AND status = 'done'
          AND created_at >= ?
          AND {sql_in_list('type', len(_REFERRAL_PLAY_TX_TYPES))}
        ORDER BY id ASC
        """,
        (user_id, min_started_at, *_REFERRAL_PLAY_TX_TYPES),
    ).fetchall()
    total_played_ton = 0.0
    for row in tx_rows:
        total_played_ton = _db._round_ton(total_played_ton + _extract_referral_ton_activity_from_tx(row))
        if total_played_ton >= _REFERRAL_ACTIVITY_MIN_TON:
            return True

    return False


def _users_share_recent_fingerprint(cur, left_user_id, right_user_id):
    row = cur.execute(
        """
        SELECT 1
        FROM device_links dl1
        JOIN device_links dl2
          ON dl1.fingerprint = dl2.fingerprint
        WHERE dl1.user_id = ?
          AND dl2.user_id = ?
          AND dl1.fingerprint != ''
          AND dl1.last_seen >= ?
          AND dl2.last_seen >= ?
        LIMIT 1
        """,
        (
            int(left_user_id),
            int(right_user_id),
            int(time.time()) - _REFERRAL_RECHECK_SECONDS,
            int(time.time()) - _REFERRAL_RECHECK_SECONDS,
        ),
    ).fetchone()
    return bool(row)


def _users_share_recent_ip(cur, left_user_id, right_user_id):
    row = cur.execute(
        """
        SELECT 1
        FROM device_links dl1
        JOIN device_links dl2
          ON dl1.ip_address = dl2.ip_address
        WHERE dl1.user_id = ?
          AND dl2.user_id = ?
          AND dl1.ip_address != ''
          AND dl1.last_seen >= ?
          AND dl2.last_seen >= ?
        LIMIT 1
        """,
        (
            int(left_user_id),
            int(right_user_id),
            int(time.time()) - _REFERRAL_RECHECK_SECONDS,
            int(time.time()) - _REFERRAL_RECHECK_SECONDS,
        ),
    ).fetchone()
    return bool(row)


def _users_share_wallet(cur, left_user_id, right_user_id):
    rows = cur.execute(
        "SELECT id, ton_wallet FROM users WHERE id IN (?, ?)",
        (int(left_user_id), int(right_user_id)),
    ).fetchall()
    wallet_by_user = {int(item["id"]): str(item["ton_wallet"] or "").strip() for item in rows}
    left_wallet = wallet_by_user.get(int(left_user_id), "")
    right_wallet = wallet_by_user.get(int(right_user_id), "")
    if not left_wallet or not right_wallet:
        return False
    return _db.ton_wallets_equal(left_wallet, right_wallet)


def _evaluate_referral_status(cur, referrer_id, referred_id, *, allow_current_activity=False, min_started_at=0):
    referrer_id = int(referrer_id or 0)
    referred_id = int(referred_id or 0)
    flags = set()

    if referrer_id <= 0 or referred_id <= 0 or referrer_id == referred_id:
        flags.add("invalid_referral")
        return _REFERRAL_STATUS_BLOCKED, _join_risk_flags(flags), "invalid_referral"

    if _users_share_recent_fingerprint(cur, referrer_id, referred_id):
        flags.add("same_fingerprint")
        return _REFERRAL_STATUS_BLOCKED, _join_risk_flags(flags), "same_device"

    if _users_share_wallet(cur, referrer_id, referred_id):
        flags.add("same_wallet")
        return _REFERRAL_STATUS_BLOCKED, _join_risk_flags(flags), "same_wallet"

    if _users_share_recent_ip(cur, referrer_id, referred_id):
        flags.add("shared_ip")

    has_activity = _user_has_referral_activity(cur, referred_id, min_started_at=min_started_at)
    if not has_activity:
        return _REFERRAL_STATUS_PENDING, _join_risk_flags(flags), "awaiting_activity"

    return _REFERRAL_STATUS_ACTIVE, _join_risk_flags(flags), "trusted_activity"


def _refresh_referral_row(cur, row, *, allow_current_activity=False):
    if not row:
        return None

    referrer_id = int(row["referrer_id"] or 0)
    referred_id = int(row["referred_id"] or 0)
    referral_created_at = int(row["created_at"] or 0) if "created_at" in row.keys() else 0
    status, flags_text, reason = _evaluate_referral_status(
        cur,
        referrer_id,
        referred_id,
        allow_current_activity=allow_current_activity,
        min_started_at=referral_created_at,
    )
    existing_flags = _split_risk_flags(row["risk_flags"] if "risk_flags" in row.keys() else "")
    merged_flags = _join_risk_flags(existing_flags.union(_split_risk_flags(flags_text)))
    now = int(time.time())
    cur.execute(
        """
        UPDATE referrals
        SET status=?,
            risk_flags=?,
            review_reason=?,
            activated_at=CASE
                WHEN ? = 'active' AND COALESCE(activated_at, 0) <= 0 THEN ?
                ELSE COALESCE(activated_at, 0)
            END
        WHERE referred_id=?
        """,
        (status, merged_flags, reason, status, now, referred_id),
    )
    updated = cur.execute("SELECT * FROM referrals WHERE referred_id=?", (referred_id,)).fetchone()
    return dict(updated) if updated else None


def refresh_referral_statuses_for_user(user_id, cur=None, *, allow_current_activity=False):
    user_id = int(user_id or 0)
    if user_id <= 0:
        return []

    external_cur = cur is not None
    if external_cur:
        rows = cur.execute(
            "SELECT * FROM referrals WHERE referred_id=? OR referrer_id=? ORDER BY id ASC",
            (user_id, user_id),
        ).fetchall()
        refreshed = []
        for row in rows:
            item = _refresh_referral_row(cur, row, allow_current_activity=allow_current_activity and int(row["referred_id"] or 0) == user_id)
            if item:
                refreshed.append(item)
        return refreshed

    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            return refresh_referral_statuses_for_user(user_id, cur=cur, allow_current_activity=allow_current_activity)


def register_referral(user_id, ref_code):
    user_id = _db.ensure_user(user_id)
    ref_code = str(ref_code or "").strip()
    if not ref_code:
        return False

    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            me = cur.execute("SELECT referrer_id FROM users WHERE id=?", (user_id,)).fetchone()
            if me and me["referrer_id"]:
                return False

            referrer = cur.execute("SELECT id FROM users WHERE referral_code=?", (ref_code,)).fetchone()
            if not referrer:
                return False

            referrer_id = int(referrer["id"])
            if referrer_id == user_id:
                return False

            exists = cur.execute("SELECT id FROM referrals WHERE referred_id=?", (user_id,)).fetchone()
            if exists:
                return False

            now = int(time.time())
            cur.execute("UPDATE users SET referrer_id=? WHERE id=?", (referrer_id, user_id))
            cur.execute(
                """
                INSERT INTO referrals(referrer_id, referred_id, bonus_amount, created_at, status, risk_flags, review_reason, activated_at)
                VALUES(?,?,?,?,?,?,?,?)
                """,
                (referrer_id, user_id, 0, now, _REFERRAL_STATUS_PENDING, "", "awaiting_activity", 0),
            )
            row = cur.execute("SELECT * FROM referrals WHERE referred_id=?", (user_id,)).fetchone()
            _refresh_referral_row(cur, row)
            cur.execute("UPDATE users SET referrals_count = referrals_count + 1 WHERE id=?", (referrer_id,))

    return True


def convert_stars_to_ton(user_id, amount_stars, fee_percent=0.10, min_amount_stars=100, stars_rate=None):
    user_id = _db.ensure_user(user_id)
    amount_stars = int(amount_stars or 0)
    fee_percent = max(0.0, float(fee_percent or 0.0))
    min_amount_stars = max(1, int(min_amount_stars or 1))
    if amount_stars < min_amount_stars:
        return {"ok": False, "error": "amount_too_small", "min_amount_stars": min_amount_stars}

    if stars_rate is None:
        try:
            from config import get_stars_per_ton

            stars_rate = _db._safe_float(get_stars_per_ton(), 0.0)
        except Exception:
            stars_rate = 0.0
    if stars_rate <= 0:
        return {"ok": False, "error": "invalid_rate"}

    fee_stars = max(1, int(round(amount_stars * fee_percent))) if fee_percent > 0 else 0
    net_stars = max(0, amount_stars - fee_stars)
    credited_ton = _db._round_stars_to_ton(net_stars, stars_rate)
    if credited_ton <= 0:
        return {"ok": False, "error": "invalid_amount"}

    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            cur.execute(
                "UPDATE users SET balance = balance - ? WHERE id=? AND balance >= ?",
                (amount_stars, int(user_id), amount_stars),
            )
            if cur.rowcount == 0:
                return {"ok": False, "error": "insufficient_balance"}
            cur.execute(
                "UPDATE users SET balance_ton = ROUND(balance_ton + ?, 6) WHERE id=?",
                (credited_ton, int(user_id)),
            )
            now = int(time.time())
            cur.execute(
                "INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)",
                (int(user_id), "convert_to_ton", -amount_stars, "done", f"fee_stars={fee_stars};net_stars={net_stars};credited_ton={credited_ton};rate={stars_rate}", now),
            )
            cur.execute(
                "INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)",
                (int(user_id), "convert_to_ton_credit", 0, "done", f"currency=ton;amount_ton={credited_ton};source_stars={amount_stars};fee_stars={fee_stars};rate={stars_rate}", now),
            )

    return {
        "ok": True,
        "fee_stars": fee_stars,
        "net_stars": net_stars,
        "credited_ton": credited_ton,
        "balance_stars": _db.get_user(user_id),
        "balance_ton": _db.get_user_ton_balance(user_id),
        "rate": stars_rate,
    }


def get_referrer_id(user_id):
    _db.ensure_user(user_id)
    with closing(_db.connect()) as conn:
        row = conn.execute("SELECT referrer_id FROM users WHERE id=?", (int(user_id),)).fetchone()
        return int(row["referrer_id"]) if row and row["referrer_id"] else None

def _count_active_referrals_by_referrer(referrer_id, cur):
    referrer_id = int(referrer_id or 0)
    if referrer_id <= 0:
        return 0

    refresh_referral_statuses_for_user(referrer_id, cur=cur)
    row = cur.execute(
        """
        SELECT COUNT(*) AS total
        FROM referrals r
        WHERE r.referrer_id=?
          AND r.status='active'
        """,
        (referrer_id,),
    ).fetchone()
    return int(row["total"] or 0) if row else 0


def process_referral_milestone_rewards_for_referrer(referrer_id, cur=None):
    referrer_id = int(referrer_id or 0)
    step_size = int(REFERRAL_ACTIVE_REWARD_STEP or 0)
    reward_ton = _db._round_ton(REFERRAL_ACTIVE_REWARD_TON)
    if referrer_id <= 0 or step_size <= 0 or reward_ton <= 0:
        return {"ok": False, "active_count": 0, "rewarded_steps": 0, "awarded_steps": 0, "reward_ton": 0.0}

    external_cur = cur is not None
    if external_cur:
        active_count = _count_active_referrals_by_referrer(referrer_id, cur)
        row = cur.execute("SELECT referral_rewarded_steps FROM users WHERE id=?", (referrer_id,)).fetchone()
        rewarded_steps = int(row["referral_rewarded_steps"] or 0) if row else 0
        eligible_steps = active_count // step_size
        awarded_steps = max(0, eligible_steps - rewarded_steps)
        total_reward_ton = _db._round_ton(awarded_steps * reward_ton)
        if awarded_steps <= 0 or total_reward_ton <= 0:
            return {"ok": True, "active_count": active_count, "rewarded_steps": rewarded_steps, "awarded_steps": 0, "reward_ton": 0.0}

        now = int(time.time())
        cur.execute(
            """
            UPDATE users
            SET balance_ton = ROUND(balance_ton + ?, 6),
                referral_earnings = ROUND(COALESCE(referral_earnings, 0) + ?, 6),
                referral_rewarded_steps = ?
            WHERE id=?
            """,
            (total_reward_ton, total_reward_ton, eligible_steps, referrer_id),
        )
        cur.execute(
            """
            INSERT INTO transactions(user_id, type, amount, status, meta, created_at)
            VALUES(?,?,?,?,?,?)
            """,
            (
                referrer_id,
                "ref_active_bonus_ton",
                0,
                "done",
                f"currency=ton;amount_ton={total_reward_ton};step_size={step_size};step_reward_ton={reward_ton};awarded_steps={awarded_steps};active_count={active_count}",
                now,
            ),
        )
        return {"ok": True, "active_count": active_count, "rewarded_steps": eligible_steps, "awarded_steps": awarded_steps, "reward_ton": total_reward_ton}

    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            return process_referral_milestone_rewards_for_referrer(referrer_id, cur=cur)


def process_referral_milestone_rewards_for_referred(referred_id, cur=None):
    referred_id = int(referred_id or 0)
    if referred_id <= 0:
        return {"ok": False, "active_count": 0, "rewarded_steps": 0, "awarded_steps": 0, "reward_ton": 0.0}

    external_cur = cur is not None
    if external_cur:
        row = cur.execute("SELECT referrer_id FROM users WHERE id=?", (referred_id,)).fetchone()
        referrer_id = int(row["referrer_id"] or 0) if row else 0
        if not referrer_id or referrer_id == referred_id:
            return {"ok": False, "active_count": 0, "rewarded_steps": 0, "awarded_steps": 0, "reward_ton": 0.0}
        return process_referral_milestone_rewards_for_referrer(referrer_id, cur=cur)

    referrer_id = get_referrer_id(referred_id)
    if not referrer_id or int(referrer_id) == referred_id:
        return {"ok": False, "active_count": 0, "rewarded_steps": 0, "awarded_steps": 0, "reward_ton": 0.0}
    return process_referral_milestone_rewards_for_referrer(referrer_id)


def award_referral(referrer_id, referred_id, amount):
    if not referrer_id or int(amount) <= 0:
        return 0
    bonus = int(amount)
    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            rows = refresh_referral_statuses_for_user(int(referred_id), cur=cur, allow_current_activity=True)
            referral_row = next((row for row in rows if int(row.get("referred_id") or 0) == int(referred_id)), None)
            if not referral_row or str(referral_row.get("status") or "") != _REFERRAL_STATUS_ACTIVE:
                return 0
            cur.execute(
                """
                UPDATE users
                SET balance=balance+?, referral_earnings=referral_earnings+?, total_win=total_win+?
                WHERE id=?
                """,
                (bonus, bonus, bonus, int(referrer_id)),
            )
            cur.execute("UPDATE referrals SET bonus_amount = bonus_amount + ? WHERE referred_id=?", (bonus, int(referred_id)))
            cur.execute(
                """
                INSERT INTO transactions(user_id, type, amount, status, meta, created_at)
                VALUES(?,?,?,?,?,?)
                """,
                (int(referrer_id), "ref_bonus", bonus, "done", f"from={referred_id}", int(time.time())),
            )
    return bonus


def award_referral_loss_ton(referred_id, loss_ton, source="game", extra_meta="", cur=None):
    referred_id = int(referred_id or 0)
    loss_ton = _db._round_ton(loss_ton)
    if referred_id <= 0 or loss_ton <= 0:
        return 0.0

    try:
        from config import REFERRAL_LOSS_PERCENT
    except Exception:
        REFERRAL_LOSS_PERCENT = 0.10

    percent = _normalize_percent(REFERRAL_LOSS_PERCENT)
    if percent <= 0:
        return 0.0

    external_cur = cur is not None
    if external_cur:
        cur.execute(
            sql_insert_or_ignore(
                "users",
                ("id", "balance", "balance_ton", "last_daily", "total_win", "created_at", "referral_code", "ton_wallet"),
            ),
            (referred_id, 0, 0.0, 0, 0, int(time.time()), _db._generate_ref_code(), ""),
        )
        refresh_referral_statuses_for_user(referred_id, cur=cur, allow_current_activity=True)
        referral_row = cur.execute(
            "SELECT referrer_id, status FROM referrals WHERE referred_id=?",
            (referred_id,),
        ).fetchone()
        referrer_id = int(referral_row["referrer_id"]) if referral_row and referral_row["referrer_id"] else 0
        referral_status = str(referral_row["status"] or "") if referral_row else ""
        if not referrer_id or referrer_id == referred_id or referral_status != _REFERRAL_STATUS_ACTIVE:
            return 0.0

        bonus_ton = _db._round_ton(loss_ton * percent)
        if bonus_ton <= 0:
            return 0.0

        now = int(time.time())
        cur.execute("UPDATE users SET balance_ton = ROUND(balance_ton + ?, 6), referral_earnings = ROUND(COALESCE(referral_earnings, 0) + ?, 6) WHERE id=?", (bonus_ton, bonus_ton, int(referrer_id)))
        cur.execute("UPDATE referrals SET bonus_amount = ROUND(COALESCE(bonus_amount, 0) + ?, 6) WHERE referred_id=?", (bonus_ton, referred_id))
        meta = f"from={referred_id};source={source};loss_ton={loss_ton};percent={percent};currency=ton;amount_ton={bonus_ton}"
        if extra_meta:
            meta += ";" + str(extra_meta).strip(";")
        cur.execute(
            "INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)",
            (int(referrer_id), "ref_loss_bonus_ton", 0, "done", meta, now),
        )
        return bonus_ton

    referred_id = _db.ensure_user(referred_id)
    with closing(_db.connect()) as conn:
        with immediate_transaction(conn) as cur:
            refresh_referral_statuses_for_user(referred_id, cur=cur, allow_current_activity=True)
            referral_row = cur.execute(
                "SELECT referrer_id, status FROM referrals WHERE referred_id=?",
                (int(referred_id),),
            ).fetchone()
            referrer_id = int(referral_row["referrer_id"]) if referral_row and referral_row["referrer_id"] else 0
            referral_status = str(referral_row["status"] or "") if referral_row else ""
            if not referrer_id or referrer_id == int(referred_id) or referral_status != _REFERRAL_STATUS_ACTIVE:
                return 0.0

            bonus_ton = _db._round_ton(loss_ton * percent)
            if bonus_ton <= 0:
                return 0.0

            now = int(time.time())
            cur.execute("UPDATE users SET balance_ton = ROUND(balance_ton + ?, 6), referral_earnings = ROUND(COALESCE(referral_earnings, 0) + ?, 6) WHERE id=?", (bonus_ton, bonus_ton, int(referrer_id)))
            cur.execute("UPDATE referrals SET bonus_amount = ROUND(COALESCE(bonus_amount, 0) + ?, 6) WHERE referred_id=?", (bonus_ton, int(referred_id)))
            meta = f"from={referred_id};source={source};loss_ton={loss_ton};percent={percent};currency=ton;amount_ton={bonus_ton}"
            if extra_meta:
                meta += ";" + str(extra_meta).strip(";")
            cur.execute(
                "INSERT INTO transactions(user_id, type, amount, status, meta, created_at) VALUES(?,?,?,?,?,?)",
                (int(referrer_id), "ref_loss_bonus_ton", 0, "done", meta, now),
            )
            return bonus_ton


def get_referral_stats(user_id):
    _db.ensure_user(user_id)
    process_referral_milestone_rewards_for_referrer(user_id)
    with closing(_db.connect()) as conn:
        refresh_referral_statuses_for_user(user_id, cur=conn)
        profile = conn.execute(
            """
            SELECT referral_code, referral_earnings, referrals_count, referral_rewarded_steps
            FROM users
            WHERE id=?
            """,
            (int(user_id),),
        ).fetchone()
        active_count = _count_active_referrals_by_referrer(int(user_id), conn)
        step_size = int(REFERRAL_ACTIVE_REWARD_STEP or 0)
        rewarded_steps = int(profile["referral_rewarded_steps"] or 0) if profile else 0
        next_goal = ((active_count // step_size) + 1) * step_size if step_size > 0 else 0
        remaining_to_next = max(0, next_goal - active_count) if next_goal > 0 else 0
        recent = conn.execute(
            """
            SELECT
                r.referred_id,
                r.bonus_amount,
                r.created_at,
                r.status,
                r.risk_flags,
                r.review_reason
            FROM referrals r
            WHERE r.referrer_id=?
            ORDER BY r.id DESC
            LIMIT 10
            """,
            (int(user_id),),
        ).fetchall()
        return {
            "code": profile["referral_code"] if profile else "",
            "earnings": _db._round_ton(profile["referral_earnings"]) if profile else 0.0,
            "count": active_count,
            "total_count": int(profile["referrals_count"]) if profile else 0,
            "reward_step": step_size,
            "reward_ton": _db._round_ton(REFERRAL_ACTIVE_REWARD_TON),
            "rewarded_steps": rewarded_steps,
            "next_goal": next_goal,
            "remaining_to_next": remaining_to_next,
            "recent": [
                {
                    "user_mask": _db.mask_user(r["referred_id"]),
                    "bonus_amount": _db._round_ton(r["bonus_amount"]),
                    "created_at": r["created_at"],
                    "is_active": str(r["status"] or "") == _REFERRAL_STATUS_ACTIVE,
                    "status": str(r["status"] or _REFERRAL_STATUS_PENDING),
                    "risk_flags": [flag for flag in str(r["risk_flags"] or "").split(",") if flag],
                    "review_reason": str(r["review_reason"] or ""),
                }
                for r in recent
            ],
        }


__all__ = [
    "register_referral",
    "convert_stars_to_ton",
    "get_referrer_id",
    "process_referral_milestone_rewards_for_referrer",
    "process_referral_milestone_rewards_for_referred",
    "refresh_referral_statuses_for_user",
    "award_referral",
    "award_referral_loss_ton",
    "get_referral_stats",
]
