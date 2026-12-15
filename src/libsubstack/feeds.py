# SPDX-License-Identifier: GPL-3.0-or-later
"""RSS 2.0 feeds whose links and media all point at this instance."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from email.utils import format_datetime
from xml.sax.saxutils import escape

ABS_RE = re.compile(r'(\s(?:src|href))="(/[^/"][^"]*|/)"')


def absolutize(html: str, origin: str) -> str:
    return ABS_RE.sub(lambda m: f'{m.group(1)}="{origin}{m.group(2)}"', html)


def rfc822(iso: str | None) -> str:
    if not iso:
        return format_datetime(datetime.now(UTC))
    try:
        return format_datetime(datetime.fromisoformat(iso.replace("Z", "+00:00")))
    except ValueError:
        return format_datetime(datetime.now(UTC))


def _cdata(s: str) -> str:
    return "<![CDATA[" + s.replace("]]>", "]]]]><![CDATA[>") + "]]>"


def build_rss(*, title: str, link: str, self_url: str, description: str, items: list[dict[str, str]], image: str = "") -> str:
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom" xmlns:content="http://purl.org/rss/1.0/modules/content/" xmlns:dc="http://purl.org/dc/elements/1.1/">',
        "<channel>",
        f"<title>{escape(title)}</title>",
        f"<link>{escape(link)}</link>",
        f"<description>{escape(description or title)}</description>",
        f'<atom:link href="{escape(self_url)}" rel="self" type="application/rss+xml"/>',
        f"<lastBuildDate>{format_datetime(datetime.now(UTC))}</lastBuildDate>",
        "<generator>libsubstack</generator>",
    ]
    if image:
        out.append(f"<image><url>{escape(image)}</url><title>{escape(title)}</title><link>{escape(link)}</link></image>")
    for it in items:
        out.append("<item>")
        out.append(f"<title>{escape(it.get('title') or '')}</title>")
        out.append(f"<link>{escape(it['link'])}</link>")
        out.append(f'<guid isPermaLink="false">{escape(it.get("guid") or it["link"])}</guid>')
        out.append(f"<pubDate>{rfc822(it.get('date'))}</pubDate>")
        if it.get("author"):
            out.append(f"<dc:creator>{escape(it['author'])}</dc:creator>")
        if it.get("summary"):
            out.append(f"<description>{escape(it['summary'])}</description>")
        if it.get("content"):
            out.append(f"<content:encoded>{_cdata(it['content'])}</content:encoded>")
        if it.get("enclosure"):
            out.append(f'<enclosure url="{escape(it["enclosure"])}" type="{escape(it.get("enclosure_type") or "audio/mpeg")}" length="0"/>')
        out.append("</item>")
    out.append("</channel></rss>")
    return "\n".join(out)
