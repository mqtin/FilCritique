"""What the pages and tools need: refresh the sources, build a member's report."""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field

from . import feeds, http, letterboxd, linker, wikidata
from .db import Store
from .models import Critique, Film, Person, Source

log = logging.getLogger(__name__)

MEMBER_CACHE_SECONDS = 15 * 60


@dataclass
class FeedResult:
    source: str
    items: int = 0
    new: int = 0
    error: str = ""


@dataclass
class RefreshResult:
    feeds: list[FeedResult]
    links: linker.LinkReport


def store_items(store: Store, critiques: Iterable[Critique]) -> tuple[int, int]:
    items = new = 0
    for critique in critiques:
        items += 1
        new += store.add_critique(critique)
    return items, new


def refresh(store: Store, sources: list[Source], query: wikidata.Query = wikidata.sparql) -> RefreshResult:
    """Read every source's latest items, then link whatever is new or changed."""
    results = []
    for source in sources:
        result = FeedResult(source.name)
        try:
            result.items, result.new = store_items(store, feeds.fetch_source(source))
        except (http.FetchError, feeds.FeedError) as e:
            result.error = str(e)
            log.warning("source %s: %s", source.name, e)
        results.append(result)
    store.commit()
    return RefreshResult(results, linker.link(store, sources, store.critiques(unprocessed_only=True), query))


@dataclass
class Entry:
    film: Film
    note: str = ""  # "watched 2026-12-12, 4.5/5, liked"
    about_film: list[Critique] = field(default_factory=list)
    about_directors: list[tuple[Person, list[Critique]]] = field(default_factory=list)

    @property
    def has_critiques(self) -> bool:
        return bool(self.about_film or self.about_directors)


def entry(store: Store, film: Film, note: str = "") -> Entry:
    about_directors = [(p, cs) for p in film.directors if (cs := store.critiques_about_person(p.qid))]
    return Entry(film, note, store.critiques_about_film(film.id), about_directors)


@dataclass
class Section:
    title: str
    entries: list[Entry]
    error: str = ""  # Letterboxd refused this part

    @property
    def with_critiques(self) -> list[Entry]:
        return [e for e in self.entries if e.has_critiques]

    @property
    def without_critiques(self) -> list[Entry]:
        return [e for e in self.entries if not e.has_critiques]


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
    # HTML pages: Letterboxd's bot protection often answers 403, so they are best effort.
    # Favourites come last: that page is the one most often refused.
    if watchlist_pages:
        try:
            sections.append(("Watchlist", [(f, "") for f in letterboxd.watchlist(user, watchlist_pages)]))
        except http.FetchError as e:
            sections.append(("Watchlist", []))
            errors["Watchlist"] = str(e)
    try:
        sections.append(("Favourites", [(f, "") for f in letterboxd.favourites(user)]))
    except http.FetchError as e:
        sections.append(("Favourites", []))
        errors["Favourites"] = str(e)
    with _cache_lock:
        _cache[key] = (time.monotonic(), sections, errors)
    return sections, errors


def member_report(store: Store, user: str, watchlist_pages: int = 1,
                  query: wikidata.Query = wikidata.sparql) -> list[Section]:
    raw, errors = _letterboxd_films(user, watchlist_pages)
    all_films = list({f.slug: f for _, entries in raw for f, _ in entries}.values())
    known = {f.slug: f for f in linker.identify_films(store, all_films, query)}
    report = []
    for title, entries in raw:
        unique: dict[str, tuple[Film, str]] = {}
        for f, note in entries:  # newest first: a film watched twice keeps its latest watch
            unique.setdefault(f.slug, (known.get(f.slug, f), note))
        report.append(Section(title, [entry(store, f, note) for f, note in unique.values()], errors.get(title, "")))
    return report


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
