import os

from waitress import serve

from bot import app, ensure_crash_engine_started, ensure_ton_invoice_reconciler_started


def main():
    ensure_crash_engine_started()
    ensure_ton_invoice_reconciler_started()
    host = str(os.getenv("WAITRESS_HOST", "127.0.0.1") or "127.0.0.1").strip()
    port = int(os.getenv("PORT", os.getenv("WAITRESS_PORT", "5000")) or 5000)
    threads = max(2, int(os.getenv("WAITRESS_THREADS", "8") or 8))
    connection_limit = max(32, int(os.getenv("WAITRESS_CONNECTION_LIMIT", "256") or 256))

    print(f"Starting Waitress on http://{host}:{port} threads={threads} connection_limit={connection_limit}")
    serve(
        app,
        host=host,
        port=port,
        threads=threads,
        connection_limit=connection_limit,
        cleanup_interval=30,
        channel_timeout=60,
        ident="yakludka-waitress",
    )


if __name__ == "__main__":
    main()
