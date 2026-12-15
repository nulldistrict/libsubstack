# SPDX-License-Identifier: GPL-3.0-or-later
"""Configuration loading.

Settings come from (lowest to highest priority):
  1. built-in defaults
  2. a TOML file (``--config``, ``LIBSUBSTACK_CONFIG`` or ``./config.toml``)
  3. environment variables named ``LIBSUBSTACK_<SECTION>_<KEY>``,
     e.g. ``LIBSUBSTACK_SERVER_PORT=9000`` or ``LIBSUBSTACK_CACHE_BACKEND=redis``.
"""

from __future__ import annotations

import logging
import os
import secrets
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

log = logging.getLogger("libsubstack.config")


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8080
    # Path prefix when served under a sub-path behind a reverse proxy, e.g. "/substack".
    base_path: str = ""
    # Absolute public URL of this instance (used in RSS feeds). Empty = derive from request.
    public_url: str = ""
    # Trust X-Forwarded-* headers from these IPs (comma separated, "*" for any).
    forwarded_allow_ips: str = "127.0.0.1"
    workers: int = 1
    log_level: str = "info"


@dataclass
class UpstreamConfig:
    timeout: float = 15.0
    # Max concurrent requests sent to Substack.
    max_concurrency: int = 16
    user_agent: str = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"
    # Optional outbound proxy, e.g. "http://127.0.0.1:8118" or "socks5://127.0.0.1:9050".
    proxy: str = ""


@dataclass
class CacheConfig:
    # "memory" (in-process LRU) or "redis" (Redis / Valkey / KeyDB, shared between workers).
    backend: str = "memory"
    redis_url: str = "redis://localhost:6379/0"
    # Max entries for the memory backend.
    max_entries: int = 2000
    # TTLs in seconds.
    ttl_post: int = 1800
    ttl_list: int = 600
    ttl_profile: int = 1800
    ttl_search: int = 300
    ttl_comments: int = 300
    ttl_publication: int = 3600


@dataclass
class MediaConfig:
    enabled: bool = True
    # Secret used to sign proxied media URLs, so this instance is not an open proxy.
    # Leave empty to generate a random one at start (links then break on restart).
    secret_key: str = ""
    # Hosts media may be fetched from. Suffix match ("substackcdn.com" matches "x.substackcdn.com").
    allowed_hosts: list[str] = field(
        default_factory=lambda: [
            "substackcdn.com",
            "substack-post-media.s3.amazonaws.com",
            "substack.com",
            "s3.amazonaws.com",
            "substack-video.s3.amazonaws.com",
            "gravatar.com",
        ]
    )
    # Allow signed media URLs from any host (e.g. external images embedded in posts).
    allow_any_host: bool = True
    # Max size of a proxied image (audio/video are streamed without a limit).
    max_bytes: int = 25 * 1024 * 1024
    # Cache-Control max-age sent to browsers / reverse proxies for media.
    browser_max_age: int = 7 * 24 * 3600


@dataclass
class UIConfig:
    default_theme: str = "auto"  # auto | light | dark | sepia | black
    page_size: int = 12
    instance_name: str = "libsubstack"
    # Rewrite YouTube embeds to this frontend (e.g. "https://yewtu.be"). Empty = youtube-nocookie link.
    youtube_frontend: str = ""
    show_comments: bool = True


@dataclass
class Config:
    server: ServerConfig = field(default_factory=ServerConfig)
    upstream: UpstreamConfig = field(default_factory=UpstreamConfig)
    cache: CacheConfig = field(default_factory=CacheConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    ui: UIConfig = field(default_factory=UIConfig)

    def __post_init__(self) -> None:
        bp = self.server.base_path.strip()
        if bp in ("", "/"):
            bp = ""
        else:
            bp = "/" + bp.strip("/")
        self.server.base_path = bp
        self.server.public_url = self.server.public_url.rstrip("/")
        if not self.media.secret_key:
            self.media.secret_key = secrets.token_hex(32)
            log.warning("media.secret_key not set; generated a temporary one (media links change on restart)")


def _coerce(value: str, target: Any) -> Any:
    if isinstance(target, bool):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(target, int):
        return int(value)
    if isinstance(target, float):
        return float(value)
    if isinstance(target, list):
        return [v.strip() for v in value.split(",") if v.strip()]
    return value


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    data: dict[str, dict[str, Any]] = {}
    candidates = [path, os.environ.get("LIBSUBSTACK_CONFIG"), "config.toml"]
    for cand in candidates:
        if cand and Path(cand).is_file():
            with open(cand, "rb") as fh:
                data = tomllib.load(fh)
            log.info("loaded config from %s", cand)
            break
        if cand and cand is path:
            raise FileNotFoundError(f"config file not found: {cand}")

    sections: dict[str, Any] = {}
    for f in fields(Config):
        section_cls = f.default_factory().__class__  # type: ignore[misc]
        section = section_cls()
        raw = data.get(f.name, {}) or {}
        for sf in fields(section_cls):
            if sf.name in raw:
                setattr(section, sf.name, raw[sf.name])
            env_key = f"LIBSUBSTACK_{f.name}_{sf.name}".upper()
            if env_key in os.environ:
                setattr(section, sf.name, _coerce(os.environ[env_key], getattr(section, sf.name)))
        unknown = set(raw) - {sf.name for sf in fields(section_cls)}
        if unknown:
            log.warning("unknown keys in [%s]: %s", f.name, ", ".join(sorted(unknown)))
        sections[f.name] = section
    return Config(**sections)
