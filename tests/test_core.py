# SPDX-License-Identifier: GPL-3.0-or-later
import asyncio
import os

import pytest
import respx
from starlette.testclient import TestClient

os.environ.setdefault("LIBSUBSTACK_MEDIA_SECRET_KEY", "test-secret")

from libsubstack.app import create_app
from libsubstack.cache import Cache, MemoryBackend
from libsubstack.config import load_config
from libsubstack.feeds import absolutize, build_rss
from libsubstack.media import MediaSigner, cdn_resize
from libsubstack.render import Renderer, search_target


@pytest.fixture
def cfg():
    return load_config()


@pytest.fixture
def renderer(cfg):
    return Renderer(cfg, MediaSigner(cfg), {"www.example.blog": "example"})


# ---------------------------------------------------------------- rendering


def test_sanitizer_strips_active_content(renderer):
    raw = (
        '<p onclick="x()">Hi<script>alert(1)</script></p>'
        '<iframe src="https://evil.example/frame"></iframe>'
        '<form action="https://x"><input name=a></form>'
        '<img src="https://substackcdn.com/image/fetch/w_1456/https%3A%2F%2Fa.png" srcset="https://substackcdn.com/x 2x" style="width:9px">'
    )
    out = str(renderer.clean_html(raw))
    assert "script" not in out and "onclick" not in out and "<form" not in out and "<iframe" not in out
    assert "style=" not in out and "srcset" not in out
    assert 'src="/m/' in out
    assert "https://substackcdn.com" not in out.split('href="')[0]  # no direct image loads
    assert "evil.example/frame" in out  # iframe became a plain link card


def test_link_rewriting(renderer):
    r = renderer
    assert r.rewrite_href("https://foo.substack.com/p/hello") == "/pub/foo/p/hello"
    assert r.rewrite_href("https://www.example.blog/p/post-1") == "/pub/example/p/post-1"
    assert r.rewrite_href("https://substack.com/@someone") == "/@someone"
    assert r.rewrite_href("https://substack.com/@someone/note/c-123") == "/note/123"
    assert r.rewrite_href("https://open.substack.com/pub/foo/p/bar?utm_source=x") == "/pub/foo/p/bar"
    assert r.rewrite_href("https://substack.com/profile/123-jane") == "/@jane"
    assert r.rewrite_href("https://news.example/a?utm_source=sub&id=4") == "https://news.example/a?id=4"
    assert r.rewrite_href("javascript:alert(1)") == ""


def test_youtube_embed_becomes_link(renderer):
    raw = '<div class="youtube-wrap" data-attrs="{&quot;videoId&quot;:&quot;dQw4w9WgXcQ&quot;}"><iframe src="https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ"></iframe></div>'
    out = str(renderer.clean_html(raw))
    assert "<iframe" not in out and "dQw4w9WgXcQ" in out


def test_text_only_mode(renderer):
    out = str(renderer.clean_html('<p><img src="https://substackcdn.com/a.png" alt="chart"></p>', images=False))
    assert "<img" not in out and "[chart]" in out


def test_prosemirror_and_text(renderer):
    doc = {"type": "doc", "content": [{"type": "paragraph", "content": [
        {"type": "text", "text": "bold", "marks": [{"type": "bold"}]},
        {"type": "text", "text": " link", "marks": [{"type": "link", "attrs": {"href": "https://a.substack.com/p/x"}}]},
        {"type": "text", "text": "<b>"},
    ]}]}  # fmt: skip
    out = str(renderer.prosemirror(doc))
    assert "<strong>bold</strong>" in out and 'href="/pub/a/p/x"' in out and "&lt;b&gt;" in out
    txt = str(renderer.text_to_html("hi <x>\n\nsee https://b.substack.com/p/y."))
    assert "&lt;x&gt;" in txt and 'href="/pub/b/p/y"' in txt


def test_search_target(renderer):
    assert search_target(renderer, "@jane") == "/@jane"
    assert search_target(renderer, "foo.substack.com/p/bar") == "/pub/foo/p/bar"
    assert search_target(renderer, "just words") is None


# ---------------------------------------------------------------- media / feeds / cache


def test_media_signing(cfg):
    s = MediaSigner(cfg)
    url = s.url("https://substackcdn.com/image/fetch/w_100/https%3A%2F%2Fa.png")
    _, _, sig, payload = url.split("/")
    assert s.verify(sig, payload).startswith("https://substackcdn.com/")
    assert s.verify("0" * 20, payload) is None


