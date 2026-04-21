import time
from contextlib import closing

from db_sql import sql_in_list, sql_upsert


class _DbProxy:
    def __getattr__(self, name):
        import database as database_module
        return getattr(database_module, name)


_db = _DbProxy()


def get_crash_user_settings(user_id):
    user_id = _db.ensure_user(user_id)
    with closing(_db.connect()) as conn:
        row = conn.execute(
            "SELECT auto_cashout_value, auto_cashout_enabled, updated_at FROM crash_user_settings WHERE user_id=?",
            (user_id,),
        ).fetchone()
        if not row:
            return {"auto_cashout_value": 1.0, "auto_cashout_enabled": False, "updated_at": 0}
        return {
            "auto_cashout_value": max(1.0, float(row["auto_cashout_value"] or 1.0)),
            "auto_cashout_enabled": bool(row["auto_cashout_enabled"]),
            "updated_at": int(row["updated_at"] or 0),
        }


def set_crash_user_settings(user_id, auto_cashout_value=1.0, auto_cashout_enabled=False):
    user_id = _db.ensure_user(user_id)
    value = max(1.0, float(auto_cashout_value or 1.0))
    enabled = 1 if auto_cashout_enabled else 0
    now = int(time.time())
    with closing(_db.connect()) as conn:
        conn.execute(
            sql_upsert(
                "crash_user_settings",
                ("user_id", "auto_cashout_value", "auto_cashout_enabled", "updated_at"),
                ("user_id",),
                ("auto_cashout_value", "auto_cashout_enabled", "updated_at"),
            ),
            (user_id, value, enabled, now),
        )
        conn.commit()
    return {"auto_cashout_value": value, "auto_cashout_enabled": bool(enabled), "updated_at": now}


def add_crash_round_event(user_id, round_id, currency, bet_stars, bet_ton, payout_stars, payout_ton, crash_point, result):
    user_id = _db.ensure_user(user_id)
    with closing(_db.connect()) as conn:
        conn.execute(
            """
            INSERT INTO crash_round_events(user_id, round_id, currency, bet_stars, bet_ton, payout_stars, payout_ton, crash_point, result, created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                user_id,
                int(round_id),
                str(currency or "stars"),
                int(bet_stars or 0),
                float(bet_ton or 0),
                int(payout_stars or 0),
                float(payout_ton or 0),
                float(crash_point or 1.0),
                str(result or "pending"),
                int(time.time()),
            ),
        )
        conn.commit()


def add_crash_round_summary(round_id, crash_point, created_at=None, has_bets=False, result="empty", total_bet_stars=0, total_bet_ton=0.0, total_payout_stars=0, total_payout_ton=0.0):
    created_at = int(created_at or time.time())
    with closing(_db.connect()) as conn:
        conn.execute(
            sql_upsert(
                "crash_round_history",
                (
                    "round_id",
                    "crash_point",
                    "result",
                    "created_at",
                    "total_bet_stars",
                    "total_bet_ton",
                    "total_payout_stars",
                    "total_payout_ton",
                    "has_bets",
                ),
                ("round_id",),
                (
                    "crash_point",
                    "result",
                    "created_at",
                    "total_bet_stars",
                    "total_bet_ton",
                    "total_payout_stars",
                    "total_payout_ton",
                    "has_bets",
                ),
            ),
            (
                int(round_id),
                float(crash_point or 1.0),
                str(result or "empty"),
                created_at,
                int(total_bet_stars or 0),
                float(total_bet_ton or 0.0),
                int(total_payout_stars or 0),
                float(total_payout_ton or 0.0),
                1 if has_bets else 0,
            ),
        )
        conn.commit()


def list_recent_crash_rounds(limit=20, offset=0):
    limit = max(1, int(limit or 20))
    offset = max(0, int(offset or 0))
    with closing(_db.connect()) as conn:
        rows = conn.execute(
            """
            SELECT round_id, crash_point, result, created_at, total_bet_stars, total_bet_ton, total_payout_stars, total_payout_ton, has_bets
            FROM crash_round_history
            ORDER BY round_id DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
        return [dict(row) for row in rows]


def get_crash_bankroll(base_stars=0, base_ton=0.0, grow_with_round_results=True):
    bankroll_stars = max(0, int(base_stars or 0))
    bankroll_ton = max(0.0, _db._round_ton(base_ton or 0.0))
    if not grow_with_round_results:
        return {
            "stars": bankroll_stars,
            "ton": bankroll_ton,
        }

    with closing(_db.connect()) as conn:
        row = conn.execute(
            """
            SELECT
                COALESCE(SUM(total_bet_stars - total_payout_stars), 0) AS net_stars,
                COALESCE(SUM(total_bet_ton - total_payout_ton), 0) AS net_ton
            FROM crash_round_history
            WHERE has_bets=1
            """
        ).fetchone()
        net_stars = int((row["net_stars"] if row else 0) or 0)
        net_ton = _db._round_ton((row["net_ton"] if row else 0.0) or 0.0)
        return {
            "stars": max(0, bankroll_stars + net_stars),
            "ton": max(0.0, _db._round_ton(bankroll_ton + net_ton)),
        }


def list_recent_crash_events(user_id=None, limit=20, offset=0):
    limit = max(1, int(limit or 20))
    offset = max(0, int(offset or 0))
    with closing(_db.connect()) as conn:
        if user_id is None:
            rows = conn.execute(
                """
                SELECT user_id, round_id, currency, bet_stars, bet_ton, payout_stars, payout_ton, crash_point, result, created_at
                FROM crash_round_events
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
        else:
            user_id = _db.ensure_user(user_id)
            rows = conn.execute(
                """
                SELECT user_id, round_id, currency, bet_stars, bet_ton, payout_stars, payout_ton, crash_point, result, created_at
                FROM crash_round_events
                WHERE user_id=?
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                (user_id, limit, offset),
            ).fetchall()
        return [dict(row) for row in rows]


def list_crash_events_for_round_ids(round_ids):
    ids = [int(round_id) for round_id in (round_ids or []) if int(round_id or 0) > 0]
    if not ids:
        return []
    with closing(_db.connect()) as conn:
        rows = conn.execute(
            f"""
            SELECT user_id, round_id, currency, bet_stars, bet_ton, payout_stars, payout_ton, crash_point, result, created_at
            FROM crash_round_events
            WHERE {sql_in_list('round_id', len(ids))}
            ORDER BY id DESC
            """,
            tuple(ids),
        ).fetchall()
        return [dict(row) for row in rows]


__all__ = [
    "get_crash_user_settings",
    "set_crash_user_settings",
    "add_crash_round_event",
    "add_crash_round_summary",
    "list_recent_crash_rounds",
    "get_crash_bankroll",
    "list_recent_crash_events",
    "list_crash_events_for_round_ids",
]
