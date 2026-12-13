"""Turn a source's feed into critiques: RSS 2.0 (blogs, podcasts) and Atom (YouTube)."""
from __future__ import annotations

import html
import re
import tomllib
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

from .models import Critique, Kind, Source

ATOM = "{http://www.w3.org/2005/Atom}"
MEDIA = "{http://search.yahoo.com/mrss/}"
_TAGS = re.compile(r"<[^>]+>")


def load_sources(path: Path) -> list[Source]:
    """Read ``[[source]]`` tables (name, kind, feed) from a TOML file."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    sources = []
    for entry in data.get("source", []):
        try:
            sources.append(Source(entry["name"], Kind(entry["kind"]), entry["feed"]))
        except (KeyError, ValueError) as e:
            raise ValueError(f"{path}: bad source {entry!r}: {e}") from e
    names = [s.name for s in sources]
    if len(names) != len(set(names)):
        raise ValueError(f"{path}: two sources share a name")
    return sources


def _plain(text: str) -> str:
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
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date().isoformat()  # Atom
    except ValueError:
        return ""


def parse_feed(xml: str, source: Source) -> list[Critique]:
    root = ET.fromstring(xml)
    critiques = []
    for item in root.iter("item"):  # RSS 2.0
        link = (item.findtext("link") or "").strip()
        if not link:  # some podcasts only give the audio file
            enclosure = item.find("enclosure")
            link = enclosure.get("url", "") if enclosure is not None else ""
        if not link:
            continue
        critiques.append(Critique(
            url=link,
            source=source.name,
            kind=source.kind,
            title=_plain(item.findtext("title") or ""),
            published=_iso_date(item.findtext("pubDate") or ""),
            summary=_plain(item.findtext("description") or "")[:2000],
        ))
    for entry in root.iter(f"{ATOM}entry"):  # Atom, YouTube channel feeds
        link_el = entry.find(f"{ATOM}link[@rel='alternate']")
        if link_el is None:  # (an Element with no children is falsy: no `or` here)
            link_el = entry.find(f"{ATOM}link")
        link = link_el.get("href", "") if link_el is not None else ""
        if not link:
            continue
        summary = entry.findtext(f"{MEDIA}group/{MEDIA}description") or entry.findtext(f"{ATOM}summary") or ""
        critiques.append(Critique(
            url=link,
            source=source.name,
            kind=source.kind,
            title=_plain(entry.findtext(f"{ATOM}title") or ""),
            published=_iso_date(entry.findtext(f"{ATOM}published") or entry.findtext(f"{ATOM}updated") or ""),
            summary=_plain(summary)[:2000],
        ))
    return critiques