def test_cdn_resize():
    raw = "https://substack-post-media.s3.amazonaws.com/public/images/a.png"
    assert cdn_resize(raw, 96).startswith("https://substackcdn.com/image/fetch/w_96,")
    fetch = "https://substackcdn.com/image/fetch/$s_!x!,w_1456,c_limit/https%3A%2F%2Fa.png"
    assert cdn_resize(fetch, 300) == "https://substackcdn.com/image/fetch/w_300,c_limit,f_auto,q_auto:good,fl_progressive:steep/https%3A%2F%2Fa.png"


def test_feed_builder():
    xml = build_rss(title="T & co", link="https://h/", self_url="https://h/feed", description="", items=[
        {"title": "<A>", "link": "https://h/p", "date": "2026-01-02T03:04:05Z", "content": absolutize('<img src="/m/a">', "https://h")},
    ])  # fmt: skip
    assert "T &amp; co" in xml and "&lt;A&gt;" in xml and 'src="https://h/m/a"' in xml and "Fri, 02 Jan 2026" in xml


async def test_cache_single_flight():
    cache = Cache(MemoryBackend(10))
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return {"v": 1}

    results = await asyncio.gather(*[cache.get_or_fetch("k", 60, fetch) for _ in range(10)])
    assert calls == 1 and all(r == {"v": 1} for r in results)
    assert await cache.get_or_fetch("k", 60, fetch) == {"v": 1} and calls == 1


# ---------------------------------------------------------------- app (mocked upstream)

PUB_HTML = '<html><script id="preloads-json" type="application/json">{"pub": {"id": 1, "name": "Example Pub", "subdomain": "example", "custom_domain": "www.example.blog", "logo_url": "https://substackcdn.com/logo.png", "hero_text": "Hello"}}</script></html>'
POST = {
    "id": 42, "title": "First Post", "subtitle": "Sub", "slug": "first-post", "post_date": "2026-11-01T10:00:00Z",
    "audience": "everyone", "wordcount": 500, "comment_count": 1, "reaction_count": 3,
    "body_html": '<p>Body <a href="https://www.example.blog/p/other">other</a></p><img src="https://substackcdn.com/image/fetch/w_1/https%3A%2F%2Fa.png">',
    "publishedBylines": [{"name": "Ann", "handle": "ann"}], "canonical_url": "https://www.example.blog/p/first-post",
}  # fmt: skip


@pytest.fixture
def client():
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://example.substack.com/").respond(200, text=PUB_HTML)
        mock.get("https://example.substack.com/api/v1/archive").respond(200, json={"posts": [POST], "nextCursor": "abc"})
        mock.get("https://example.substack.com/api/v1/posts/first-post").respond(200, json=POST)
        mock.get("https://example.substack.com/api/v1/posts/missing").respond(404, json={})
        mock.get("https://example.substack.com/api/v1/post/42/comments").respond(
            200, json={"comments": [{"id": 1, "name": "Bob", "handle": "bob", "body": "Nice", "date": "2026-11-01T11:00:00Z", "children": []}]}
        )
        with TestClient(create_app(load_config())) as tc:
            yield tc


def test_publication_page(client):
    r = client.get("/pub/example")
    assert r.status_code == 200
    assert "Example Pub" in r.text and "/pub/example/p/first-post" in r.text and "cursor=abc" in r.text
    assert "default-src 'none'" in r.headers["content-security-policy"]
    assert r.headers["referrer-policy"] == "no-referrer"
    assert "<script" not in r.text


def test_post_page_has_no_external_resources(client):
    r = client.get("/pub/example/p/first-post")
    assert r.status_code == 200
    assert 'href="/pub/example/p/other"' in r.text
    for attr in ("src=", "srcset=", "<link "):
        for chunk in r.text.split(attr)[1:]:
            assert not chunk.lstrip("\"'").startswith(("http", "//")), chunk[:80]


def test_comments_and_feed(client):
    assert "Nice" in client.get("/pub/example/p/first-post/comments").text
    feed = client.get("/pub/example/feed")
    assert feed.headers["content-type"].startswith("application/rss+xml")
    assert "http://testserver/pub/example/p/first-post" in feed.text


def test_errors_and_settings(client):
    assert client.get("/pub/example/p/missing").status_code == 404
    assert client.get("/pub/Bad_Name!").status_code == 404
    r = client.get("/settings/set?theme=dark&return=//evil.com", follow_redirects=False)
    assert r.headers["location"] == "/" and "theme=dark" in r.headers["set-cookie"]
    client.cookies.set("theme", "dark")
    assert 'data-theme="dark"' in client.get("/").text
