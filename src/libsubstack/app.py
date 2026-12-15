# SPDX-License-Identifier: GPL-3.0-or-later
"""Starlette application: routes, templates and middleware."""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import BaseRoute, Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__
from .cache import make_cache
from .client import NotFound, SubstackClient, UpstreamError
from .config import Config, load_config
from .feeds import absolutize, build_rss
from .media import MediaProxy, MediaSigner
from .render import Renderer, search_target
from .views import comment_tree, count_comments, feed_item, note_view, post_card, user_view

log = logging.getLogger("libsubstack")
HERE = Path(__file__).parent
THEMES = ("auto", "light", "dark", "sepia", "black")
FONTS = ("sans", "serif")

CSP = (
    "default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'self'; "
    "font-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)
SECURITY_HEADERS = [
    (b"content-security-policy", CSP.encode()),
    (b"referrer-policy", b"no-referrer"),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"permissions-policy", b"interest-cohort=(), browsing-topics=(), camera=(), microphone=(), geolocation=()"),
    (b"cross-origin-opener-policy", b"same-origin"),
]


class SecurityHeaders:
    """Pure ASGI middleware (keeps streaming responses streaming)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                existing = {k.lower() for k, _ in message.get("headers", [])}
                message["headers"] = list(message.get("headers", [])) + [h for h in SECURITY_HEADERS if h[0] not in existing]
            await send(message)

        await self.app(scope, receive, send_wrapper)


class SelectiveGZip:
    """gzip HTML/XML/CSS but never proxied media (already compressed, may use Range)."""

    def __init__(self, app: ASGIApp, media_prefix: str) -> None:
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=800)
        self.media_prefix = media_prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith(self.media_prefix):
            return await self.app(scope, receive, send)
        return await self.gzip(scope, receive, send)


def fmt_date(iso: str | None, with_time: bool = False) -> str:
    if not iso:
        return ""
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return ""
    s = d.strftime("%b %-d, %Y")
    return s + d.strftime(" %H:%M UTC") if with_time else s


def rel_date(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return ""
    secs = (datetime.now(UTC) - d).total_seconds()
    if secs < 3600:
        return f"{max(1, int(secs // 60))}m"
    if secs < 86400:
        return f"{int(secs // 3600)}h"
    if secs < 7 * 86400:
        return f"{int(secs // 86400)}d"
    return d.strftime("%b %-d" if d.year == datetime.now(UTC).year else "%b %-d, %Y")


def compact(n: int | None) -> str:
    n = n or 0
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    if n >= 1000:
        return f"{n / 1000:.1f}K".replace(".0K", "K")
    return str(n)


def safe_return(path: str | None, base: str) -> str:
    if path and path.startswith("/") and not path.startswith("//") and "\\" not in path:
        return path
    return base + "/"


def create_app(config: Config | None = None) -> Starlette:
    cfg = config or load_config()
    bp = cfg.server.base_path
    cache = make_cache(cfg.cache.backend, redis_url=cfg.cache.redis_url, max_entries=cfg.cache.max_entries)
    client = SubstackClient(cfg, cache)
    signer = MediaSigner(cfg)
    media = MediaProxy(cfg, signer)
    renderer = Renderer(cfg, signer, client.domain_map)
    static_version = str(int((HERE / "static" / "style.css").stat().st_mtime))

    env = Environment(
        loader=FileSystemLoader(HERE / "templates"),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.globals.update(u=renderer.u, cfg=cfg, version=__version__, static_version=static_version, compact=compact)
    env.filters.update(date=fmt_date, reldate=rel_date)

    # ------------------------------------------------------------------ helpers

    def prefs(request: Request) -> dict[str, Any]:
        theme = request.cookies.get("theme", cfg.ui.default_theme)
        font = request.cookies.get("font", "serif")
        return {
            "theme": theme if theme in THEMES else "auto",
            "font": font if font in FONTS else "sans",
            "images": request.cookies.get("images", "1") != "0",
        }

    def render(request: Request, template: str, status: int = 200, cache_secs: int = 60, **ctx: Any) -> HTMLResponse:
        ctx.setdefault("q", "")
        body = env.get_template(template).render(request=request, prefs=prefs(request), path=request.url.path, **ctx)
        headers = {"Cache-Control": f"private, max-age={cache_secs}" if status == 200 else "no-store", "Vary": "Cookie"}
        return HTMLResponse(body, status_code=status, headers=headers)

    def origin(request: Request) -> str:
        if cfg.server.public_url:
            return cfg.server.public_url.removesuffix(bp)
        return f"{request.url.scheme}://{request.url.netloc}"

    def qs(request: Request, **changes: Any) -> str:
        params = dict(request.query_params)
        params.update({k: v for k, v in changes.items() if v is not None})
        params = {k: v for k, v in params.items() if v not in ("", None)}
        return "?" + urlencode(params) if params else ""

    env.globals["qs"] = qs

    # ------------------------------------------------------------------ pages

    async def home(request: Request) -> Response:
        return render(request, "home.html", cache_secs=3600)

    async def search(request: Request) -> Response:
        q = request.query_params.get("q", "").strip()[:200]
        kind = request.query_params.get("type", "all")
        if kind not in ("all", "pubs", "people"):
            kind = "all"
        if not q:
            return RedirectResponse(renderer.u("/"), status_code=302)
        if target := search_target(renderer, q):
            return RedirectResponse(target, status_code=302)
        p = prefs(request)
        cursor = request.query_params.get("cursor", "")[:2000]
        try:
            page = max(0, min(int(request.query_params.get("page", "0")), 50))
        except ValueError:
            page = 0
        results: list[dict[str, Any]] = []
        next_link = ""
        if kind == "all":
            data = await client.search_content(q, cursor)
            results = [v for i in data.get("items") or [] if (v := feed_item(renderer, i, images=p["images"]))]
            if data.get("nextCursor") and results:
                next_link = qs(request, cursor=data["nextCursor"])
        elif kind == "pubs":
            data = await client.search_publications(q, page)
            for pub in data.get("results") or []:
                if not pub.get("subdomain"):
                    continue
                results.append(
                    {
                        "kind": "pub",
                        "name": pub.get("name"),
                        "url": renderer.u(f"/pub/{pub['subdomain']}"),
                        "logo": renderer.media(pub.get("logo_url"), 96) if p["images"] else "",
                        "about": pub.get("hero_text") or "",
                        "author": pub.get("author_name") or "",
                        "sub": pub["subdomain"],
                    }
                )
            if data.get("more"):
                next_link = qs(request, page=page + 1)
        else:
            data = await client.search_people(q, page)
            for person in data.get("results") or []:
                v = user_view(renderer, person, images=p["images"])
                if v["handle"]:
                    v["kind"] = "person"
                    results.append(v)
            if data.get("more"):
                next_link = qs(request, page=page + 1)
        return render(request, "search.html", q=q, kind=kind, results=results, next_link=next_link, cache_secs=300)

    async def publication(request: Request) -> Response:
        sub = request.path_params["sub"].lower()
        sort = request.query_params.get("sort", "new")
        cursor = request.query_params.get("cursor", "")[:2000]
        search_q = request.query_params.get("q", "").strip()[:200]
        p = prefs(request)
        pub = await client.publication(sub)
        data = await client.archive(sub, sort=sort, cursor=cursor, search=search_q)
        posts = [post_card(renderer, post, sub, pub, images=p["images"]) for post in data.get("posts") or []]
        next_link = qs(request, cursor=data["nextCursor"]) if data.get("nextCursor") and posts else ""
        return render(
            request,
            "publication.html",
            pub=pub,
            sub=sub,
            logo=renderer.media(pub.get("logo_url"), 120) if p["images"] else "",
            posts=posts,
            sort=sort,
            pub_q=search_q,
            first_page=not cursor,
            next_link=next_link,
            feed_url=renderer.u(f"/pub/{sub}/feed"),
            original=pub.get("base_url") or f"https://{sub}.substack.com",
        )

    async def post_page(request: Request) -> Response:
        sub = request.path_params["sub"].lower()
        slug = request.path_params["slug"]
        p = prefs(request)
        post = await client.post(sub, slug)
        try:
            pub = await client.publication(sub)
        except UpstreamError:
            pub = {"name": sub, "subdomain": sub}
        podcast = post.get("podcast_url")
        authors = [user_view(renderer, b, images=p["images"]) for b in post.get("publishedBylines") or []]
        return render(
            request,
            "post.html",
            pub=pub,
            sub=sub,
            post=post,
            card=post_card(renderer, post, sub, pub, images=p["images"]),
            authors=authors,
            body=renderer.clean_html(post.get("body_html"), images=p["images"]),
            cover=renderer.media(post.get("cover_image"), 1200) if (p["images"] and post.get("cover_image")) else "",
            podcast=renderer.media(podcast) if podcast else "",
            truncated=post.get("audience") == "only_paid" or bool(post.get("truncated_body_text") and not post.get("body_html")),
            prev_url=renderer.u(f"/pub/{sub}/p/{post['previous_post_slug']}") if post.get("previous_post_slug") else "",
            next_url=renderer.u(f"/pub/{sub}/p/{post['next_post_slug']}") if post.get("next_post_slug") else "",
            original=post.get("canonical_url") or f"https://{sub}.substack.com/p/{slug}",
            feed_url=renderer.u(f"/pub/{sub}/feed"),
            cache_secs=600,
        )

    async def post_comments(request: Request) -> Response:
        sub = request.path_params["sub"].lower()
        slug = request.path_params["slug"]
        sort = request.query_params.get("sort", "best_first")
        post = await client.post(sub, slug)
        data = await client.comments(sub, post["id"], sort)
        tree = comment_tree(renderer, data.get("comments") or [])
        return render(
            request,
            "comments.html",
            sub=sub,
            post=post,
            post_url=renderer.u(f"/pub/{sub}/p/{slug}"),
            comments=tree,
            total=count_comments(tree),
            sort=sort,
            cache_secs=300,
        )

    async def profile(request: Request) -> Response:
        handle = request.path_params["handle"]
        cursor = request.query_params.get("cursor", "")[:2000]
        only = request.query_params.get("show", "all")
        p = prefs(request)
        prof = await client.profile(handle)
        feed = await client.profile_feed(prof["id"], cursor)
        items = [v for i in feed.get("items") or [] if (v := feed_item(renderer, i, images=p["images"], owner_id=prof["id"]))]
        if only == "notes":
            items = [i for i in items if i["kind"] == "note"]
        elif only == "posts":
            items = [i for i in items if i["kind"] == "post"]
        pubs = []
        for pu in prof.get("publicationUsers") or []:
            pub = pu.get("publication") or {}
            if pub.get("subdomain") and pu.get("public", True):
                pubs.append(
                    {
                        "name": pub.get("name"),
                        "url": renderer.u(f"/pub/{pub['subdomain']}"),
                        "role": pu.get("role"),
                        "logo": renderer.media(pub.get("logo_url"), 64) if p["images"] else "",
                    }
                )
        return render(
            request,
            "profile.html",
            prof=prof,
            user=user_view(renderer, prof, images=p["images"]),
            bio=renderer.text_to_html(prof.get("bio")),
            pubs=pubs,
            items=items,
            show=only,
            first_page=not cursor,
            next_link=qs(request, cursor=feed["nextCursor"]) if feed.get("nextCursor") and feed.get("items") else "",
            feed_url=renderer.u(f"/@{prof['handle']}/feed"),
            original=f"https://substack.com/@{prof['handle']}",
        )

    async def note_page(request: Request) -> Response:
        note_id = request.path_params["note_id"]
        cursor = request.query_params.get("cursor", "")[:2000]
        p = prefs(request)
        item = await client.note(note_id)
        if not item:
            raise NotFound()
        view = feed_item(renderer, item, images=p["images"]) or note_view(renderer, item, images=p["images"])
        replies = await client.note_replies(note_id, cursor)
        branches = []
        for br in replies.get("commentBranches") or []:
            top = note_view(renderer, br.get("comment") or {}, images=p["images"])
            top["children"] = [note_view(renderer, d, images=p["images"]) for d in br.get("descendantComments") or []]
            branches.append(top)
        handle = view.get("author", {}).get("handle") or ""
        return render(
            request,
            "note.html",
            note=view,
            branches=branches,
            next_link=qs(request, cursor=replies["nextCursor"]) if replies.get("nextCursor") else "",
            original=f"https://substack.com/@{handle}/note/c-{note_id}",
            cache_secs=300,
        )

    # ------------------------------------------------------------------ feeds

    async def pub_feed(request: Request) -> Response:
        sub = request.path_params["sub"].lower()
        pub = await client.publication(sub)
        data = await client.archive(sub, sort="new", limit=20)
        org = origin(request)
        items = []
        for post in data.get("posts") or []:
            link = org + renderer.u(f"/pub/{sub}/p/{post['slug']}")
            content = absolutize(str(renderer.clean_html(post.get("body_html"))), org)
            if post.get("audience") == "only_paid":
                content += "<p><em>This post is for paid subscribers.</em></p>"
            items.append(
                {
                    "title": post.get("title"),
                    "link": link,
                    "guid": f"substack-post-{post.get('id')}",
                    "date": post.get("post_date"),
                    "author": ", ".join(b.get("name", "") for b in post.get("publishedBylines") or []),
                    "summary": post.get("subtitle") or post.get("description") or "",
                    "content": content,
                    "enclosure": org + renderer.media(post["podcast_url"]) if post.get("podcast_url") else "",
                }
            )
        xml = build_rss(
            title=pub.get("name") or sub,
            link=org + renderer.u(f"/pub/{sub}"),
            self_url=org + renderer.u(f"/pub/{sub}/feed"),
            description=pub.get("hero_text") or "",
            image=org + renderer.media(pub.get("logo_url"), 256) if pub.get("logo_url") else "",
            items=items,
        )
        return Response(xml, media_type="application/rss+xml; charset=utf-8", headers={"Cache-Control": "public, max-age=600"})

    async def profile_feed(request: Request) -> Response:
        handle = request.path_params["handle"]
        prof = await client.profile(handle)
        feed = await client.profile_feed(prof["id"])
        org = origin(request)
        items = []
        for raw in feed.get("items") or []:
            v = feed_item(renderer, raw)
            if not v:
                continue
            if v["kind"] == "note":
                body = str(v["body"])
                for att in v["attachments"]:
                    if att["kind"] == "image" and att["src"]:
                        body += f'<p><img src="{att["src"]}" alt=""></p>'
                    elif att["kind"] == "post":
                        body += f'<p>↳ <a href="{att["url"]}">{att["title"]}</a></p>'
                text = re.sub(r"<[^>]+>", " ", str(v["body"])).strip()
                title = (text[:80] + "…") if len(text) > 80 else (text or "Note")
                items.append({"title": title, "link": org + v["url"], "guid": f"substack-note-{v['id']}", "date": v["date"], "author": v["author"]["name"], "content": absolutize(body, org)})
            else:
                restack = " (restack)" if v.get("restacked_by") else ""
                items.append({"title": v["title"] + restack, "link": org + v["url"], "guid": f"substack-post-{v['id']}{restack}", "date": v["date"], "author": v["author"], "summary": v["subtitle"]})
        xml = build_rss(
            title=f"{prof.get('name')} (@{prof.get('handle')})",
            link=org + renderer.u(f"/@{prof['handle']}"),
            self_url=org + renderer.u(f"/@{prof['handle']}/feed"),
            description=prof.get("bio") or "",
            items=items,
        )
        return Response(xml, media_type="application/rss+xml; charset=utf-8", headers={"Cache-Control": "public, max-age=600"})

    # ------------------------------------------------------------------ misc

    async def settings(request: Request) -> Response:
        return render(request, "settings.html", themes=THEMES, fonts=FONTS, back=safe_return(request.query_params.get("return"), bp), cache_secs=0)

    async def settings_set(request: Request) -> Response:
        resp = RedirectResponse(safe_return(request.query_params.get("return"), bp), status_code=303)
        year = 365 * 24 * 3600
        secure = request.url.scheme == "https"
        theme = request.query_params.get("theme")
        if theme in THEMES:
            resp.set_cookie("theme", theme, max_age=year, httponly=True, samesite="lax", secure=secure, path=bp or "/")
        font = request.query_params.get("font")
        if font in FONTS:
            resp.set_cookie("font", font, max_age=year, httponly=True, samesite="lax", secure=secure, path=bp or "/")
        images = request.query_params.get("images")
        if images in ("0", "1"):
            resp.set_cookie("images", images, max_age=year, httponly=True, samesite="lax", secure=secure, path=bp or "/")
        return resp

    async def redirect_url(request: Request) -> Response:
        url = request.query_params.get("url", "")
        target = search_target(renderer, url) if url else None
        if not target:
            raise HTTPException(404, "That URL is not a Substack page this instance understands.")
        return RedirectResponse(target, status_code=302)

    async def healthz(request: Request) -> Response:
        return JSONResponse({"ok": True, "version": __version__, "cache": cache.stats()})

    async def robots(request: Request) -> Response:
        return PlainTextResponse("User-agent: *\nDisallow: /\n", headers={"Cache-Control": "public, max-age=86400"})

    async def media_route(request: Request) -> Response:
        return await media.handle(request)

    # ------------------------------------------------------------------ errors

    async def upstream_error(request: Request, exc: Exception) -> Response:
        status = getattr(exc, "status", 502)
        if status not in (400, 403, 404, 410, 429, 502, 503, 504):
            status = 502
        title = {404: "Not found", 429: "Slow down", 504: "Timed out"}.get(status, "Upstream error")
        return render(request, "error.html", status=status, title=title, message=str(exc))

    async def http_error(request: Request, exc: HTTPException) -> Response:
        return render(request, "error.html", status=exc.status_code, title="Not found" if exc.status_code == 404 else "Error", message=exc.detail)

    async def server_error(request: Request, exc: Exception) -> Response:
        log.exception("unhandled error on %s", request.url.path)
        return render(request, "error.html", status=500, title="Something broke", message="An unexpected error occurred.")

    routes: list[BaseRoute] = [
        Route("/", home),
        Route("/search", search),
        Route("/settings", settings),
        Route("/settings/set", settings_set),
        Route("/r", redirect_url),
        Route("/healthz", healthz),
        Route("/robots.txt", robots),
        Route("/pub/{sub}", publication),
        Route("/pub/{sub}/feed", pub_feed),
        Route("/pub/{sub}/rss", pub_feed),
        Route("/pub/{sub}/p/{slug}", post_page),
        Route("/pub/{sub}/p/{slug}/comments", post_comments),
        Route("/@{handle}", profile),
        Route("/@{handle}/feed", profile_feed),
        Route("/note/{note_id:int}", note_page),
        Route("/m/{sig}/{payload}", media_route),
        Mount("/static", StaticFiles(directory=HERE / "static"), name="static"),
    ]
    if bp:
        routes = [Mount(bp, routes=routes), Route("/", lambda r: RedirectResponse(bp + "/"))]

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        log.info("libsubstack %s ready (cache=%s, base_path=%r)", __version__, cfg.cache.backend, bp or "/")
        yield
        await client.close()
        await media.close()
        await cache.close()

    app = Starlette(
        routes=routes,
        lifespan=lifespan,
        exception_handlers={UpstreamError: upstream_error, HTTPException: http_error, Exception: server_error},
    )
    app.state.config = cfg
    app.state.client = client
    app.add_middleware(SelectiveGZip, media_prefix=bp + "/m/")
    app.add_middleware(SecurityHeaders)
    return app
