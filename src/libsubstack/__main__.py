# SPDX-License-Identifier: GPL-3.0-or-later
"""Command line entry point: ``libsubstack --config config.toml``."""

from __future__ import annotations

import argparse
import logging
import os

import uvicorn

from . import __version__
from .config import load_config


def main() -> None:
    ap = argparse.ArgumentParser(prog="libsubstack", description="Private, JavaScript-free Substack front end.")
    ap.add_argument("-c", "--config", help="path to config.toml (default: $LIBSUBSTACK_CONFIG or ./config.toml)")
    ap.add_argument("--host", help="override server.host")
    ap.add_argument("--port", type=int, help="override server.port")
    ap.add_argument("--version", action="version", version=f"libsubstack {__version__}")
    args = ap.parse_args()

    if args.config:
        os.environ["LIBSUBSTACK_CONFIG"] = os.path.abspath(args.config)
    if args.host:
        os.environ["LIBSUBSTACK_SERVER_HOST"] = args.host
    if args.port:
        os.environ["LIBSUBSTACK_SERVER_PORT"] = str(args.port)

    cfg = load_config(args.config)
    logging.basicConfig(level=cfg.server.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs every URL at INFO, which would leak readers' searches into logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    if cfg.server.workers > 1 and cfg.cache.backend == "memory":
        logging.getLogger("libsubstack").warning("workers > 1 with the memory cache: each worker keeps its own cache; consider redis")
    # The app factory reloads the config in each worker; pin the media key so all
    # workers sign media URLs identically (matters when it was auto-generated).
    os.environ["LIBSUBSTACK_MEDIA_SECRET_KEY"] = cfg.media.secret_key

    uvicorn.run(
        "libsubstack.app:create_app",
        factory=True,
        host=cfg.server.host,
        port=cfg.server.port,
        workers=cfg.server.workers,
        proxy_headers=True,
        forwarded_allow_ips=cfg.server.forwarded_allow_ips,
        log_level=cfg.server.log_level,
        server_header=False,
        access_log=cfg.server.log_level == "debug",
    )


if __name__ == "__main__":
    main()
