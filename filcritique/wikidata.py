"""Wikidata, through its SPARQL endpoint: films by title, directors by name, and the
Wikidata record (directors included) of the films Letterboxd shows.

One query looks up many titles at once (exact labels and aliases, in several spellings),
so a whole feed costs a few queries. Wikimedia asks clients to name themselves with a
way to contact the operator: set FILCRITIQUE_CONTACT (an email or a URL) to add it to
the User-Agent. Without it the client is "unidentified" and gets lower limits.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

import requests

from .models import Person

log = logging.getLogger(__name__)

ENDPOINT = "https://query.wikidata.org/sparql"
# occupations that make someone a director even when Wikidata lists none of their films:
# film director, director, filmmaker, documentary filmmaker
DIRECTOR_JOBS = "wd:Q2526255 wd:Q3455803 wd:Q1414443 wd:Q15978655"
LANGS = ("fr", "en", "mul")  # labels looked up; "mul" holds names written the same in every language
DISPLAY_LANGS = "fr,mul,en"
BATCH = 20  # claims per query
MIN_INTERVAL = 1.5  # seconds between two queries

Query = Callable[[str], list[dict[str, str]]]


class WikidataError(Exception):
    pass


def user_agent() -> str:
    contact = os.environ.get("FILCRITIQUE_CONTACT", "").strip()
    return f"FilCritique/0.2 ({contact or 'film critique aggregator'}) python-requests/{requests.__version__}"


_lock = threading.Lock()
_last = 0.0


QUICK_WAIT = 5  # seconds a page waits for its turn (a refresh may be asking)
QUICK_TIMEOUT = 15


def quick_sparql(query: str) -> list[dict[str, str]]:
    """For a page a visitor waits for: no queueing behind a refresh, no retries, a short timeout.
    Raises WikidataError at once when Wikidata is busy or slow; the page does without it."""
    return sparql(query, quick=True)


def sparql(query: str, quick: bool = False) -> list[dict[str, str]]:
    """Rows as {variable: value}. Queries run one at a time, spaced, retried on 429/503."""
    if not _lock.acquire(timeout=QUICK_WAIT if quick else -1):
        raise WikidataError("Wikidata is busy with a refresh")
    try:
        return _sparql(query, quick)
    finally:
        _lock.release()


def _sparql(query: str, quick: bool) -> list[dict[str, str]]:
    global _last
    attempts = 1 if quick else 4
    for attempt in range(attempts):
        wait = _last + MIN_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last = time.monotonic()
        last = attempt == attempts - 1
        try:
            r = requests.post(ENDPOINT, data={"query": query, "format": "json"},
                              headers={"User-Agent": user_agent(), "Accept": "application/sparql-results+json"},
                              timeout=QUICK_TIMEOUT if quick else 60)
        except requests.RequestException as e:  # a timeout: a heavy moment, like a 502
            if last:
                raise WikidataError(str(e)) from e
            log.warning("Wikidata did not answer (%s), waiting %d s", type(e).__name__, 10 * 2 ** attempt)
            time.sleep(10 * 2 ** attempt)
            continue
        if r.status_code in (429, 500, 502, 503, 504):
            if last:
                break
            try:
                delay = float(r.headers.get("Retry-After", "") or 5 * 2 ** attempt)
            except ValueError:  # Retry-After may also be an HTTP date
                delay = 5 * 2 ** attempt
            log.warning("Wikidata answered %s, waiting %.0f s", r.status_code, delay)
            time.sleep(min(delay, 120))
            continue
        if r.status_code != 200:
            raise WikidataError(f"HTTP {r.status_code}: {r.text[:200]}")
        try:
            return [{k: v["value"] for k, v in b.items()} for b in r.json()["results"]["bindings"]]
        except (ValueError, KeyError, TypeError, AttributeError) as e:  # an HTML error page, say
            raise WikidataError(f"unreadable answer: {e}") from e
    raise WikidataError("Wikidata keeps refusing (rate limit)")


def _qid(uri: str) -> str:
    return uri.rsplit("/", 1)[-1]


def _lit(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def fold(text: str) -> str:
    """For comparing names: no accents, case, punctuation or spacing differences."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def variants(name: str) -> list[str]:
    """Spellings to look up: Wikidata labels match exactly, case and apostrophes included."""
    name = " ".join(name.split())
    forms = [name]
    inner = re.search(r"\(([^)]+)\)", name)  # "Les Braves (Coward)": both titles
    if inner:
        forms += [re.sub(r"\s*\([^)]*\)\s*", " ", name).strip(), inner.group(1).strip()]
    for form in list(forms):  # "Avatar. La voie de l'eau", "Pacifiction - Tourment…": Wikidata writes " : "
        sub = re.sub(r"\s*(?:\.|\s[-–])\s+(?=\w)", " : ", form, count=1)
        if sub != form:
            forms.append(sub)
    for form in list(forms):  # French puts a space before a colon, English does not
        if " : " in form:
            forms.append(form.replace(" : ", ": "))
        elif re.search(r"\w: ", form):
            forms.append(re.sub(r"(\w): ", r"\1 : ", form))
    for form in list(forms):  # French often drops the accent on capitals: "A son image" = "À son image"
        accented = re.sub(r"^A ", "À ", re.sub(r"^E(?=[tcmlpv])", "É", form))
        if accented != form:
            forms.append(accented)
    out: list[str] = []
    spellings = [g for f in forms for g in (f, f.replace("’", "'"), f.replace("'", "’"))]
    for case in (lambda f: f, lambda f: f[:1].upper() + f[1:], lambda f: f[:1].upper() + f[1:].lower(), title_case,
                 str.title):
        for f in spellings:  # every form as written first, then the case variants
            v = case(f)
            if v and v not in out:
                out.append(v)
    return out[:24]


