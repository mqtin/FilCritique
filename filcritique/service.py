"""What the pages need, without the web: refresh the feeds, build a member's report."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field

from . import feeds, http, letterboxd
from .db import Store
from .models import Critique, Film, Source

log = logging.getLogger(__name__)

MEMBER_CACHE_SECONDS = 15 * 60


@dataclass
class FeedResult:
    source: str
    items: int = 0
    new: int = 0
    error: str = ""


def refresh_feeds(store: Store, sources: list[Source]) -> list[FeedResult]:
    results = []
    for source in sources:
        result = FeedResult(source.name)
        try:
            critiques = feeds.parse_feed(http.get(source.feed), source)
        except (http.FetchError, feeds.ET.ParseError) as e:
            result.error = str(e)
            log.warning("feed %s: %s", source.name, e)
        else:
            result.items = len(critiques)
            result.new = sum(store.add_critique(c) for c in critiques)
        results.append(result)
    store.auto_link(store.films(), store.critiques())
    store.commit()
    return results


@dataclass
class Entry:
    film: Film
    note: str = ""  # "watched 12 Dec, 4.5/5, liked"
    critiques: list[tuple[Critique, str]] = field(default_factory=list)


@dataclass
class Section:
    title: str
    entries: list[Entry]
    error: str = ""  # Letterboxd refused this part

    @property
    def with_critiques(self) -> list[Entry]:
        return [e for e in self.entries if e.critiques]

    @property
    def without_critiques(self) -> list[Entry]:
        return [e for e in self.entries if not e.critiques]


def _diary_note(watched: str, rating: float | None, liked: bool, rewatch: bool) -> str:
    parts = [f"watched {watched}" if watched else "watched"]
    if rating:
        parts.append(f"{rating:g}/5")
    if liked:
        parts.append("liked")
    if rewatch:
        parts.append("rewatch")
    return ", ".join(parts)


RawSections = list[tuple[str, list[tuple[Film, str]]]]  # section title, (film, note) pairs
_cache: dict[tuple[str, int], tuple[float, RawSections, dict[str, str]]] = {}
_cache_lock = threading.Lock()


def _letterboxd_films(user: str, watchlist_pages: int) -> tuple[RawSections, dict[str, str]]:
    """Films per section, and per section the error that hid it. Cached for a while.

    Raises http.FetchError when even the RSS feed (the reliable part) fails.
    """
    key = (user.lower(), watchlist_pages)
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < MEMBER_CACHE_SECONDS:
            return hit[1], hit[2]

    diary = letterboxd.recent(user)
    sections: RawSections = [
        ("Recently watched", [(e.film, _diary_note(e.watched, e.rating, e.liked, e.rewatch)) for e in diary])]
    errors: dict[str, str] = {}
    # HTML pages: Letterboxd's bot protection sometimes answers 403, so they are best effort
    try:
        sections.append(("Favourites", [(f, "") for f in letterboxd.favourites(user)]))
    except http.FetchError as e:
        sections.append(("Favourites", []))
        errors["Favourites"] = str(e)
    if watchlist_pages:
        try:
            sections.append(("Watchlist", [(f, "") for f in letterboxd.watchlist(user, watchlist_pages)]))
        except http.FetchError as e:
            sections.append(("Watchlist", []))
            errors["Watchlist"] = str(e)
    with _cache_lock:
        _cache[key] = (time.monotonic(), sections, errors)
    return sections, errors


def member_report(store: Store, user: str, watchlist_pages: int = 1) -> list[Section]:
    raw, errors = _letterboxd_films(user, watchlist_pages)
    films = {f.slug: f for _, entries in raw for f, _ in entries}
    for film in films.values():
        store.upsert_film(film)
    store.auto_link(films.values(), store.critiques())
    store.commit()
    report = []
    for title, entries in raw:
        unique: dict[str, tuple[Film, str]] = {}
        for f, note in entries:  # newest first: a film watched twice keeps its latest watch
            unique.setdefault(f.slug, (f, note))
        report.append(Section(title, [
            Entry(store.film(f.slug) or f, note, store.critiques_for(f.slug)) for f, note in unique.values()
        ], errors.get(title, "")))
    return report


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
