"""What the pages and tools need: refresh the sources, build a member's report."""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Collection, Iterable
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

    def groups(self, skip_person: str | None = None) -> list[Group]:
        """The critiques under their headings: about the film, then about each director."""
        found = [Group(None, self.about_film)] if self.about_film else []
        return found + [Group(p, cs) for p, cs in self.about_directors if p.qid != skip_person]

    def cut(self, limit: int, skip_person: str | None = None) -> tuple[list[Group], list[Group], int]:
        """The first ``limit`` critiques, the rest (hidden behind "more" on a card), how many the rest has.
        A group split in two goes on in the rest without its heading again."""
        shown: list[Group] = []
        rest: list[Group] = []
        left = limit
        for g in self.groups(skip_person):
            if left >= len(g.critiques):
                shown.append(g)
            elif left > 0:
                shown.append(Group(g.person, g.critiques[:left]))
                rest.append(Group(g.person, g.critiques[left:], continued=True))
            else:
                rest.append(g)
            left -= len(g.critiques)
        return shown, rest, sum(len(g.critiques) for g in rest)


@dataclass
class Group:
    person: Person | None  # None: about the film itself
    critiques: list[Critique]
    continued: bool = False  # the rest of a group whose first critiques are shown above


def entry(store: Store, film: Film, note: str = "", hidden: Collection[str] = ()) -> Entry:
    """A film with its critiques, leaving out the sources in ``hidden`` (the ones a visitor unticked)."""
    about_directors = [(p, cs) for p in film.directors if (cs := store.critiques_about_person(p.qid, hidden))]
    return Entry(film, note, store.critiques_about_film(film.id, hidden), about_directors)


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
                  query: wikidata.Query = wikidata.sparql, hidden: Collection[str] = ()) -> list[Section]:
    raw, errors = _letterboxd_films(user, tab, pages)
    all_films = list({f.slug: f for _, entries in raw for f, _ in entries}.values())
    known = {f.slug: f for f in linker.identify_films(store, all_films, query)}
    report = []
    for title, entries in raw:
        unique: dict[str, tuple[Film, str]] = {}
        for f, note in entries:  # newest first: a film watched twice keeps its latest watch
            unique.setdefault(f.slug, (known.get(f.slug, f), note))
        report.append(Section(title, [entry(store, f, note, hidden) for f, note in unique.values()], errors.get(title, "")))
    return report


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