def search_forms(name: str) -> list[str]:
    """What to give Wikidata's (case-insensitive) search: the forms, not the case variants."""
    seen: list[str] = []
    for v in variants(name):
        if v.lower() not in [s.lower() for s in seen]:
            seen.append(v)
    seen = seen[:4]
    main = re.split(r"\s*(?:\.|:|\s[-–])\s+", name)[0].strip()  # "Pacifiction" of "Pacifiction - Tourment…":
    if main != name and len(main) > 2:  # only trusted with a matching director (resolve.py)
        seen.append(main)
    return seen


_SMALL_WORDS = {"a", "an", "and", "at", "by", "for", "in", "of", "on", "or", "the", "to", "with",
                "à", "au", "aux", "de", "des", "du", "en", "et", "la", "le", "les", "l", "d", "un", "une", "sur"}


def title_case(text: str) -> str:
    """"Down By Law" → "Down by Law": capitals except on small words (not the first)."""
    words = text.split(" ")
    return " ".join(w.lower() if i and w.lower() in _SMALL_WORDS else w[:1].upper() + w[1:].lower()
                    for i, w in enumerate(words))


@dataclass
class FilmRecord:
    qid: str
    label: str
    year: int | None = None
    slug: str = ""  # Letterboxd
    tmdb_id: int | None = None
    directors: list[Person] = field(default_factory=list)
    matched: set[str] = field(default_factory=set)  # the looked-up spellings that found it
    sitelinks: int = 0  # Wikipedia articles about it: how well known it is
    labels: set[str] = field(default_factory=set)  # its titles (fr, mul, en), aliases aside


@dataclass
class PersonRecord:
    qid: str
    name: str
    works: int  # works they directed
    matched: set[str] = field(default_factory=set)


_FILM_FIELDS = """
  OPTIONAL { ?film wdt:P6127 ?lb }
  OPTIONAL { ?film wdt:P4947 ?tmdb }
  OPTIONAL { ?film wdt:P577 ?date }
  OPTIONAL { ?film wikibase:sitelinks ?links }
  OPTIONAL { ?film wdt:P57 ?dir . OPTIONAL { ?dir rdfs:label ?dirLabel FILTER(LANG(?dirLabel) IN ("fr", "mul", "en")) } }
  OPTIONAL { ?film rdfs:label ?filmLabel FILTER(LANG(?filmLabel) IN ("fr", "mul", "en")) }
"""


