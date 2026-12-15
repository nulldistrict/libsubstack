# SPDX-License-Identifier: GPL-3.0-or-later
"""Media proxy: images, audio and video are fetched by the server, never the browser.

URLs are HMAC-signed so the endpoint only serves media this instance itself
linked to; it cannot be abused as an open proxy.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import logging
import socket
from urllib.parse import quote, urljoin, urlsplit

import httpx
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from .config import Config

log = logging.getLogger("libsubstack.media")

ALLOWED_TYPES = ("image/", "audio/", "video/")
PASS_HEADERS = ("content-type", "content-encoding", "content-length", "content-range", "accept-ranges", "last-modified", "etag")
EXT_TYPES = {
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".ogg": "audio/ogg", ".opus": "audio/ogg",
    ".mp4": "video/mp4", ".webm": "video/webm", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".avif": "image/avif",
}  # fmt: skip
RAW_IMAGE_HOSTS = ("substack-post-media.s3.amazonaws.com", "bucketeer-")


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class MediaSigner:
    def __init__(self, config: Config) -> None:
        self.key = config.media.secret_key.encode()
        self.prefix = config.server.base_path + "/m/"
        self.enabled = config.media.enabled

    def _sig(self, payload: str) -> str:
        return hmac.new(self.key, payload.encode(), hashlib.sha256).hexdigest()[:20]

    def url(self, target: str | None, width: int | None = None) -> str:
        """Local URL that proxies ``target``. Optionally resized through Substack's CDN."""
        if not target:
            return ""
        if target.startswith("//"):
            target = "https:" + target
        if not target.startswith(("http://", "https://")):
            return ""
        if width:
            target = cdn_resize(target, width)
        if not self.enabled:
            return ""
        payload = _b64e(target.encode())
        return f"{self.prefix}{self._sig(payload)}/{payload}"

    def verify(self, sig: str, payload: str) -> str | None:
        if not hmac.compare_digest(sig, self._sig(payload)):
            return None
        try:
            return _b64d(payload).decode()
        except (ValueError, UnicodeDecodeError):
            return None


def cdn_resize(url: str, width: int) -> str:
    """Ask Substack's image CDN for a smaller, re-encoded version (much lighter pages)."""
    host = (urlsplit(url).hostname or "").lower()
    opts = f"w_{width},c_limit,f_auto,q_auto:good,fl_progressive:steep"
    if host == "substackcdn.com" and "/image/fetch/" in url:
        head, _, rest = url.partition("/image/fetch/")
        # rest = "<options>/<encoded original>"
        _, slash, original = rest.partition("/https")
        if slash:
            return f"{head}/image/fetch/{opts}/https{original}"
        return url
    if host.startswith(RAW_IMAGE_HOSTS) or host.endswith(".s3.amazonaws.com"):
        return f"https://substackcdn.com/image/fetch/{opts}/{quote(url, safe='')}"
    return url


async def _is_public_host(host: str) -> bool:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if not ip.is_global:
            return False
    return bool(infos)


class MediaProxy:
    def __init__(self, config: Config, signer: MediaSigner) -> None:
        self.cfg = config
        self.signer = signer
        mc = config.media
        self.allowed = [h.lower().lstrip(".") for h in mc.allowed_hosts]
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(config.upstream.timeout, read=60.0),
            headers={"User-Agent": config.upstream.user_agent, "Accept": "image/avif,image/webp,image/*,audio/*,video/*;q=0.8"},
            follow_redirects=False,
            proxy=config.upstream.proxy or None,
        )

    async def close(self) -> None:
        await self.http.aclose()

    def _host_allowed(self, host: str) -> bool:
        return any(host == h or host.endswith("." + h) for h in self.allowed)

    async def _check(self, url: str) -> bool:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme not in ("http", "https") or not host:
            return False
        if parts.port not in (None, 80, 443):
            return False
        if self._host_allowed(host):
            return True
        return self.cfg.media.allow_any_host and await _is_public_host(host)

    async def handle(self, request: Request) -> Response:
        target = self.signer.verify(request.path_params["sig"], request.path_params["payload"])
        if not target:
            return Response("bad signature", status_code=403)

        headers = {}
        if rng := request.headers.get("range"):
            headers["Range"] = rng
        url = target
        for _ in range(6):  # follow redirects manually, re-checking every hop
            if not await self._check(url):
                return Response("host not allowed", status_code=403)
            req = self.http.build_request("GET", url, headers=headers)
            try:
                resp = await self.http.send(req, stream=True)
            except httpx.HTTPError as exc:
                log.info("media fetch failed for %s: %s", urlsplit(url).hostname, exc)
                return Response("upstream error", status_code=502)
            if resp.is_redirect and "location" in resp.headers:
                await resp.aclose()
                url = urljoin(url, resp.headers["location"])
                continue
            break
        else:
            return Response("too many redirects", status_code=502)

        ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype in ("", "binary/octet-stream", "application/octet-stream"):
            path = urlsplit(url).path.lower()
            ctype = next((t for ext, t in EXT_TYPES.items() if path.endswith(ext)), ctype)
        if resp.status_code >= 400 or not ctype.startswith(ALLOWED_TYPES) or ctype == "image/svg+xml":
            status = resp.status_code if resp.status_code >= 400 else 415
            await resp.aclose()
            return Response(status_code=status)
        length = resp.headers.get("content-length")
        if ctype.startswith("image/") and length and length.isdigit() and int(length) > self.cfg.media.max_bytes:
            await resp.aclose()
            return Response("too large", status_code=413)

        out = {k: resp.headers[k] for k in PASS_HEADERS if k in resp.headers}
        out["content-type"] = ctype
        out["Cache-Control"] = f"public, max-age={self.cfg.media.browser_max_age}, immutable"
        out["Content-Security-Policy"] = "default-src 'none'; sandbox"
        out["X-Content-Type-Options"] = "nosniff"
        out["Cross-Origin-Resource-Policy"] = "same-origin"
        return StreamingResponse(
            resp.aiter_raw(),
            status_code=resp.status_code,
            headers=out,
            background=BackgroundTask(resp.aclose),
        )
