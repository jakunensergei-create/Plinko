import argparse
import json
import os
import sys
import time
import uuid


def parse_args():
    parser = argparse.ArgumentParser(
        description="Probe PostgreSQL bootstrap readiness without switching the main app runtime."
    )
    parser.add_argument(
        "--database-url",
        "--url",
        dest="database_url",
        default="",
        help="Test PostgreSQL connection URL to probe.",
    )
    parser.add_argument(
        "--engine",
        default="postgresql",
        help="Database engine for the probe. Defaults to postgresql.",
    )
    parser.add_argument(
        "--require-ok",
        action="store_true",
        help="Exit with code 1 if the probe result is not ok.",
    )
    parser.add_argument(
        "--smoke-write",
        action="store_true",
        help="Run a rollbacked PostgreSQL write/read smoke-check against app_meta.",
    )
    return parser.parse_args()


def run_postgresql_smoke_write():
    from db_runtime import connect_postgresql_runtime

    conn = connect_postgresql_runtime()
    previous_autocommit = conn.autocommit
    probe_key = f"probe:{uuid.uuid4().hex}"
    probe_value = f"ok:{int(time.time())}"

    try:
        conn.autocommit = False
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO app_meta(key, value)
            VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value
            """,
            (probe_key, probe_value),
        )
        row = cur.execute(
            "SELECT key, value FROM app_meta WHERE key=?",
            (probe_key,),
        ).fetchone()

        if not row:
            return {
                "ok": False,
                "error": "probe_row_missing_after_insert",
            }

        return {
            "ok": str(row["key"]) == probe_key and str(row["value"]) == probe_value,
            "probe_key": probe_key,
            "read_value": str(row["value"] or ""),
            "rollback_planned": True,
        }
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        try:
            conn.autocommit = previous_autocommit
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass


def main():
    args = parse_args()

    if args.engine:
        os.environ["DATABASE_ENGINE"] = str(args.engine).strip()
    if args.database_url:
        os.environ["DATABASE_URL"] = str(args.database_url).strip()
    effective_database_url = str(os.environ.get("DATABASE_URL") or "").strip()

    from db_runtime import configured_runtime_driver_status
    from database import probe_postgresql_bootstrap

    result = probe_postgresql_bootstrap()
    result["driver_status"] = configured_runtime_driver_status()
    result["database_url_provided"] = bool(effective_database_url)
    if args.smoke_write and bool(result.get("ok")):
        result["smoke_write"] = run_postgresql_smoke_write()
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    if args.require_ok and (
        not bool(result.get("ok"))
        or (args.smoke_write and not bool((result.get("smoke_write") or {}).get("ok")))
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": str(exc),
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
        )
        sys.exit(1)