def _films_from_rows(rows: Iterable[dict[str, str]]) -> dict[str, FilmRecord]:
    films: dict[str, FilmRecord] = {}
    labels: dict[str, dict[str, str]] = {}
    dir_labels: dict[str, dict[str, str]] = {}
    for row in rows:
        qid = _qid(row["film"])
        film = films.setdefault(qid, FilmRecord(qid, ""))
        if "label" in row:
            film.matched.add(row["label"])
        if row.get("lb"):
            film.slug = film.slug or row["lb"]
        if row.get("tmdb", "").isdigit():
            film.tmdb_id = film.tmdb_id or int(row["tmdb"])
        if row.get("date", "")[:4].isdigit():
            year = int(row["date"][:4])
            film.year = min(film.year, year) if film.year else year  # first release
        if row.get("links", "").isdigit():
            film.sitelinks = int(row["links"])
        if row.get("filmLabel"):
            labels.setdefault(qid, {})[row.get("filmLang", "")] = row["filmLabel"]
            film.labels.add(row["filmLabel"])
        if row.get("dir"):
            dqid = _qid(row["dir"])
            if row.get("dirLabel"):
                dir_labels.setdefault(dqid, {})[row.get("dirLang", "")] = row["dirLabel"]
            if dqid not in [d.qid for d in film.directors]:
                film.directors.append(Person(dqid, dqid))
    for qid, film in films.items():
        film.label = _best(labels.get(qid, {})) or next(iter(film.matched), qid)
        film.directors = [Person(d.qid, _best(dir_labels.get(d.qid, {})) or d.qid) for d in film.directors]
    return films


def _best(by_lang: dict[str, str]) -> str:
    for lang in DISPLAY_LANGS.split(","):
        if by_lang.get(lang):
            return by_lang[lang]
    return next(iter(by_lang.values()), "")


def _lang_fields(var: str) -> str:
    return f"BIND(LANG(?{var}Label) AS ?{var}Lang)"


def find_films(titles: list[str], query: Query = sparql) -> dict[str, list[FilmRecord]]:
    """Works that have a director, by exact title (label or alias, any listed language)."""
    result: dict[str, list[FilmRecord]] = {t: [] for t in titles}
    for start in range(0, len(titles), BATCH):
        chunk = titles[start:start + BATCH]
        spellings = {v: t for t in chunk for v in variants(t)}
        values = " ".join(f"{_lit(v)}@{lang}" for v in spellings for lang in LANGS)
        rows = query(f"""SELECT ?film ?label ?lb ?tmdb ?date ?links ?dir ?dirLabel ?dirLang ?filmLabel ?filmLang WHERE {{
  VALUES ?label {{ {values} }}
  ?film rdfs:label|skos:altLabel ?label .
  ?film wdt:P57 [] .
  {_FILM_FIELDS}
  {_lang_fields("dir")} {_lang_fields("film")}
}}""")
        for film in _films_from_rows(rows).values():
            for spelling in film.matched:
                title = spellings.get(spelling)
                if title is not None and film not in result[title]:
                    result[title].append(film)
    return result


def films_by_ids(slugs: Iterable[str] = (), tmdb_ids: Iterable[int] = (), qids: Iterable[str] = (),
                 query: Query = sparql) -> list[FilmRecord]:
    """Wikidata records of films known by Letterboxd slug, TMDB id or Wikidata id."""
    by_key: dict[str, list[str]] = {"lb": list(slugs), "tmdb": [str(t) for t in tmdb_ids], "qid": list(qids)}
    films: dict[str, FilmRecord] = {}
    for key, triple in (("lb", "?film wdt:P6127 ?key ."), ("tmdb", "?film wdt:P4947 ?key ."),
                        ("qid", "BIND(?key AS ?film)")):
        values = by_key[key]
        for start in range(0, len(values), 80):
            chunk = values[start:start + 80]
            if key == "qid":
                vals = " ".join(f"wd:{q}" for q in chunk if re.fullmatch(r"Q\d+", q))
            else:
                vals = " ".join(_lit(v) for v in chunk)
            if not vals:
                continue
            rows = query(f"""SELECT ?film ?lb ?tmdb ?date ?links ?dir ?dirLabel ?dirLang ?filmLabel ?filmLang WHERE {{
  VALUES ?key {{ {vals} }}
  {triple}
  {_FILM_FIELDS}
  {_lang_fields("dir")} {_lang_fields("film")}
}}""")
            films.update(_films_from_rows(rows))
    return list(films.values())


