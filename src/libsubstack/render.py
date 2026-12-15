# SPDX-License-Identifier: GPL-3.0-or-later
"""Turn Substack content into safe, script-free, privacy-preserving HTML.

* every image/media URL is rewritten to the signed local media proxy
* links to Substack content are rewritten to local routes
* scripts, iframes, forms, trackers and inline styles are removed
"""

from __future__ import annotations

import html
import json
import re
from collections import OrderedDict
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

import nh3
from markupsafe import Markup
from selectolax.lexbor import LexborHTMLParser

from .config import Config
from .media import MediaSigner

TRACKING_PARAMS = re.compile(r"^(utm_|fbclid$|gclid$|mc_|r$|triedRedirect$|publication_id$|post_id$|isFreemail$|token$)")
URL_RE = re.compile(r"(https?://[^\s<>\"']+[^\s<>\"'.,;:!?)\]])")

ALLOWED_TAGS = {
    "a", "abbr", "b", "blockquote", "br", "code", "del", "div", "em", "figcaption", "figure",
    "h1", "h2", "h3", "h4", "h5", "h6", "hr", "i", "img", "li", "mark", "ol", "p", "pre", "s",
    "small", "span", "strong", "sub", "sup", "table", "tbody", "td", "tfoot", "th", "thead", "tr",
    "u", "ul", "details", "summary", "cite", "q", "kbd", "dl", "dt", "dd",
}  # fmt: skip
ALLOWED_ATTRS = {
    "a": {"href", "title", "id"},
    "img": {"src", "alt", "title", "width", "height"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan", "scope"},
    "ol": {"start", "type"},
    "div": {"id"},
    "li": {"id"},
    "p": {"id"},
    "h1": {"id"}, "h2": {"id"}, "h3": {"id"}, "h4": {"id"}, "h5": {"id"}, "h6": {"id"},
}  # fmt: skip
ALLOWED_CLASSES = {
    "div": {"footnote", "footnote-content", "pullquote", "embed-card", "captioned-image-container", "latex"},
    "a": {"footnote-anchor", "footnote-number", "embed-link"},
    "p": {"embed"},
    "span": {"embed-meta"},
}
DROP_SELECTORS = (
    "script", "style", "noscript", "form", "button", "svg", "input", "select", "textarea",
    ".subscription-widget-wrap", ".subscription-widget-wrap-editor", ".subscribe-widget",
    ".share-dialog", ".image-link-expand", ".paywall-jump", ".install-substack-app-embed",
    ".comment-button", ".captioned-button-wrap", ".poll-embed", "source",
)  # fmt: skip


def _data_attrs(node: Any) -> dict[str, Any]:
    raw = node.attributes.get("data-attrs")
    if not raw:
        return {}
    try:
        val = json.loads(raw)
    except ValueError:
        return {}
    return val if isinstance(val, dict) else {}


class Renderer:
    def __init__(self, config: Config, signer: MediaSigner, domain_map: dict[str, str]) -> None:
        self.cfg = config
        self.bp = config.server.base_path
        self.signer = signer
        self.domain_map = domain_map
        self.yt = config.ui.youtube_frontend.rstrip("/")
        self._cache: OrderedDict[tuple[Any, ...], str] = OrderedDict()

    # ------------------------------------------------------------------ URLs

    def u(self, path: str) -> str:
        return self.bp + path

    def media(self, url: str | None, width: int | None = None) -> str:
        return self.signer.url(url, width)

    def sub_for_host(self, host: str) -> str | None:
        host = host.lower()
        if host.endswith(".substack.com"):
            sub = host[: -len(".substack.com")]
            if sub not in ("www", "open", "api", "on", "support", "read") and "." not in sub:
                return sub
            return None
        return self.domain_map.get(host) or self.domain_map.get(host.removeprefix("www."))

    def local_path(self, url: str) -> str | None:
        """Map a Substack URL to a route on this instance, or None."""
        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        host = (parts.hostname or "").lower()
        path = parts.path or "/"
        segs = [s for s in path.split("/") if s]
        if host in ("substack.com", "www.substack.com", "open.substack.com"):
            if len(segs) >= 4 and segs[0] == "pub" and segs[2] == "p":  # open.substack.com/pub/x/p/slug
                return self.u(f"/pub/{segs[1]}/p/{segs[3]}")
            if len(segs) >= 2 and segs[0] == "pub":
                return self.u(f"/pub/{segs[1]}")
            if segs and segs[0].startswith("@"):
                handle = segs[0][1:]
                if len(segs) >= 3 and segs[1] in ("note", "post") and segs[2].startswith("c-"):
                    return self.u(f"/note/{segs[2][2:]}")
                if len(segs) >= 3 and segs[1] == "p":
                    return None
                return self.u(f"/@{handle}")
            if len(segs) >= 2 and segs[0] == "profile":
                m = re.match(r"^\d+-(.+)$", segs[1])
                if m:
                    return self.u(f"/@{m.group(1)}")
            if len(segs) >= 2 and segs[0] == "home" and segs[1] == "post":
                return None
            if not segs:
                return self.u("/")
            return None
        sub = self.sub_for_host(host) if host else None
        if not sub:
            return None
        if len(segs) >= 2 and segs[0] == "p":
            return self.u(f"/pub/{sub}/p/{segs[1]}") + (f"#{parts.fragment}" if parts.fragment else "")
        if not segs or segs[0] in ("archive", "s", "about"):
            return self.u(f"/pub/{sub}")
        return None

    def clean_external(self, url: str) -> str:
        try:
            parts = urlsplit(url)
        except ValueError:
            return url
        if parts.query:
            q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not TRACKING_PARAMS.match(k)]
            parts = parts._replace(query=urlencode(q))
        host = (parts.hostname or "").lower()
        if self.yt and host in ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"):
            return self.yt + urlunsplit(("", "", parts.path, parts.query, parts.fragment))
        return urlunsplit(parts)

    def rewrite_href(self, href: str) -> str:
        href = href.strip()
        if href.startswith("#") or href.startswith("mailto:"):
            return href
        if href.startswith("//"):
            href = "https:" + href
        if not href.startswith(("http://", "https://")):
            return ""
        if local := self.local_path(href):
            return local
        host = (urlsplit(href).hostname or "").lower()
        if host == "substackcdn.com" or host.endswith(".s3.amazonaws.com"):
            return self.media(href, 1920)
        if host == "substack.com" and urlsplit(href).path.startswith("/redirect/"):
            return href  # opaque redirect; leave it, the user will see the target warning
        return self.clean_external(href)

    def _attr_filter(self, images: bool) -> Any:
        def filt(tag: str, attr: str, value: str) -> str | None:
            if attr == "href":
                return self.rewrite_href(value) or None
            if attr == "src" and tag == "img":
                if not images:
                    return None
                return self.media(value, 1200) or None
            if attr in ("width", "height"):
                return value if value.isdigit() else None
            return value

        return filt

    # ------------------------------------------------------------------ HTML

    def _preprocess(self, raw: str, images: bool) -> str:
        tree = LexborHTMLParser(f"<div id='__root'>{raw}</div>")
        for sel in DROP_SELECTORS:
            for node in tree.css(sel):
                node.decompose()

        for node in tree.css("p.button-wrapper"):
            a = node.css_first("a")
            href = a.attributes.get("href", "") if a else ""
            text = a.text(strip=True) if a else ""
            if not href or re.search(r"subscribe|/app|share|account|comments", href) or text.lower() in ("subscribe", "share"):
                node.decompose()
            else:
                node.replace_with(LexborHTMLParser(f'<p><a href="{html.escape(href)}">{html.escape(text)}</a></p>').body.child)

        for node in tree.css("div.youtube-wrap"):
            vid = _data_attrs(node).get("videoId")
            if vid and re.match(r"^[\w-]{6,20}$", vid):
                base = self.yt or "https://www.youtube-nocookie.com"
                path = f"/watch?v={vid}" if self.yt else f"/embed/{vid}"
                self._replace_link(node, base + path, "YouTube video", "youtube.com")
            else:
                node.decompose()

        for node in tree.css("iframe, embed, object"):
            src = node.attributes.get("src") or node.attributes.get("data") or ""
            if src.startswith("http"):
                self._replace_link(node, src, "Embedded content", urlsplit(src).hostname or "")
            else:
                node.decompose()

        for node in tree.css("div.native-video-embed, div.native-audio-embed"):
            self._replace_text(node, "[Video/audio is available on the original post]")

        # Embedded posts / links / tweets with structured data → simple card.
        for node in tree.css("[data-attrs]"):
            if node.tag in ("img", "a", "picture"):
                continue
            attrs = _data_attrs(node)
            url = attrs.get("url") or attrs.get("canonical_url") or attrs.get("expanded_url")
            title = attrs.get("title") or attrs.get("full_text") or attrs.get("text")
            if url and title and isinstance(url, str) and isinstance(title, str):
                meta = attrs.get("publication_name") or attrs.get("username") or attrs.get("name") or urlsplit(url).hostname
                title = html.unescape(re.sub(r"<[^>]+>", "", title)).strip()
                self._replace_link(node, url, title[:400], meta if isinstance(meta, str) else "")

        for node in tree.css("div.latex-rendered"):
            expr = _data_attrs(node).get("persistentExpression")
            if expr:
                node.replace_with(LexborHTMLParser(f"<pre><code>{html.escape(expr)}</code></pre>").body.child)

        if not images:
            for node in tree.css("img"):
                src = node.attributes.get("src")
                alt = node.attributes.get("alt") or "image"
                if src:
                    self._replace_link(node, src, f"[{alt[:80]}]", "", inline=True)
                else:
                    node.decompose()

        root = tree.css_first("#__root")
        return root.inner_html if root else ""

    @staticmethod
    def _replace_link(node: Any, url: str, title: str, meta: str, inline: bool = False) -> None:
        if inline:
            frag = f'<a href="{html.escape(url)}">{html.escape(title)}</a>'
        else:
            meta_html = f' <span class="embed-meta">{html.escape(meta)}</span>' if meta else ""
            frag = f'<div class="embed-card"><a class="embed-link" href="{html.escape(url)}">{html.escape(title)}</a>{meta_html}</div>'
        new = LexborHTMLParser(f"<div>{frag}</div>").body.child.child
        if new is not None:
            node.replace_with(new)

    @staticmethod
    def _replace_text(node: Any, text: str) -> None:
        new = LexborHTMLParser(f'<p class="embed">{html.escape(text)}</p>').body.child
        if new is not None:
            node.replace_with(new)

    def clean_html(self, raw: str | None, *, images: bool = True) -> Markup:
        if not raw:
            return Markup("")
        key = (hash(raw), len(raw), images)
        if (hit := self._cache.get(key)) is not None:
            self._cache.move_to_end(key)
            return Markup(hit)
        pre = self._preprocess(raw, images)
        out = nh3.clean(
            pre,
            tags=ALLOWED_TAGS,
            attributes=ALLOWED_ATTRS,
            allowed_classes=ALLOWED_CLASSES,
            attribute_filter=self._attr_filter(images),
            link_rel="noopener noreferrer nofollow",
            url_schemes={"http", "https", "mailto"},
            strip_comments=True,
            set_tag_attribute_values={"img": {"loading": "lazy", "decoding": "async"}},
        )
        self._cache[key] = out
        if len(self._cache) > 300:
            self._cache.popitem(last=False)
        return Markup(out)

    # ------------------------------------------------------------------ notes / comments

    def text_to_html(self, text: str | None) -> Markup:
        """Plain text (comments, notes without body_json) → paragraphs with links."""
        if not text:
            return Markup("")
        paras = re.split(r"\n\s*\n", text.strip())
        out = []
        for p in paras:
            esc = html.escape(p)
            esc = URL_RE.sub(lambda m: self._link(html.unescape(m.group(1))), esc)
            out.append("<p>" + esc.replace("\n", "<br>") + "</p>")
        return Markup("".join(out))

    def _link(self, url: str) -> str:
        href = self.rewrite_href(url)
        label = url if len(url) < 60 else url[:57] + "…"
        if not href:
            return html.escape(url)
        return f'<a href="{html.escape(href)}" rel="noopener noreferrer nofollow">{html.escape(label)}</a>'

    def prosemirror(self, doc: Any) -> Markup:
        """Render Substack's ProseMirror JSON (used by notes and comments)."""
        if not isinstance(doc, dict):
            return Markup("")
        return Markup(self._pm(doc, 0))

    def _pm(self, node: dict[str, Any], depth: int) -> str:
        if depth > 30:
            return ""
        t = node.get("type")
        kids = "".join(self._pm(c, depth + 1) for c in node.get("content") or [] if isinstance(c, dict))
        attrs = node.get("attrs") or {}
        if t == "text":
            s = html.escape(node.get("text", ""))
            for mark in node.get("marks") or []:
                mt = mark.get("type")
                if mt in ("bold", "strong"):
                    s = f"<strong>{s}</strong>"
                elif mt in ("italic", "em"):
                    s = f"<em>{s}</em>"
                elif mt == "code":
                    s = f"<code>{s}</code>"
                elif mt in ("strike", "strikethrough"):
                    s = f"<s>{s}</s>"
                elif mt == "link":
                    href = self.rewrite_href((mark.get("attrs") or {}).get("href", ""))
                    if href:
                        s = f'<a href="{html.escape(href)}" rel="noopener noreferrer nofollow">{s}</a>'
            return s
        simple = {
            "paragraph": "p", "blockquote": "blockquote", "bullet_list": "ul", "bulletList": "ul",
            "ordered_list": "ol", "orderedList": "ol", "list_item": "li", "listItem": "li",
            "code_block": "pre", "codeBlock": "pre",
        }  # fmt: skip
        if t in simple:
            tag = simple[t]
            return f"<{tag}>{kids}</{tag}>"
        if t == "heading":
            lvl = min(max(int(attrs.get("level") or 3), 3), 6)
            return f"<h{lvl}>{kids}</h{lvl}>"
        if t in ("hard_break", "hardBreak"):
            return "<br>"
        if t in ("horizontal_rule", "horizontalRule"):
            return "<hr>"
        if t and "mention" in t:
            name = attrs.get("name") or attrs.get("label") or ""
            return f"<strong>@{html.escape(str(name))}</strong>"
        if t in ("image", "image2"):
            src = self.media(attrs.get("src"), 1200)
            return f'<img src="{html.escape(src)}" alt="" loading="lazy">' if src else ""
        return kids

    def note_body(self, comment: dict[str, Any]) -> Markup:
        if comment.get("body_json"):
            out = self.prosemirror(comment["body_json"])
            if str(out).strip():
                return out
        return self.text_to_html(comment.get("body"))


def search_target(renderer: Renderer, q: str) -> str | None:
    """If a search query is a Substack URL or @handle, return the local route for it."""
    q = q.strip()
    if re.match(r"^@[A-Za-z0-9_.-]{1,64}$", q):
        return renderer.u(f"/{q}")
    if re.match(r"^[a-z0-9-]+\.substack\.com(/.*)?$", q):
        q = "https://" + q
    if q.startswith(("http://", "https://")):
        return renderer.local_path(unquote(q))
    return None


def quote_path(s: str) -> str:
    return quote(s, safe="")
