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
MEMBER_CACHE_SIZE = 300  # members' pages kept: any visitor can ask for any username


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
        store.commit()  # before the next feed's fetch: the write lock is never held over the network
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
_cache: dict[tuple[str, str, int], tuple[float, RawSections, dict[str, str]]] = {}
_cache_lock = threading.Lock()
TABS = {"recent": "Recently watched", "films": "Films", "watchlist": "Watchlist"}


def _letterboxd_films(user: str, tab: str, pages: int) -> tuple[RawSections, dict[str, str]]:
    """The diary (always: it is the reliable part and says which tab to open), plus the films of
    ``tab`` when it is another one, and per section the error that hid it. Cached for a while.

    Raises http.FetchError when even the RSS feed fails.
    """
    key = (user.lower(), tab, pages)
    with _cache_lock:
        hit = _cache.get(key)
        # a refusal is kept a minute only: Letterboxd's bot protection lets go soon
        if hit and time.monotonic() - hit[0] < (60 if hit[2] else MEMBER_CACHE_SECONDS):
            return hit[1], hit[2]

    diary = letterboxd.recent(user)
    sections: RawSections = [
        (TABS["recent"], [(e.film, _diary_note(e.watched, e.rating, e.liked, e.rewatch)) for e in diary])]
    errors: dict[str, str] = {}
    # HTML pages: Letterboxd's bot protection often answers 403, so they are best effort,
    # and only the one of the open tab is read.
    try:
        if tab == "watchlist":
            sections.append((TABS[tab], [(f, "") for f in letterboxd.watchlist(user, pages)]))
        elif tab == "films":
            films = letterboxd.watched(user, pages)
            films.sort(key=lambda f: not f[2])  # liked first: the grid has no date order to keep
            sections.append((TABS[tab], [(f, ", ".join(x for x in (f"{rating:g}/5" if rating else "",
                                                                   "liked" if liked else "") if x))
                                         for f, rating, liked in films]))
    except http.FetchError as e:
        sections.append((TABS[tab], []))
        errors[TABS[tab]] = str(e)
    with _cache_lock:
        now = time.monotonic()
        for k in [k for k, v in _cache.items() if now - v[0] >= MEMBER_CACHE_SECONDS]:
            del _cache[k]
        while len(_cache) >= MEMBER_CACHE_SIZE:  # still full: the oldest go (dicts keep insertion order)
            del _cache[next(iter(_cache))]
        _cache.pop(key, None)
        _cache[key] = (now, sections, errors)
    return sections, errors


def member_report(store: Store, user: str, tab: str = "recent", pages: int = 1,
                  query: wikidata.Query = wikidata.sparql) -> list[Section]:
    raw, errors = _letterboxd_films(user, tab, pages)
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
