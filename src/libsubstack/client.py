# SPDX-License-Identifier: GPL-3.0-or-later
"""Async client for Substack's (unofficial, undocumented) JSON API.

All network traffic to Substack originates here, on the server. Endpoints
were verified against the live site in Nov 2026; Substack can change them
without notice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

import httpx

from .cache import Cache
from .config import Config

log = logging.getLogger("libsubstack.client")

SUBDOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62})$")
HANDLE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
SLUG_RE = re.compile(r"^[A-Za-z0-9_%.-]{1,300}$")
PRELOADS_RE = re.compile(r'<script[^>]*id="preloads-json"[^>]*>(.*?)</script>', re.DOTALL)
PRELOADS_LEGACY_RE = re.compile(r'window\._preloads\s*=\s*JSON\.parse\(("(?:[^"\\]|\\.)*")\)')

# Keys dropped before caching to keep entries small.
_HEAVY_KEYS = {
    "trackingParameters",
    "dismissFeedbackOptions",
    "coverImagePalette",
    "themeVariables",
    "postSelectionTheme",
    "stripe_publishable_key",
    "experimentFeatures",
    "experimentExposures",
}


class UpstreamError(Exception):
    def __init__(self, status: int, message: str = "") -> None:
        super().__init__(message or f"upstream returned {status}")
        self.status = status


class NotFound(UpstreamError):
    def __init__(self, message: str = "not found") -> None:
        super().__init__(404, message)


def _slim(obj: Any, depth: int = 0) -> Any:
    if depth > 12:
        return obj
    if isinstance(obj, dict):
        return {k: _slim(v, depth + 1) for k, v in obj.items() if k not in _HEAVY_KEYS}
    if isinstance(obj, list):
        return [_slim(v, depth + 1) for v in obj]
    return obj


def valid_subdomain(sub: str) -> bool:
    return bool(SUBDOMAIN_RE.match(sub))


class SubstackClient:
    def __init__(self, config: Config, cache: Cache) -> None:
        self.cfg = config
        self.cache = cache
        up = config.upstream
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(up.timeout),
            headers={
                "User-Agent": up.user_agent,
                "Accept": "application/json, text/html;q=0.9, */*;q=0.5",
                "Accept-Language": "en-US,en;q=0.8",
            },
            follow_redirects=True,
            proxy=up.proxy or None,
            limits=httpx.Limits(max_connections=up.max_concurrency * 2, max_keepalive_connections=up.max_concurrency),
            http2=False,
        )
        self._sem = asyncio.Semaphore(up.max_concurrency)
        # custom domain -> subdomain, learned from publication objects we see.
        self.domain_map: dict[str, str] = {}

    async def close(self) -> None:
        await self.http.aclose()

    # ------------------------------------------------------------------ low level

    async def _request(self, url: str, params: dict[str, Any] | None = None, *, as_json: bool = True) -> Any:
        params = {k: v for k, v in (params or {}).items() if v not in (None, "")}
        async with self._sem:
            try:
                resp = await self.http.get(url, params=params)
            except httpx.TimeoutException as exc:
                raise UpstreamError(504, "Substack did not respond in time") from exc
            except httpx.HTTPError as exc:
                raise UpstreamError(502, f"could not reach Substack: {exc.__class__.__name__}") from exc
        if resp.status_code == 404:
            raise NotFound()
        if resp.status_code == 429:
            raise UpstreamError(429, "Substack is rate limiting this instance, try again shortly")
        if resp.status_code >= 400:
            log.info("upstream %s -> %s", resp.request.url, resp.status_code)
            raise UpstreamError(502 if resp.status_code >= 500 else resp.status_code)
        if not as_json:
            return resp.text
        try:
            return resp.json()
        except ValueError as exc:
            raise UpstreamError(502, "unexpected response from Substack") from exc

    async def _cached(self, key: str, ttl: int, url: str, params: dict[str, Any] | None = None) -> Any:
        async def fetch() -> Any:
            return _slim(await self._request(url, params))

        return await self.cache.get_or_fetch(key, ttl, fetch)

    @staticmethod
    def _pub_api(sub: str) -> str:
        if not valid_subdomain(sub):
            raise NotFound("invalid publication name")
        return f"https://{sub}.substack.com/api/v1"

    def learn_publication(self, pub: dict[str, Any] | None) -> None:
        if not pub:
            return
        sub, dom = pub.get("subdomain"), pub.get("custom_domain")
        if sub and dom:
            self.domain_map[dom.lower()] = sub
            if dom.lower().startswith("www."):
                self.domain_map[dom.lower()[4:]] = sub

    def learn_from(self, obj: Any, depth: int = 0) -> None:
        """Walk a response and remember every custom domain we see."""
        if depth > 6:
            return
        if isinstance(obj, dict):
            if "subdomain" in obj and "custom_domain" in obj:
                self.learn_publication(obj)
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    self.learn_from(v, depth + 1)
        elif isinstance(obj, list):
            for v in obj:
                self.learn_from(v, depth + 1)

    # ------------------------------------------------------------------ publications

    async def publication(self, sub: str) -> dict[str, Any]:
        """Publication metadata, scraped from the homepage's preloads JSON."""
        base = self._pub_api(sub)

        async def fetch() -> dict[str, Any]:
            html = await self._request(f"https://{sub}.substack.com/", as_json=False)
            pub: dict[str, Any] | None = None
            m = PRELOADS_RE.search(html)
            try:
                if m:
                    data = json.loads(m.group(1))
                    if isinstance(data, str):
                        data = json.loads(data)
                    pub = data.get("pub")
                else:
                    m2 = PRELOADS_LEGACY_RE.search(html)
                    if m2:
                        pub = json.loads(json.loads(m2.group(1))).get("pub")
            except (ValueError, AttributeError):
                pub = None
            if not pub:
                # Fallback: derive from the latest post's byline.
                arch = await self._request(f"{base}/archive", {"sort": "new", "limit": 1})
                for post in arch.get("posts", []):
                    for byline in post.get("publishedBylines", []):
                        for pu in byline.get("publicationUsers", []):
                            if pu.get("publication", {}).get("subdomain") == sub:
                                pub = pu["publication"]
                if not pub:
                    raise NotFound("publication not found")
            keep = (
                "id", "name", "subdomain", "custom_domain", "logo_url", "cover_photo_url", "hero_text",
                "author_id", "author_name", "author_handle", "author_photo_url", "author_bio", "base_url",
                "language", "copyright", "type", "podcast_enabled", "explicit",
            )  # fmt: skip
            return {k: pub.get(k) for k in keep}

        pub = await self.cache.get_or_fetch(f"pub:{sub}", self.cfg.cache.ttl_publication, fetch)
        self.learn_publication(pub)
        return pub

    async def archive(
        self, sub: str, *, sort: str = "new", cursor: str = "", search: str = "", limit: int | None = None
    ) -> dict[str, Any]:
        base = self._pub_api(sub)
        limit = limit or self.cfg.ui.page_size
        sort = sort if sort in ("new", "top") else "new"
        params = {"sort": sort, "limit": limit, "cursor": cursor, "search": search}
        key = f"arch:{sub}:{sort}:{limit}:{search}:{cursor}"
        data = await self._cached(key, self.cfg.cache.ttl_list, f"{base}/archive", params)
        if isinstance(data, list):  # older API shape
            data = {"posts": data, "nextCursor": None}
        return data

    async def post(self, sub: str, slug: str) -> dict[str, Any]:
        if not SLUG_RE.match(slug):
            raise NotFound("invalid post")
        base = self._pub_api(sub)
        data = await self._cached(f"post:{sub}:{slug}", self.cfg.cache.ttl_post, f"{base}/posts/{slug}")
        data.pop("body_json", None)
        return data

    async def comments(self, sub: str, post_id: int, sort: str = "best_first") -> dict[str, Any]:
        base = self._pub_api(sub)
        sort = sort if sort in ("best_first", "newest_first", "oldest_first") else "best_first"
        return await self._cached(
            f"comments:{sub}:{post_id}:{sort}",
            self.cfg.cache.ttl_comments,
            f"{base}/post/{int(post_id)}/comments",
            {"all_comments": "true", "sort": sort},
        )

    # ------------------------------------------------------------------ people & notes

    async def profile(self, handle: str) -> dict[str, Any]:
        if not HANDLE_RE.match(handle):
            raise NotFound("invalid handle")
        data = await self._cached(
            f"profile:{handle.lower()}",
            self.cfg.cache.ttl_profile,
            f"https://substack.com/api/v1/user/{handle}/public_profile",
        )
        self.learn_from(data.get("publicationUsers"))
        return data

    async def profile_feed(self, user_id: int, cursor: str = "") -> dict[str, Any]:
        data = await self._cached(
            f"feed:{int(user_id)}:{cursor}",
            self.cfg.cache.ttl_list,
            f"https://substack.com/api/v1/reader/feed/profile/{int(user_id)}",
            {"cursor": cursor},
        )
        self.learn_from(data.get("items"))
        return data

    async def note(self, note_id: int) -> dict[str, Any]:
        data = await self._cached(
            f"note:{int(note_id)}", self.cfg.cache.ttl_comments, f"https://substack.com/api/v1/reader/comment/{int(note_id)}"
        )
        return data.get("item") or {}

    async def note_replies(self, note_id: int, cursor: str = "") -> dict[str, Any]:
        return await self._cached(
            f"replies:{int(note_id)}:{cursor}",
            self.cfg.cache.ttl_comments,
            f"https://substack.com/api/v1/reader/comment/{int(note_id)}/replies",
            {"cursor": cursor},
        )

    # ------------------------------------------------------------------ search

    async def search_content(self, query: str, cursor: str = "") -> dict[str, Any]:
        """Posts and notes across Substack."""
        data = await self._cached(
            f"s:top:{query.lower()}:{cursor}",
            self.cfg.cache.ttl_search,
            "https://substack.com/api/v1/top/search",
            {"query": query, "cursor": cursor},
        )
        self.learn_from(data.get("items"))
        return data

    async def search_publications(self, query: str, page: int = 0) -> dict[str, Any]:
        data = await self._cached(
            f"s:pub:{query.lower()}:{page}",
            self.cfg.cache.ttl_search,
            "https://substack.com/api/v1/publication/search",
            {"query": query, "page": page, "limit": self.cfg.ui.page_size},
        )
        self.learn_from(data.get("results"))
        return data

    async def search_people(self, query: str, page: int = 0) -> dict[str, Any]:
        return await self._cached(
            f"s:people:{query.lower()}:{page}",
            self.cfg.cache.ttl_search,
            "https://substack.com/api/v1/profile/search",
            {"query": query, "page": page},
        )
