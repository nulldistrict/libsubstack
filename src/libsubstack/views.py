# SPDX-License-Identifier: GPL-3.0-or-later
"""Normalize Substack API objects into small dicts the templates can use."""

from __future__ import annotations

import math
from typing import Any

from .render import Renderer


def _pub_sub(pub: dict[str, Any] | None) -> str:
    return (pub or {}).get("subdomain") or ""


def byline(post: dict[str, Any]) -> str:
    names = [b.get("name") for b in post.get("publishedBylines") or [] if b.get("name")]
    return ", ".join(names)


def post_card(r: Renderer, post: dict[str, Any], sub: str, pub: dict[str, Any] | None = None, *, images: bool = True) -> dict[str, Any]:
    wc = post.get("wordcount") or 0
    cover = post.get("cover_image")
    return {
        "kind": "post",
        "id": post.get("id"),
        "title": post.get("title") or "(untitled)",
        "subtitle": post.get("subtitle") or post.get("description") or "",
        "url": r.u(f"/pub/{sub}/p/{post.get('slug')}"),
        "date": post.get("post_date"),
        "cover": r.media(cover, 480) if (cover and images) else "",
        "paid": post.get("audience") == "only_paid",
        "type": post.get("type"),
        "comments": post.get("comment_count") or 0,
        "likes": post.get("reaction_count") or 0,
        "minutes": max(1, math.ceil(wc / 238)) if wc else None,
        "author": byline(post),
        "pub_name": (pub or {}).get("name") or "",
        "pub_url": r.u(f"/pub/{sub}") if sub else "",
    }


def user_view(r: Renderer, u: dict[str, Any] | None, *, images: bool = True) -> dict[str, Any]:
    u = u or {}
    handle = u.get("handle") or ""
    return {
        "name": u.get("name") or handle or "Unknown",
        "handle": handle,
        "url": r.u(f"/@{handle}") if handle else "",
        "photo": r.media(u.get("photo_url"), 96) if images else "",
        "bio": u.get("bio") or "",
    }


def note_view(r: Renderer, item: dict[str, Any], *, images: bool = True, depth: int = 0) -> dict[str, Any]:
    c = item.get("comment") or item
    author = {"name": c.get("name"), "handle": c.get("handle"), "photo_url": c.get("photo_url")}
    attachments: list[dict[str, Any]] = []
    for att in c.get("attachments") or []:
        t = att.get("type")
        if t == "image" and att.get("imageUrl"):
            attachments.append(
                {
                    "kind": "image",
                    "src": r.media(att["imageUrl"], 1200) if images else "",
                    "full": r.media(att["imageUrl"], 2400),
                    "w": att.get("imageWidth"),
                    "h": att.get("imageHeight"),
                }
            )
        elif t == "post" and att.get("post"):
            pub = att.get("publication") or {}
            attachments.append(post_card(r, att["post"], _pub_sub(pub), pub, images=images))
        elif t == "comment" and att.get("comment") and depth < 2:
            attachments.append({"kind": "quote", "note": note_view(r, att["comment"], images=images, depth=depth + 1)})
        elif t == "link" and att.get("linkMetadata"):
            lm = att["linkMetadata"]
            url = lm.get("url") or ""
            attachments.append(
                {
                    "kind": "link",
                    "url": r.rewrite_href(url),
                    "title": lm.get("title") or url,
                    "description": lm.get("description") or "",
                    "host": lm.get("host") or "",
                    "image": r.media(lm.get("image"), 480) if (images and lm.get("image")) else "",
                }
            )
        elif t in ("video", "audio"):
            attachments.append({"kind": "media", "label": "Video" if t == "video" else "Audio"})
    body = r.note_body(c)
    return {
        "kind": "note",
        "long": len(c.get("body") or "") > 700,
        "id": c.get("id"),
        "url": r.u(f"/note/{c.get('id')}") if c.get("id") else "",
        "author": user_view(r, author, images=images),
        "date": c.get("date"),
        "body": body,
        "attachments": attachments,
        "replies": c.get("children_count") or 0,
        "likes": c.get("reaction_count") or 0,
        "restacks": c.get("restacks") or 0,
    }


def feed_item(r: Renderer, item: dict[str, Any], *, images: bool = True, owner_id: int | None = None) -> dict[str, Any] | None:
    """One entry of a profile feed or search result."""
    t = item.get("type")
    ctx = item.get("context") or {}
    users = ctx.get("users") or []
    restacker = None
    if ctx.get("type") in ("post_restack", "comment_restack", "note_restack") and users:
        restacker = user_view(r, users[0], images=False)
    if t == "post" and item.get("post"):
        pub = item.get("publication") or {}
        sub = _pub_sub(pub)
        if not sub:
            return None
        view = post_card(r, item["post"], sub, pub, images=images)
    elif t == "comment" and item.get("comment"):
        view = note_view(r, item, images=images)
        # A comment on a post (not a standalone note): show what it is replying to.
        post, pub = item.get("post"), item.get("publication")
        if post and pub and ctx.get("type") == "comment":
            view["on_post"] = {"title": post.get("title"), "url": r.u(f"/pub/{_pub_sub(pub)}/p/{post.get('slug')}")}
        parents = item.get("parentComments") or []
        if parents:
            view["parent"] = note_view(r, parents[-1], images=False, depth=2)
    else:
        return None
    view["restacked_by"] = restacker
    return view


def comment_tree(r: Renderer, comments: list[dict[str, Any]], depth: int = 0) -> list[dict[str, Any]]:
    out = []
    for c in comments:
        if c.get("deleted") or c.get("status") == "deleted":
            body = None
        else:
            body = r.text_to_html(c.get("body"))
        out.append(
            {
                "id": c.get("id"),
                "author": user_view(r, {"name": c.get("name"), "handle": c.get("handle"), "photo_url": c.get("photo_url")}, images=False),
                "date": c.get("date"),
                "body": body,
                "likes": c.get("reaction_count") or 0,
                "children": comment_tree(r, c.get("children") or [], depth + 1) if depth < 12 else [],
                "depth": depth,
            }
        )
    return out


def count_comments(tree: list[dict[str, Any]]) -> int:
    return sum(1 + count_comments(c["children"]) for c in tree)
