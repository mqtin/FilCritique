"""Read a Letterboxd member's films without the (invite-only) API.

* recent diary entries: the member RSS feed, ``/<user>/rss/`` (about 50 latest)
* favourites: the four posters in the ``#favourites`` section of the profile page
* watchlist: the poster grid of ``/<user>/watchlist/page/N/`` (28 films a page)
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable

from . import http
from .models import DiaryEntry, Film

BASE = "https://letterboxd.com"
NS = {"letterboxd": "https://letterboxd.com", "tmdb": "https://themoviedb.org"}

Fetch = Callable[[str], str]

_SLUG_IN_LINK = re.compile(r"/film/([^/]+)/")
_POSTER = re.compile(r'data-item-name="([^"]*)"\s+data-item-slug="([^"]*)"')
_NAME_YEAR = re.compile(r"^(.*) \((\d{4})\)$")
_IMG = re.compile(r'<img src="([^"]+)"')


def _text(item: ET.Element, path: str) -> str:
    return (item.findtext(path, default="", namespaces=NS) or "").strip()


def parse_rss(xml: str) -> list[DiaryEntry]:
    entries = []
    for item in ET.fromstring(xml).iter("item"):
        title = _text(item, "letterboxd:filmTitle")
        match = _SLUG_IN_LINK.search(_text(item, "link"))
        if not title or not match:  # lists and other non-diary items
            continue
        year = _text(item, "letterboxd:filmYear")
        tmdb = _text(item, "tmdb:movieId")
        rating = _text(item, "letterboxd:memberRating")
        poster = _IMG.search(item.findtext("description") or "")
        slug = match.group(1)
        film = Film(f"lb:{slug}", title, int(year) if year else None, slug, int(tmdb) if tmdb else None,
                    html.unescape(poster.group(1)) if poster else "")
        entries.append(DiaryEntry(
            film=film,
            watched=_text(item, "letterboxd:watchedDate"),
            rating=float(rating) if rating else None,
            liked=_text(item, "letterboxd:memberLike") == "Yes",
            rewatch=_text(item, "letterboxd:rewatch") == "Yes",
        ))
    return entries


def parse_posters(page: str) -> list[Film]:
    """Films of a poster grid, in page order, from their ``data-item-*`` attributes."""
    films: list[Film] = []
    seen: set[str] = set()
    for name, slug in _POSTER.findall(page):
        if slug in seen:
            continue
        seen.add(slug)
        name = html.unescape(name)
        m = _NAME_YEAR.match(name)
        films.append(Film(f"lb:{slug}", m.group(1), int(m.group(2)), slug) if m else Film(f"lb:{slug}", name, slug=slug))
    return films


def parse_favourites(profile: str) -> list[Film]:
    start = profile.find('id="favourites"')
    if start < 0:
        return []
    end = profile.find("</section>", start)
    return parse_posters(profile[start:end if end > 0 else None])


def recent(user: str, fetch: Fetch | None = None) -> list[DiaryEntry]:
    return parse_rss((fetch or http.get)(f"{BASE}/{user}/rss/"))


def favourites(user: str, fetch: Fetch | None = None) -> list[Film]:
    return parse_favourites((fetch or http.get)(f"{BASE}/{user}/"))


def watchlist(user: str, pages: int = 1, fetch: Fetch | None = None) -> list[Film]:
    films: list[Film] = []
    for page in range(1, pages + 1):
        batch = parse_posters((fetch or http.get)(f"{BASE}/{user}/watchlist/page/{page}/"))
        if not batch:
            break
        films.extend(batch)
    return films


_OG_IMAGE = re.compile(r'<meta property="og:image" content="(https://a\.ltrbxd\.com/[^"]+)"')


def poster(slug: str, fetch: Fetch | None = None) -> str:
    """The poster of a film, from its Letterboxd page (that page, unlike members' pages, is
    rarely refused); "" when it has none. Raises http.FetchError."""
    m = _OG_IMAGE.search((fetch or http.get)(f"{BASE}/film/{slug}/"))
    return html.unescape(m.group(1)) if m else ""
