"""Decide which Wikidata film or director a claim means, or leave it to a person.

Exact title/name lookups first, Wikidata's fuzzy search for what they miss. A film
is accepted when:
- the claim names a director and one of the candidates was directed by them, or
- the claim gives a year and a candidate came out that year (±1), or
- exactly one work in Wikidata has that title, or
- one came out in the two years before the critique (critics review what just came out), or
- one is far better known than the others (three times as many Wikipedia articles).
A person is accepted when they directed something and, after a fuzzy search, their
name is the one asked for (accents, case and hyphens aside). When several directors
share the name, the one with clearly more films wins; otherwise a person decides.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from . import wikidata
from .extract import split_people
from .models import About, Claim
from .text import fold
from .wikidata import FilmRecord, PersonRecord, Query


@dataclass
class Resolution:
    claim: Claim
    film: FilmRecord | None = None
    person: PersonRecord | None = None
    candidates: list[FilmRecord | PersonRecord] = field(default_factory=list)  # when no decision

    @property
    def resolved(self) -> bool:
        return self.film is not None or self.person is not None


def _squash(text: str) -> str:
    return fold(text).replace(" ", "")


def same_person(hint: str, name: str) -> bool:
    """``Bong Joon-ho`` = ``Bong Joon Ho``; ``Fuller`` = ``Samuel Fuller``; ``S. Baker`` = ``Sean Baker``."""
    a, b = fold(hint).split(), fold(name).split()
    if not a or not b:
        return False
    if "".join(a) == "".join(b):
        return True
    if a[-1] != b[-1] and not (len(b[-1]) >= 5 and SequenceMatcher(None, a[-1], b[-1]).ratio() >= 0.85):
        return False  # surnames differ, beyond a typo ("Ducourneau" for Ducournau)
    return len(a) == 1 or a[0][0] == b[0][0]


def _rank(films: list[FilmRecord], year: int | None) -> FilmRecord:
    def key(f: FilmRecord) -> tuple[int, int, int]:
        return (abs((f.year or 0) - year) if year and f.year else 99, 0 if f.slug else 1, 0 if f.tmdb_id else 1)
    return sorted(films, key=key)[0]


def _title_matches(film: FilmRecord, wanted: set[str], titles: set[str] | None = None) -> bool:
    titles = titles if titles is not None else {film.label, *film.labels, *film.matched}
    return any(_squash(t) in wanted or _squash(t.split(":")[0]) in wanted for t in titles)


def pick_film(claim: Claim, candidates: list[FilmRecord], fuzzy: bool) -> FilmRecord | None:
    if not candidates:
        return None
    if claim.director:
        hints = split_people(claim.director)
        by_them = [f for f in candidates if any(same_person(h, d.name) for h in hints for d in f.directors)]
        return _rank(by_them, claim.year) if by_them else None
    wanted = {_squash(v) for v in wikidata.variants(claim.name)}
    if fuzzy:  # a prefix search: without a director, the title itself must be the one asked for
        candidates = [f for f in candidates if _title_matches(f, wanted)]
    # a work titled so beats one that only has it as an alias ("Heat" vs "The Heat")
    titled = [f for f in candidates if _title_matches(f, wanted, {f.label, *f.labels})]
    pool = titled or candidates
    if not pool:
        return None
    if claim.year:
        that_year = [f for f in pool if f.year and abs(f.year - claim.year) <= 1]
        return _rank(that_year, claim.year) if that_year else None
    if len(pool) == 1:
        return pool[0]
    if claim.published:  # critics mostly review what just came out
        recent = [f for f in pool if f.year and claim.published - 2 <= f.year <= claim.published]
        if len(recent) == 1:
            return recent[0]
        pool = recent or pool
    ranked = sorted(pool, key=lambda f: -f.sitelinks)  # else: the famous one, if one clearly is
    if ranked[0].sitelinks >= 10 and ranked[0].sitelinks >= 3 * max(ranked[1].sitelinks, 1):
        return ranked[0]
    return None


def pick_person(name: str, candidates: list[PersonRecord], fuzzy: bool) -> PersonRecord | None:
    if fuzzy:
        candidates = [p for p in candidates if _squash(p.name) == _squash(name)
                      or any(_squash(m) == _squash(name) for m in p.matched if m != name)]
    if not candidates:
        return None
    ranked = sorted(candidates, key=lambda p: -p.works)
    if len(ranked) == 1 or ranked[0].works >= 3 * max(ranked[1].works, 1):
        return ranked[0]
    return None


def resolve(claims: Iterable[Claim], query: Query = wikidata.sparql) -> list[Resolution]:
    results = [Resolution(c) for c in claims]
    films = [r for r in results if r.claim.about is About.FILM]
    people = [r for r in results if r.claim.about is About.DIRECTOR]

    if films:
        exact = wikidata.find_films(sorted({r.claim.name for r in films}), query)
        for r in films:
            r.candidates = list(exact[r.claim.name])
            r.film = pick_film(r.claim, exact[r.claim.name], fuzzy=False)
        # fuzzy search for titles exact lookup missed, or where it only found others' films
        missing = sorted({r.claim.name for r in films if not r.resolved and (not exact[r.claim.name] or r.claim.director)})
        if missing:
            found = wikidata.search_films(missing, query)
            for r in films:
                if not r.resolved and found.get(r.claim.name):
                    r.candidates = r.candidates + [f for f in found[r.claim.name] if f.qid not in
                                                   {c.qid for c in r.candidates}]
                    r.film = pick_film(r.claim, found[r.claim.name], fuzzy=True)

    if people:
        exact_people = wikidata.find_directors(sorted({r.claim.name for r in people}), query)
        for r in people:
            r.candidates = list(exact_people[r.claim.name])
            r.person = pick_person(r.claim.name, exact_people[r.claim.name], fuzzy=False)
        missing = sorted({r.claim.name for r in people if not r.resolved and not exact_people[r.claim.name]})
        if missing:
            found_people = wikidata.search_directors(missing, query)
            for r in people:
                if not r.resolved and r.claim.name in found_people:
                    r.candidates = list(found_people[r.claim.name])
                    r.person = pick_person(r.claim.name, found_people[r.claim.name], fuzzy=True)
    return results
