"""`python -m dawn_core` / `dawn-core` entry point."""

from __future__ import annotations

import argparse
import os
import sys

import uvicorn

from .config import ConfigManager, config_path
from .logging_setup import setup_logging


def serve_options(host: str, port: int) -> dict[str, object]:
    """How uvicorn serves dawn-core. What one request may make it hold (security review, round W: a header of 64 MiB was
    read whole, with a PIN set or not, and a WebSocket message of 16 MiB parsed, each some hundreds of MiB): h11 takes
    a request's head up to 16 KiB; a WebSocket message (the face's are a few hundred bytes) up to 64 KiB, and not
    compressed (a message inflated to that from a few bytes); and some tens of connections at once, which a clock's
    pages and the face never come near (more are answered 503). A body is held to its length by api/limits.py."""
    return {"host": host, "port": port, "log_level": "warning", "ws_ping_interval": 20, "ws_ping_timeout": 20,
            "http": "h11", "ws_max_size": 64 * 1024, "ws_per_message_deflate": False, "limit_concurrency": 32}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dawn-core", description="Dawn core service")
    ap.add_argument("--config", help="config.yaml path (default: $DAWN_CONFIG or /etc/dawn/config.yaml)")
    ap.add_argument("--host")
    ap.add_argument("--port", type=int)
    ap.add_argument("--sim", action="store_true", help="run with simulated hardware (same as DAWN_SIM=1)")
    ap.add_argument("--check", action="store_true", help="validate the config and exit")
    args = ap.parse_args(argv)
    if args.config:
        os.environ["DAWN_CONFIG"] = args.config
    if args.sim:
        os.environ["DAWN_SIM"] = "1"
    mgr = ConfigManager(config_path())
    setup_logging(mgr.config.general.log_level)
    if args.check:
        if mgr.last_error:
            print(f"INVALID: {mgr.path}: {mgr.last_error}")
            return 1
        print(f"OK: {mgr.path}")
        return 0
    from .app import create_app

    app = create_app(mgr)
    uvicorn.run(app, **serve_options(args.host or mgr.config.web.host, args.port or mgr.config.web.port))
    return 0


if __name__ == "__main__":
    sys.exit(main())
