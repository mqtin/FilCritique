"""SQLite store: films, directors, critiques, and two kinds of links.

- ``film_links``: the critique is about this work.
- ``person_links``: the critique is about this director (so it shows on all their films).

A link's method: ``manual`` (a person said so), ``auto`` (from the metadata, via
Wikidata) or ``rejected`` (a person removed it; automatic linking won't bring it back).
``claim_cache`` remembers what Wikidata answered for each claim, so a refresh only asks
about new ones (and retries the unanswered ones after a week).
"""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections.abc import Collection, Iterable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import About, Claim, Critique, Film, Kind, Person

SCHEMA_VERSION = "2"
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS films (
    id TEXT PRIMARY KEY,            -- Wikidata id, or lb:<slug>
    title TEXT NOT NULL,
    year INTEGER,
    slug TEXT NOT NULL DEFAULT '',  -- Letterboxd
    tmdb_id INTEGER,
    poster TEXT NOT NULL DEFAULT '',
    checked TEXT NOT NULL DEFAULT '',  -- when Wikidata was last asked about it (lb: films)
    poster_checked TEXT NOT NULL DEFAULT ''  -- when Letterboxd's film page was read for its poster
);
CREATE INDEX IF NOT EXISTS films_by_slug ON films(slug);
CREATE INDEX IF NOT EXISTS films_by_tmdb ON films(tmdb_id);
CREATE TABLE IF NOT EXISTS people (qid TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS film_directors (
    film_id TEXT NOT NULL REFERENCES films(id) ON DELETE CASCADE,
    person_qid TEXT NOT NULL REFERENCES people(qid),
    PRIMARY KEY (film_id, person_qid)
);
CREATE INDEX IF NOT EXISTS directors_by_person ON film_directors(person_qid);
CREATE TABLE IF NOT EXISTS critiques (
    url TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    published TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    categories TEXT NOT NULL DEFAULT '[]',
    claims TEXT NOT NULL DEFAULT '[]',     -- what the metadata says it is about
    processed INTEGER NOT NULL DEFAULT 0,  -- claims extracted and looked up
    ignored TEXT NOT NULL DEFAULT '',      -- why it is not a critique ('' = it is one)
    complete INTEGER NOT NULL DEFAULT 0    -- a person said its links are all there
);
CREATE TABLE IF NOT EXISTS film_links (
    critique_url TEXT NOT NULL REFERENCES critiques(url) ON DELETE CASCADE,
    film_id TEXT NOT NULL REFERENCES films(id) ON DELETE CASCADE,
    method TEXT NOT NULL CHECK (method IN ('manual', 'auto', 'rejected')),
    PRIMARY KEY (critique_url, film_id)
);
CREATE INDEX IF NOT EXISTS film_links_by_film ON film_links(film_id);
CREATE TABLE IF NOT EXISTS person_links (
    critique_url TEXT NOT NULL REFERENCES critiques(url) ON DELETE CASCADE,
    person_qid TEXT NOT NULL REFERENCES people(qid),
    method TEXT NOT NULL CHECK (method IN ('manual', 'auto', 'rejected')),
    PRIMARY KEY (critique_url, person_qid)
);
CREATE INDEX IF NOT EXISTS person_links_by_person ON person_links(person_qid);
CREATE TABLE IF NOT EXISTS claim_cache (
    key TEXT PRIMARY KEY,
    film_id TEXT NOT NULL DEFAULT '',
    person_qid TEXT NOT NULL DEFAULT '',
    candidates TEXT NOT NULL DEFAULT '[]',  -- [[id, label], ...] when no decision was made
    checked TEXT NOT NULL
);
"""

SHOWN = "('manual', 'auto')"
RECHECK_AFTER = timedelta(days=7)
POSTER_RECHECK = timedelta(days=30)


def fold(text: str) -> str:
    """For matching a search: no case, no accents, words separated by single spaces
    ("L’Été  meurtrier" -> "l ete meurtrier")."""
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return " ".join(re.split(r"[\W_]+", text.casefold())).strip()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def not_from(hidden: Collection[str], alias: str = "c") -> tuple[str, list[str]]:
    """SQL condition (with its parameters) leaving out the critiques of the sources a visitor unticked."""
    if not hidden:
        return "", []
    return f" AND {alias}.source NOT IN ({', '.join('?' * len(hidden))})", list(hidden)


def claim_key(claim: Claim) -> str:
    return json.dumps([claim.about.value, claim.name.lower(), claim.director.lower(), claim.year, claim.published],
                      ensure_ascii=False)


def claims_to_json(claims: list[Claim]) -> str:
    return json.dumps([[c.about.value, c.name, c.director, c.year, c.published] for c in claims], ensure_ascii=False)


def claims_from_json(text: str) -> list[Claim]:
    return [Claim(About(a), n, d, y, p) for a, n, d, y, p in json.loads(text)]


class Store:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        if str(path) != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")  # pages keep reading while a refresh writes
        self._upgrade()

    def _upgrade(self) -> None:
        tables = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        version = None
        if "meta" in tables:
            row = self.conn.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()
            version = row[0] if row else None
        if tables and version != SCHEMA_VERSION:
            # version 1 (slug-keyed films, one link table) only ever held test data: start over
            self.conn.execute("PRAGMA foreign_keys = OFF")
            for table in tables - {"sqlite_sequence"}:
                self.conn.execute(f'DROP TABLE "{table}"')
            self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        columns = {r[1] for r in self.conn.execute("PRAGMA table_info(critiques)")}
        if "complete" not in columns:  # added after version 2: keep the data
            self.conn.execute("ALTER TABLE critiques ADD COLUMN complete INTEGER NOT NULL DEFAULT 0")
        if "poster_checked" not in {r[1] for r in self.conn.execute("PRAGMA table_info(films)")}:
            self.conn.execute("ALTER TABLE films ADD COLUMN poster_checked TEXT NOT NULL DEFAULT ''")
        if version != SCHEMA_VERSION:  # only then: opening a store must not need the write lock
            self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema', ?)", (SCHEMA_VERSION,))
        self.conn.commit()

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()

    def commit(self) -> None:
        self.conn.commit()

    # films and people

    def _film(self, row: sqlite3.Row) -> Film:
        directors = [Person(r["qid"], r["name"]) for r in self.conn.execute(
            """SELECT p.qid, p.name FROM film_directors fd JOIN people p ON p.qid = fd.person_qid
               WHERE fd.film_id = ? ORDER BY p.name""", (row["id"],))]
        return Film(row["id"], row["title"], row["year"], row["slug"], row["tmdb_id"], row["poster"], directors)

    def film(self, film_id: str) -> Film | None:
        row = self.conn.execute("SELECT * FROM films WHERE id = ?", (film_id,)).fetchone()
        return self._film(row) if row else None

    def film_by_slug(self, slug: str) -> Film | None:
        row = self.conn.execute(  # the Wikidata record first
            "SELECT * FROM films WHERE slug = ? ORDER BY id LIKE 'lb:%'", (slug,)).fetchone()
        return self._film(row) if row else None

    def film_by_tmdb(self, tmdb_id: int) -> Film | None:
        row = self.conn.execute(
            "SELECT * FROM films WHERE tmdb_id = ? ORDER BY id LIKE 'lb:%'", (tmdb_id,)).fetchone()
        return self._film(row) if row else None

    def upsert_film(self, film: Film, keep_title: bool = False) -> None:
        """Insert, or fill in what an earlier, sparser record lacked. Directors are replaced
        when the new record has some. ``keep_title``: an existing title wins."""
        self.conn.execute(
            """INSERT INTO films (id, title, year, slug, tmdb_id, poster) VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 title = CASE WHEN ? OR excluded.title = excluded.slug THEN films.title ELSE excluded.title END,
                 year = COALESCE(excluded.year, films.year),
                 slug = CASE WHEN excluded.slug != '' THEN excluded.slug ELSE films.slug END,
                 tmdb_id = COALESCE(excluded.tmdb_id, films.tmdb_id),
                 poster = CASE WHEN excluded.poster != '' THEN excluded.poster ELSE films.poster END""",
            (film.id, film.title, film.year, film.slug, film.tmdb_id, film.poster, keep_title),
        )
        if film.directors:
            for person in film.directors:
                self.upsert_person(person)
            self.conn.execute("DELETE FROM film_directors WHERE film_id = ?", (film.id,))
            self.conn.executemany("INSERT INTO film_directors (film_id, person_qid) VALUES (?, ?)",
                                  [(film.id, p.qid) for p in film.directors])
        if not film.id.startswith("lb:") and film.slug:
            self.merge_film(f"lb:{film.slug}", film.id)

    def set_poster(self, slug: str, url: str) -> None:
        """What the film's Letterboxd page showed (maybe nothing): not asked again for a month."""
        self.conn.execute("""UPDATE films SET poster = CASE WHEN ? != '' THEN ? ELSE poster END, poster_checked = ?
                             WHERE slug = ?""", (url, url, now(), slug))

    def posters_wanted(self, slugs: Iterable[str] | None = None, limit: int = 1000) -> list[str]:
        """Slugs of films with no poster whose page was not read this month (among ``slugs``)."""
        since = (datetime.now(timezone.utc) - POSTER_RECHECK).isoformat(timespec="seconds")
        query = "SELECT DISTINCT slug FROM films WHERE slug != '' AND poster = '' AND poster_checked < ?"
        if slugs is None:
            return [r[0] for r in self.conn.execute(query + " LIMIT ?", (since, limit))]
        wanted = list(dict.fromkeys(slugs))
        found = set()
        for i in range(0, len(wanted), 500):
            part = wanted[i:i + 500]
            found |= {r[0] for r in self.conn.execute(f"{query} AND slug IN ({','.join('?' * len(part))})",
                                                      (since, *part))}
        return [s for s in wanted if s in found][:limit]

    def merge_film(self, old_id: str, new_id: str) -> None:
        """A Letterboxd-only film turned out to be this Wikidata film: move its links and poster."""
        old = self.conn.execute("SELECT * FROM films WHERE id = ?", (old_id,)).fetchone()
        if old is None or old_id == new_id:
            return
        self.conn.execute("UPDATE films SET poster = ? WHERE id = ? AND poster = ''", (old["poster"], new_id))
        self.conn.execute(
            """INSERT OR IGNORE INTO film_links (critique_url, film_id, method)
               SELECT critique_url, ?, method FROM film_links WHERE film_id = ?""", (new_id, old_id))
        self.conn.execute("DELETE FROM films WHERE id = ?", (old_id,))

    def mark_checked(self, film_id: str) -> None:
        self.conn.execute("UPDATE films SET checked = ? WHERE id = ?", (now(), film_id))

    def needs_check(self, film_id: str) -> bool:
        row = self.conn.execute("SELECT checked FROM films WHERE id = ?", (film_id,)).fetchone()
        return row is None or not row["checked"] or \
            datetime.fromisoformat(row["checked"]) < datetime.now(timezone.utc) - RECHECK_AFTER

    def upsert_person(self, person: Person) -> None:
        self.conn.execute(
            """INSERT INTO people (qid, name) VALUES (?, ?)
               ON CONFLICT(qid) DO UPDATE SET name = CASE WHEN excluded.name != excluded.qid
                 THEN excluded.name ELSE people.name END""", (person.qid, person.name))

    def person(self, qid: str) -> Person | None:
        row = self.conn.execute("SELECT * FROM people WHERE qid = ?", (qid,)).fetchone()
        return Person(row["qid"], row["name"]) if row else None

    def films_by(self, qid: str) -> list[Film]:
        rows = self.conn.execute(
            """SELECT f.* FROM film_directors fd JOIN films f ON f.id = fd.film_id
               WHERE fd.person_qid = ? ORDER BY f.year""", (qid,))
        return [self._film(r) for r in rows]

    # search: only what has critiques to show

    def search_films(self, query: str, limit: int = 30, hidden: Collection[str] = ()) -> list[Film]:
        """Films with critiques (about them or their director) whose title or Letterboxd slug
        holds the query, accents and case aside: exact titles first, then titles that start
        with it, then those with a word that does, then the rest."""
        q = fold(query)
        if not q:
            return []
        cond, params = not_from(hidden)
        rows = self.conn.execute(
            f"""SELECT f.id, f.title, f.slug, f.year FROM films f WHERE f.id IN (
                  SELECT l.film_id FROM film_links l JOIN critiques c ON c.url = l.critique_url
                  WHERE l.method IN {SHOWN} AND c.ignored = ''{cond}
                  UNION
                  SELECT fd.film_id FROM film_directors fd
                  JOIN person_links l ON l.person_qid = fd.person_qid JOIN critiques c ON c.url = l.critique_url
                  WHERE l.method IN {SHOWN} AND c.ignored = ''{cond})""", params * 2).fetchall()
        found: list[tuple[int, str, int, str]] = []
        seen: set[str] = set()
        for r in sorted(rows, key=lambda r: r["id"].startswith("lb:")):  # the Wikidata record first
            names = [fold(r["title"]), fold(r["slug"])]
            hits = [n for n in names if q in n]
            if not hits or (r["slug"] and r["slug"] in seen):
                continue
            seen.add(r["slug"])
            title = names[0]  # the slug counts for an exact match only: "latalante" does not start with "la"
            rank = 0 if q in names else 1 if title.startswith(q) else 2 if f" {q}" in f" {title}" else 3
            found.append((rank, names[0], -(r["year"] or 0), r["id"]))
        return [f for _, _, _, film_id in sorted(found)[:limit] if (f := self.film(film_id))]

    def search_people(self, query: str, limit: int = 10, hidden: Collection[str] = ()) -> list[Person]:
        """Directors with a page (critiques about them, or about one of their films) whose name
        holds the query: those with a word starting with it first ("lee" finds Lee Chang-dong
        before Ashley)."""
        q = fold(query)
        if not q:
            return []
        cond, params = not_from(hidden)
        rows = self.conn.execute(
            f"""SELECT p.qid, p.name FROM people p WHERE p.qid IN (
                  SELECT l.person_qid FROM person_links l JOIN critiques c ON c.url = l.critique_url
                  WHERE l.method IN {SHOWN} AND c.ignored = ''{cond}
                  UNION
                  SELECT fd.person_qid FROM film_directors fd
                  JOIN film_links l ON l.film_id = fd.film_id JOIN critiques c ON c.url = l.critique_url
                  WHERE l.method IN {SHOWN} AND c.ignored = ''{cond})""", params * 2).fetchall()
        hits = sorted((f" {q}" not in f" {fold(r['name'])}", fold(r["name"]), r["qid"], r["name"])
                      for r in rows if q in fold(r["name"]))
        return [Person(qid, name) for _, _, qid, name in hits[:limit]]

    # critiques

    @staticmethod
    def _critique(row: sqlite3.Row) -> Critique:
        return Critique(row["url"], row["source"], Kind(row["kind"]), row["title"], row["published"],
                        row["summary"], json.loads(row["categories"]))

    def add_critique(self, c: Critique) -> bool:
        """True if it is new. A known critique keeps its links; changed metadata is processed again."""
        old = self.conn.execute("SELECT title, summary, categories, published FROM critiques WHERE url = ?",
                                (c.url,)).fetchone()
        categories = json.dumps(c.categories, ensure_ascii=False)
        if old is None:
            self.conn.execute(
                """INSERT INTO critiques (url, source, kind, title, published, summary, categories)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (c.url, c.source, c.kind.value, c.title, c.published, c.summary, categories))
            return True
        # a poorer listing (YouTube's channel list: titles only) never erases what is known
        summary = c.summary or old["summary"]
        published = c.published or old["published"]
        changed = (old["title"], old["summary"], old["categories"], old["published"]) != \
            (c.title, summary, categories, published)  # the year helps choose a film: extract again
        self.conn.execute(
            """UPDATE critiques SET title = ?, summary = ?, categories = ?, published = ?,
                 processed = CASE WHEN ? THEN 0 ELSE processed END
               WHERE url = ?""",
            (c.title, summary, categories, published, changed, c.url))
        return False

    def critique(self, url: str) -> Critique | None:
        row = self.conn.execute("SELECT * FROM critiques WHERE url = ?", (url,)).fetchone()
        return self._critique(row) if row else None

    def critiques(self, unprocessed_only: bool = False, source: str | None = None) -> list[Critique]:
        sql = "SELECT * FROM critiques WHERE 1"
        params: list[str] = []
        if unprocessed_only:
            sql += " AND NOT processed"
        if source:
            sql += " AND source = ?"
            params.append(source)
        return [self._critique(r) for r in self.conn.execute(sql + " ORDER BY published DESC", params)]

    def set_claims(self, url: str, claims: list[Claim]) -> None:
        self.conn.execute("UPDATE critiques SET claims = ?, processed = 1 WHERE url = ?",
                          (claims_to_json(claims), url))

    def claims(self, url: str) -> list[Claim]:
        row = self.conn.execute("SELECT claims FROM critiques WHERE url = ?", (url,)).fetchone()
        return claims_from_json(row["claims"]) if row else []

    def ignore(self, url: str, reason: str = "not a critique") -> None:
        self.conn.execute("UPDATE critiques SET ignored = ? WHERE url = ?", (reason, url))

    def latest_linked(self, limit: int = 20,
                      hidden: Collection[str] = ()) -> list[tuple[Critique, list[Film], list[Person]]]:
        cond, params = not_from(hidden)
        rows = self.conn.execute(
            f"""SELECT * FROM critiques c WHERE c.ignored = ''{cond} AND (
                  EXISTS (SELECT 1 FROM film_links l WHERE l.critique_url = c.url AND l.method IN {SHOWN})
                  OR EXISTS (SELECT 1 FROM person_links l WHERE l.critique_url = c.url AND l.method IN {SHOWN}))
                ORDER BY c.published DESC LIMIT ?""", (*params, limit))
        return [(c, self.films_of(c.url), self.people_of(c.url)) for c in map(self._critique, rows)]

    def mark_complete(self, url: str) -> None:
        self.conn.execute("UPDATE critiques SET complete = 1 WHERE url = ?", (url,))

    def partly_linked(self, limit: int = 50, source: str | None = None) -> list[tuple[Critique, list[Claim]]]:
        """Critiques with some links, but fewer than the films and directors their metadata names
        (an episode about three films, one found): the second curation queue."""
        rows = self.conn.execute(
            f"""SELECT c.*,
                  (SELECT COUNT(*) FROM film_links l WHERE l.critique_url = c.url AND l.method IN {SHOWN}) +
                  (SELECT COUNT(*) FROM person_links l WHERE l.critique_url = c.url AND l.method IN {SHOWN}) n
                FROM critiques c WHERE c.ignored = '' AND c.complete = 0 AND (? IS NULL OR c.source = ?)
                  AND n > 0 AND n < json_array_length(c.claims)
                ORDER BY c.published DESC LIMIT ?""", (source, source, limit))
        return [(self._critique(r), claims_from_json(r["claims"])) for r in rows]

    def count_partly_linked(self) -> dict[str, int]:
        rows = self.conn.execute(
            f"""SELECT source, COUNT(*) FROM (SELECT c.source, c.claims,
                  (SELECT COUNT(*) FROM film_links l WHERE l.critique_url = c.url AND l.method IN {SHOWN}) +
                  (SELECT COUNT(*) FROM person_links l WHERE l.critique_url = c.url AND l.method IN {SHOWN}) n
                FROM critiques c WHERE c.ignored = '' AND c.complete = 0)
                WHERE n > 0 AND n < json_array_length(claims) GROUP BY source""")
        return {r[0]: r[1] for r in rows}

    def unlinked(self, limit: int = 50, source: str | None = None) -> list[tuple[Critique, list[Claim]]]:
        """Critiques with neither a film nor a director: the curation queue."""
        rows = self.conn.execute(
            f"""SELECT * FROM critiques c WHERE c.ignored = '' AND (? IS NULL OR c.source = ?)
                  AND NOT EXISTS (SELECT 1 FROM film_links l WHERE l.critique_url = c.url AND l.method IN {SHOWN})
                  AND NOT EXISTS (SELECT 1 FROM person_links l WHERE l.critique_url = c.url AND l.method IN {SHOWN})
                ORDER BY c.published DESC LIMIT ?""", (source, source, limit))
        return [(self._critique(r), claims_from_json(r["claims"])) for r in rows]

    def source_counts(self) -> dict[str, dict[str, int | str]]:
        """Per source: critiques, how many are linked, newest date."""
        rows = self.conn.execute(
            f"""SELECT source, COUNT(*) n, MAX(published) latest,
                  SUM(EXISTS (SELECT 1 FROM film_links l WHERE l.critique_url = c.url AND l.method IN {SHOWN})
                      OR EXISTS (SELECT 1 FROM person_links l WHERE l.critique_url = c.url AND l.method IN {SHOWN}))
                    linked
                FROM critiques c WHERE ignored = '' GROUP BY source""")
        return {r["source"]: {"count": r["n"], "linked": r["linked"] or 0, "latest": r["latest"]} for r in rows}

    # links

    def _set(self, table: str, column: str, url: str, target: str, method: str) -> None:
        if method in ("manual", "rejected"):  # a person's choice overrides everything
            self.conn.execute(f"INSERT OR REPLACE INTO {table} (critique_url, {column}, method) VALUES (?, ?, ?)",
                              (url, target, method))
        else:  # automatic: never over a person's choice
            self.conn.execute(f"INSERT OR IGNORE INTO {table} (critique_url, {column}, method) VALUES (?, ?, ?)",
                              (url, target, method))

    def link_film(self, url: str, film_id: str, method: str) -> None:
        self._set("film_links", "film_id", url, film_id, method)

    def link_person(self, url: str, qid: str, method: str) -> None:
        self._set("person_links", "person_qid", url, qid, method)

    def drop_auto_links(self, url: str) -> None:
        """Before linking a critique again from scratch."""
        self.conn.execute("DELETE FROM film_links WHERE critique_url = ? AND method = 'auto'", (url,))
        self.conn.execute("DELETE FROM person_links WHERE critique_url = ? AND method = 'auto'", (url,))

    def _critiques_where(self, table: str, column: str, value: str, hidden: Collection[str]) -> list[Critique]:
        cond, params = not_from(hidden)
        rows = self.conn.execute(
            f"""SELECT c.* FROM {table} l JOIN critiques c ON c.url = l.critique_url
                WHERE l.{column} = ? AND l.method IN {SHOWN} AND c.ignored = ''{cond} ORDER BY c.published DESC""",
            (value, *params))
        return [self._critique(r) for r in rows]

    def critiques_about_film(self, film_id: str, hidden: Collection[str] = ()) -> list[Critique]:
        return self._critiques_where("film_links", "film_id", film_id, hidden)

    def critiques_about_person(self, qid: str, hidden: Collection[str] = ()) -> list[Critique]:
        return self._critiques_where("person_links", "person_qid", qid, hidden)

    def films_of(self, url: str) -> list[Film]:
        rows = self.conn.execute(
            f"""SELECT f.* FROM film_links l JOIN films f ON f.id = l.film_id
                WHERE l.critique_url = ? AND l.method IN {SHOWN} ORDER BY f.title""", (url,))
        return [self._film(r) for r in rows]

    def people_of(self, url: str) -> list[Person]:
        rows = self.conn.execute(
            f"""SELECT p.* FROM person_links l JOIN people p ON p.qid = l.person_qid
                WHERE l.critique_url = ? AND l.method IN {SHOWN} ORDER BY p.name""", (url,))
        return [Person(r["qid"], r["name"]) for r in rows]

    # what Wikidata said about each claim

    def cached_claim(self, claim: Claim) -> sqlite3.Row | None:
        """The cached answer, unless it was "no idea" and is over a week old (Wikidata grows)."""
        row = self.conn.execute("SELECT * FROM claim_cache WHERE key = ?", (claim_key(claim),)).fetchone()
        if row is None:
            return None
        if not row["film_id"] and not row["person_qid"] and \
                datetime.fromisoformat(row["checked"]) < datetime.now(timezone.utc) - RECHECK_AFTER:
            return None
        return row

    def cache_claim(self, claim: Claim, film_id: str = "", person_qid: str = "",
                    candidates: Sequence[tuple[str, str]] = ()) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO claim_cache (key, film_id, person_qid, candidates, checked) VALUES (?, ?, ?, ?, ?)",
            (claim_key(claim), film_id, person_qid, json.dumps(list(candidates), ensure_ascii=False), now()))

    def claim_candidates(self, claim: Claim) -> list[tuple[str, str]]:
        row = self.conn.execute("SELECT candidates FROM claim_cache WHERE key = ?", (claim_key(claim),)).fetchone()
        return [tuple(c) for c in json.loads(row["candidates"])] if row else []  # type: ignore[misc]

    def clear_claim_cache(self, unfound_only: bool = False) -> None:
        """Forget Wikidata's answers: all of them, or only the "not found" ones (to try again
        after improving the lookup, without asking Wikidata again what it already placed)."""
        self.conn.execute("DELETE FROM claim_cache" +
                          (" WHERE film_id = '' AND person_qid = ''" if unfound_only else ""))
