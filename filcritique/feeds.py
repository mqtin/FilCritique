"""Read a source's items as critiques, keeping metadata only.

Formats: RSS 2.0 (blogs, podcasts), Atom (YouTube channels) and the WordPress REST API
(for sites whose RSS is broken; it also serves the whole archive).

What is kept is metadata: title, date, link, categories and, for podcasts and videos,
the description the publisher wrote for the episode. A text's own words (RSS
``content:encoded``, a WordPress post's content or excerpt) are never read.
"""
from __future__ import annotations

import html
import json
import re
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

from . import http
from .models import Critique, Kind, Rule, Source

ATOM = "{http://www.w3.org/2005/Atom}"
MEDIA = "{http://search.yahoo.com/mrss/}"
_TAGS = re.compile(r"<[^>]+>")
FIELDS = ("title", "description", "categories", "chapters")  # chapters: cut from the description

Fetch = Callable[[str], str]


class FeedError(Exception):
    pass


def load_sources(path: Path) -> list[Source]:
    """Read ``[[source]]`` tables from a TOML file (format in sources.toml's header)."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    sources = []
    for entry in data.get("source", []):
        try:
            rules = tuple(Rule(r["field"], r["pattern"]) for r in entry.get("rule", []))
            for rule in rules:
                if rule.field not in FIELDS:
                    raise ValueError(f"rule field {rule.field!r} is not one of {FIELDS}")
                compiled = re.compile(rule.pattern)
                if not {"film", "person", "subject"} & set(compiled.groupindex):
                    raise ValueError(f"rule {rule.pattern!r} has no (?P<film>…), (?P<person>…) or (?P<subject>…) group")
            for pattern in entry.get("skip", []) + entry.get("only", []):
                re.compile(pattern)
            fields = tuple(entry.get("fields", ()))
            if set(fields) - set(FIELDS):
                raise ValueError(f"fields must be among {FIELDS}")
            sources.append(Source(
                name=entry["name"], kind=Kind(entry["kind"]), feed=entry["feed"],
                format=entry.get("format", "rss"), fields=fields, rules=rules,
                skip=tuple(entry.get("skip", ())), only=tuple(entry.get("only", ())), site=entry.get("site", ""),
                channel_id=entry.get("channel_id", ""), lang=entry.get("lang", "fr"),
            ))
        except (KeyError, ValueError, re.error) as e:
            raise ValueError(f"{path}: bad source {entry.get('name', entry)!r}: {e}") from e
        if sources[-1].format not in ("rss", "wordpress"):
            raise ValueError(f"{path}: {sources[-1].name}: format must be rss or wordpress")
    names = [s.name for s in sources]
    if len(names) != len(set(names)):
        raise ValueError(f"{path}: two sources share a name")
    return sources


def plain(text: str) -> str:
    return " ".join(html.unescape(_TAGS.sub(" ", text)).split())


def _iso_date(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    try:
        return parsedate_to_datetime(raw).date().isoformat()  # RSS: RFC 822
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date().isoformat()  # Atom, WordPress
    except ValueError:
        return ""


def _is_web(url: str) -> bool:
    """Only http(s) links become critiques: a page links to them (no ``javascript:`` from a feed)."""
    return url.lower().startswith(("https://", "http://"))


def _critique(source: Source, url: str, title: str, published: str, description: str,
              categories: list[str]) -> Critique:
    keep = source.kept_fields
    return Critique(
        url=url, source=source.name, kind=source.kind, title=plain(title), published=published,
        summary=plain(description)[:3000] if "description" in keep else "",
        categories=[plain(c) for c in categories if c.strip()] if "categories" in keep else [],
    )


def parse_feed(xml: str, source: Source) -> list[Critique]:
    root = ET.fromstring(xml)
    critiques = []
    for item in root.iter("item"):  # RSS 2.0
        link = (item.findtext("link") or "").strip()
        if not link:  # some podcasts only give the audio file
            enclosure = item.find("enclosure")
            link = enclosure.get("url", "") if enclosure is not None else ""
        if not _is_web(link):
            continue
        critiques.append(_critique(
            source, link, item.findtext("title") or "", _iso_date(item.findtext("pubDate") or ""),
            item.findtext("description") or "", [c.text or "" for c in item.findall("category")]))
    for entry in root.iter(f"{ATOM}entry"):  # Atom, YouTube channel feeds
        link_el = entry.find(f"{ATOM}link[@rel='alternate']")
        if link_el is None:  # (an Element with no children is falsy: no `or` here)
            link_el = entry.find(f"{ATOM}link")
        link = link_el.get("href", "") if link_el is not None else ""
        if not _is_web(link):
            continue
        description = entry.findtext(f"{MEDIA}group/{MEDIA}description") or entry.findtext(f"{ATOM}summary") or ""
        critiques.append(_critique(
            source, link, entry.findtext(f"{ATOM}title") or "",
            _iso_date(entry.findtext(f"{ATOM}published") or entry.findtext(f"{ATOM}updated") or ""),
            description, [c.get("term", "") for c in entry.findall(f"{ATOM}category")]))
    return critiques


# WordPress

def _wp_base(source: Source) -> str:
    return source.feed.rstrip("/") + "/wp-json/wp/v2"


def wordpress_categories(source: Source, fetch: Fetch) -> dict[int, str]:
    names: dict[int, str] = {}
    for page in range(1, 20):
        try:
            batch = json.loads(fetch(f"{_wp_base(source)}/categories?per_page=100&page={page}&_fields=id,name"))
        except http.FetchError:
            break
        if not batch:
            break
        names.update({c["id"]: html.unescape(c["name"]) for c in batch})
        if len(batch) < 100:
            break
    return names


def wordpress_pages(source: Source, pages: int | None, per_page: int = 50,
                    fetch: Fetch | None = None) -> Iterator[list[Critique]]:
    """Posts newest first, one list per page; ``pages=None`` reads the whole archive."""
    fetch = fetch or http.get
    categories = wordpress_categories(source, fetch)
    page = 1
    while pages is None or page <= pages:
        url = f"{_wp_base(source)}/posts?per_page={per_page}&page={page}&_fields=date,link,title,categories"
        try:
            posts = json.loads(fetch(url))
        except http.FetchError as e:
            if e.status == 400 and page > 1:  # WordPress's answer past the last page
                return
            raise
        if not posts:
            return
        yield [_critique(source, p["link"], p["title"]["rendered"], _iso_date(p["date"]), "",
                         [categories.get(c, "") for c in p.get("categories", [])]) for p in posts
               if _is_web(p.get("link", ""))]
        if len(posts) < per_page:
            return
        page += 1


def fetch_source(source: Source, fetch: Fetch | None = None) -> list[Critique]:
    """The latest items, for the regular refresh."""
    fetch = fetch or http.get
    try:
        if source.format == "wordpress":
            return [c for batch in wordpress_pages(source, pages=1, fetch=fetch) for c in batch]
        return parse_feed(fetch(source.feed), source)
    except (ET.ParseError, json.JSONDecodeError, KeyError) as e:
        raise FeedError(f"{source.name}: unreadable feed ({e})") from e
