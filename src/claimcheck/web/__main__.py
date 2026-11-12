"""`python -m claimcheck.web --port 8794 [--db PATH] [--worker]`."""

from __future__ import annotations

import argparse
import logging
import threading
from pathlib import Path

import uvicorn

from .app import create_app


def main() -> None:
    parser = argparse.ArgumentParser(prog="claimcheck.web")
    parser.add_argument("--port", type=int, default=8794)
    parser.add_argument("--db", type=Path, default=None, help="path to the claimcheck SQLite file")
    parser.add_argument("--worker", action="store_true", help="also run the job worker in a thread")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)

    app = create_app(args.db)
    if args.worker:
        from claimcheck.worker import run_forever  # lazy: the module may not exist yet

        threading.Thread(
            target=run_forever, args=(app.state.sessions,), daemon=True, name="claimcheck-worker"
        ).start()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")


if __name__ == "__main__":
    main()
