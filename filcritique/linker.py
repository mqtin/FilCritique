"""Link critiques to films and directors, from their metadata, through Wikidata.

    metadata ──extract──▶ claims ──resolve (Wikidata, cached)──▶ film / director links

Also identifies the films Letterboxd shows (slug, TMDB id) with their Wikidata
record, which gives their directors: that is how a critique about a director reaches
every one of their films.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from . import extract, resolve, wikidata
from .db import Store
from .models import About, Claim, Critique, Film, Person, Source
from .wikidata import FilmRecord, PersonRecord, Query

log = logging.getLogger(__name__)


@dataclass
class LinkReport:
    critiques: int = 0
    skipped: int = 0
    linked: int = 0  # critiques with at least one link
    looked_up: int = 0  # claims sent to Wikidata
    unresolved: list[tuple[Critique, list[Claim]]] = field(default_factory=list)
    error: str = ""


def film_from_record(record: FilmRecord, **extra: object) -> Film:
    film = Film(record.qid, record.label, record.year, record.slug, record.tmdb_id, "", list(record.directors))
    for key, value in extra.items():
        if value:
            setattr(film, key, value)
    return film


def _describe(candidate: FilmRecord | PersonRecord) -> tuple[str, str]:
    if isinstance(candidate, FilmRecord):
        by = ", ".join(d.name for d in candidate.directors)
        extra = ", ".join(x for x in (str(candidate.year or ""), by) if x)
        return candidate.qid, f"{candidate.label} ({extra})" if extra else candidate.label
    return candidate.qid, f"{candidate.name} ({candidate.works} directed)"


def source_for(critique: Critique, sources: dict[str, Source]) -> Source:
    """Manually added critiques may name a source that is not in sources.toml."""
    return sources.get(critique.source) or Source(critique.source, critique.kind, "")


CHUNK = 100  # claims resolved, then saved, at a time


def link(store: Store, sources: Iterable[Source], critiques: Iterable[Critique],
         query: Query = wikidata.sparql) -> LinkReport:
    by_name = {s.name: s for s in sources}
    report = LinkReport()
    pending: list[tuple[Critique, list[Claim]]] = []
    for critique in critiques:
        report.critiques += 1
        source = source_for(critique, by_name)
        if extract.skipped(critique, source):
            store.ignore(critique.url, "not about cinema (the source's skip rules)")
            store.set_claims(critique.url, [])
            report.skipped += 1
            continue
        pending.append((critique, extract.claims(critique, source)))
    store.commit()  # before asking Wikidata: the write lock is never held over the network

    todo = list({resolve_key(c): c for _, cl in pending for c in cl if store.cached_claim(c) is None}.values())
    for start in range(0, len(todo), CHUNK):  # answers are kept chunk by chunk: an error loses one chunk
        try:
            results = resolve.resolve(todo[start:start + CHUNK], query)
        except wikidata.WikidataError as e:  # leave them unprocessed: the next refresh tries again
            log.warning("Wikidata: %s", e)
            report.error = str(e)
            store.commit()
            return report
        report.looked_up += len(results)
        for r in results:
            if r.film:
                store.upsert_film(film_from_record(r.film), keep_title=True)
                store.cache_claim(r.claim, film_id=r.film.qid)
            elif r.person:
                store.upsert_person(Person(r.person.qid, r.person.name))
                store.cache_claim(r.claim, person_qid=r.person.qid)
            else:
                store.cache_claim(r.claim, candidates=[_describe(c) for c in r.candidates[:6]])
        store.commit()

    for critique, claims in pending:
        store.drop_auto_links(critique.url)
        claims = _settle_either(store, claims)
        store.set_claims(critique.url, claims)
        linked = False
        for claim in claims:
            row = store.cached_claim(claim)
            if row is None:
                continue
            if row["film_id"]:
                store.link_film(critique.url, row["film_id"], "auto")
                linked = True
            elif row["person_qid"]:
                store.link_person(critique.url, row["person_qid"], "auto")
                linked = True
        if linked:
            report.linked += 1
        else:
            report.unresolved.append((critique, claims))
    store.commit()
    return report


def _settle_either(store: Store, claims: list[Claim]) -> list[Claim]:
    """Of a film/director pair for one name ("Uncut Gems feat. …", "Sam Raimi feat. …"), keep what
    Wikidata found; when it found neither, keep both for the curation queue."""
    def found(c: Claim) -> bool:
        row = store.cached_claim(c)
        return bool(row and (row["film_id"] or row["person_qid"]))
    names_found = {c.name.lower() for c in claims if c.either and found(c)}
    return [c for c in claims if not c.either or c.name.lower() not in names_found or found(c)]


def resolve_key(claim: Claim) -> tuple[str, str, str, int | None, int | None]:
    return claim.about.value, claim.name.lower(), claim.director.lower(), claim.year, claim.published


def identify_films(store: Store, films: list[Film], query: Query = wikidata.sparql) -> list[Film]:
    """Letterboxd films (``lb:<slug>``) → stored films, with their Wikidata id and directors
    when Wikidata knows them. Asks Wikidata only about films not checked this week."""
    ask: list[Film] = []
    for film in films:
        known = store.film_by_slug(film.slug) or (store.film_by_tmdb(film.tmdb_id) if film.tmdb_id else None)
        if known and known.qid:
            store.upsert_film(Film(known.id, known.title, film.year, film.slug, film.tmdb_id, film.poster),
                              keep_title=True)
        else:
            store.upsert_film(film)
            if store.needs_check(film.id):
                ask.append(film)
    store.commit()  # before asking Wikidata: the write lock is never held over the network
    if ask:
        try:
            records = wikidata.films_by_ids(slugs=[f.slug for f in ask],
                                            tmdb_ids=[f.tmdb_id for f in ask if f.tmdb_id], query=query)
        except wikidata.WikidataError as e:  # not marked checked: asked again next time
            log.warning("Wikidata: %s", e)
            ask = []
            records = []
        by_slug = {r.slug: r for r in records if r.slug}
        by_tmdb = {r.tmdb_id: r for r in records if r.tmdb_id}
        for film in ask:
            record = by_slug.get(film.slug) or (by_tmdb.get(film.tmdb_id) if film.tmdb_id else None)
            if record:  # keeps Wikidata's (French) title, takes Letterboxd's slug and poster
                store.upsert_film(film_from_record(record, slug=film.slug, poster=film.poster, tmdb_id=film.tmdb_id),
                                  keep_title=True)
                store.merge_film(film.id, record.qid)
            else:
                store.mark_checked(film.id)
    store.commit()
    return [store.film_by_slug(f.slug) or f for f in films]


# what a person types in the curation page

_LB_FILM = re.compile(r"letterboxd\.com/(?:[^/]+/)?film/([^/?#]+)")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_QID = re.compile(r"(Q\d+)")


class BadReference(ValueError):
    """What a person typed names no film or director."""


def _wikidata_id(ref: str) -> str | None:
    """"Q123", or a Wikidata address holding it."""
    m = _QID.search(ref) if ("wikidata" in ref or re.fullmatch(r"Q\d+", ref)) else None
    return m.group(1) if m else None


def film_for_reference(store: Store, ref: str, query: Query = wikidata.sparql) -> Film:
    """A Letterboxd film address or slug, a Wikidata id or address, or a known film id → a stored film."""
    ref = ref.strip()
    if ref.startswith("lb:"):
        ref = ref[3:]
    qid = _wikidata_id(ref)
    if qid:
        known = store.film(qid)
        if known:
            return known
        records = wikidata.films_by_ids(qids=[qid], query=query)
        if not records:
            raise BadReference(f"{qid} is not a film with a director on Wikidata")
        store.upsert_film(film_from_record(records[0]), keep_title=True)
        return store.film(records[0].qid) or film_from_record(records[0])
    m = _LB_FILM.search(ref)
    slug = (m.group(1) if m else ref.strip("/")).lower()
    if not _SLUG.match(slug):
        raise BadReference(f"not a Letterboxd film address, slug or Wikidata id: {ref}")
    known = store.film_by_slug(slug)
    if known and known.qid:
        return known
    film = Film(f"lb:{slug}", slug, slug=slug)  # title filled in when Letterboxd or Wikidata names it
    return identify_films(store, [film], query)[0]


def person_for_reference(store: Store, ref: str, query: Query = wikidata.sparql) -> Person:
    """A Wikidata id or address, or a director's name → a stored person."""
    ref = ref.strip()
    qid = _wikidata_id(ref)
    if qid:
        known = store.person(qid)
        if known:
            return known
        people = wikidata.people_by_qids([qid], query)
        if not people:
            raise BadReference(f"{qid} not found on Wikidata")
        person = Person(people[0].qid, people[0].name)
    else:
        result = resolve.resolve([Claim(About.DIRECTOR, ref)], query)[0]
        if not result.person:
            options = "; ".join(f"{c.qid} {getattr(c, 'name', '')}" for c in result.candidates[:5])
            raise BadReference(f"no single director called {ref!r} on Wikidata"
                                 + (f": give the Wikidata id of one of {options}" if options else ""))
        person = Person(result.person.qid, result.person.name)
    store.upsert_person(person)
    return person