def find_directors(names: list[str], query: Query = sparql) -> dict[str, list[PersonRecord]]:
    """People who directed at least one work, by exact name (label or alias)."""
    result: dict[str, list[PersonRecord]] = {n: [] for n in names}
    for start in range(0, len(names), BATCH):
        chunk = names[start:start + BATCH]
        spellings = {v: n for n in chunk for v in variants(n)}
        values = " ".join(f"{_lit(v)}@{lang}" for v in spellings for lang in LANGS)
        rows = query(f"""SELECT ?p ?label ?pLabel (COUNT(DISTINCT ?work) AS ?works) WHERE {{
  VALUES ?label {{ {values} }}
  ?p rdfs:label|skos:altLabel ?label ; wdt:P31 wd:Q5 .
  {{ ?work wdt:P57 ?p . }} UNION {{ ?p wdt:P106 ?job . VALUES ?job {{ {DIRECTOR_JOBS} }} }}
  OPTIONAL {{ ?p rdfs:label ?pLabel FILTER(LANG(?pLabel) = "mul") }}
}} GROUP BY ?p ?label ?pLabel""")
        people: dict[str, PersonRecord] = {}
        for row in rows:
            qid = _qid(row["p"])
            person = people.setdefault(qid, PersonRecord(qid, row.get("pLabel") or row["label"], int(row["works"])))
            person.matched.add(row["label"])
        for person in people.values():
            for spelling in person.matched:
                name = spellings.get(spelling)
                if name is not None and person not in result[name]:
                    result[name].append(person)
    return result


# Second pass, for what the exact lookup missed: Wikidata's own search (accents, case,
# hyphens: "Hong Sangsoo" finds Hong Sang-soo). It is prefix-based and looser, so the
# caller checks what it returns (resolve.py).

SEARCH_BATCH = 6


def _search_clause(lang: str = "fr") -> str:
    return f"""SERVICE wikibase:mwapi {{ bd:serviceParam wikibase:api "EntitySearch"; wikibase:endpoint "www.wikidata.org";
      mwapi:search ?label; mwapi:language "{lang}"; mwapi:limit 20 . ?film wikibase:apiOutputItem mwapi:item . }}"""


def search_films(titles: list[str], query: Query = sparql) -> dict[str, list[FilmRecord]]:
    result: dict[str, list[FilmRecord]] = {t: [] for t in titles}
    forms = [(form, t) for t in titles for form in search_forms(t)]
    for start in range(0, len(forms), SEARCH_BATCH):
        chunk = dict(forms[start:start + SEARCH_BATCH])
        values = " ".join(_lit(f) for f in chunk)
        rows = query(f"""SELECT ?film ?label ?lb ?tmdb ?date ?links ?dir ?dirLabel ?dirLang ?filmLabel ?filmLang WHERE {{
  VALUES ?label {{ {values} }}
  {_search_clause()}
  ?film wdt:P57 [] .
  {_FILM_FIELDS}
  {_lang_fields("dir")} {_lang_fields("film")}
}}""")
        for film in _films_from_rows(rows).values():
            for form in film.matched:
                title = chunk.get(form)
                if title is not None and film.qid not in [f.qid for f in result[title]]:
                    result[title].append(film)
    return result


def search_directors(names: list[str], query: Query = sparql) -> dict[str, list[PersonRecord]]:
    result: dict[str, list[PersonRecord]] = {n: [] for n in names}
    for start in range(0, len(names), SEARCH_BATCH):
        chunk = names[start:start + SEARCH_BATCH]
        values = " ".join(_lit(n) for n in chunk)
        rows = query(f"""SELECT ?label ?film ?pLabel (COUNT(DISTINCT ?work) AS ?works) WHERE {{
  VALUES ?label {{ {values} }}
  {_search_clause()}
  ?film wdt:P31 wd:Q5 .
  {{ ?work wdt:P57 ?film . }} UNION {{ ?film wdt:P106 ?job . VALUES ?job {{ {DIRECTOR_JOBS} }} }}
  OPTIONAL {{ ?film rdfs:label ?pLabel FILTER(LANG(?pLabel) IN ("mul", "fr", "en")) }}
}} GROUP BY ?label ?film ?pLabel""")
        for row in rows:
            name = row["label"]
            qid = _qid(row["film"])
            if name in result and qid not in [p.qid for p in result[name]]:
                result[name].append(PersonRecord(qid, row.get("pLabel") or name, int(row["works"]), {name}))
    return result


def people_by_qids(qids: Iterable[str], query: Query = sparql) -> list[PersonRecord]:
    vals = " ".join(f"wd:{q}" for q in qids if re.fullmatch(r"Q\d+", q))
    if not vals:
        return []
    rows = query(f"""SELECT ?p ?pLabel WHERE {{
  VALUES ?p {{ {vals} }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "{DISPLAY_LANGS}". }}
}}""")
    return [PersonRecord(_qid(r["p"]), r.get("pLabel", _qid(r["p"])), 0) for r in rows]
