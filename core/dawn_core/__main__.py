"""`python -m dawn_core` / `dawn-core` entry point."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from typing import Any

import uvicorn

from .config import ConfigManager, config_path
from .logging_setup import setup_logging


def serve_options(host: str, port: int) -> dict[str, object]:
    """How uvicorn serves dawn-core. What one request may make it hold (security review, round W: a header of 64 MiB was
    read whole, with a PIN set or not, and a WebSocket message of 16 MiB parsed, each some hundreds of MiB): h11 refuses
    a request's head of some hundreds of KiB (one still incomplete past 16 KiB; the sceptic, round X: one arriving
    whole is read to what one read brings); a WebSocket message (the face's are a few hundred bytes) up to 64 KiB, and
    not compressed (a message inflated to that from a few bytes). No limit on all connections at once: idle ones held
    open by another device shut everyone out with one (the sceptic, round X: 31 of them, and the face's stop button,
    its page, every phone and dawn-update's check had 503); but some at once from each address, and a request in time
    (api/serve.py: h11, with those limits; connections from this machine are never refused). A body is held to its
    length by api/limits.py."""
    from .api.serve import DawnH11Protocol, DawnWebSocketProtocol, quiet_uvicorn, usable

    quiet_uvicorn()  # (its warning for each request it refuses, said once a minute: api/serve.py)
    http: Any = DawnH11Protocol
    ws: Any = DawnWebSocketProtocol
    why = usable()
    if why:  # (served all the same, as uvicorn serves: the limits on connections are what is missing)
        logging.getLogger("dawn.serve").warning("dawn-core is served without its limits on connections, as this uvicorn "
                                                "(%s) is not the one they were made for: %s", uvicorn.__version__, why)
        http, ws = "h11", "auto"
    return {"host": host, "port": port, "log_level": "warning", "ws_ping_interval": 20, "ws_ping_timeout": 20,
            "http": http, "ws": ws, "ws_max_size": 64 * 1024, "ws_per_message_deflate": False,
            # (a stop waits 10 s at most for what is left: systemd's own limit is 45 s, past which it kills dawn-core
            # and its shutdown never runs; security review, round AA)
            "timeout_graceful_shutdown": 10}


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
