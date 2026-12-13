"""SQLite store: films, critiques, and the links between them.

A link's method says how it was made: ``manual`` (you said so), ``auto`` (title
match), ``mention`` (summary match) or ``rejected`` (you unlinked it, so the
matcher must not bring it back).
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from pathlib import Path

from . import matching
from .models import Critique, Film, Kind

SCHEMA = """
CREATE TABLE IF NOT EXISTS films (
    slug TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    year INTEGER,
    tmdb_id INTEGER,
    poster TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS critiques (
    url TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    published TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    ignored INTEGER NOT NULL DEFAULT 0  -- not a critique (news, a list): kept out of the queue
);
CREATE TABLE IF NOT EXISTS links (
    critique_url TEXT NOT NULL REFERENCES critiques(url),
    film_slug TEXT NOT NULL REFERENCES films(slug),
    method TEXT NOT NULL CHECK (method IN ('manual', 'auto', 'mention', 'rejected')),
    PRIMARY KEY (critique_url, film_slug)
);
CREATE INDEX IF NOT EXISTS links_by_film ON links(film_slug);
"""

SHOWN = ("manual", "auto", "mention")
_SHOWN_SQL = "('manual', 'auto', 'mention')"


class Store:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Columns added after the first release."""
        columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(critiques)")}
        if "ignored" not in columns:
            self.conn.execute("ALTER TABLE critiques ADD COLUMN ignored INTEGER NOT NULL DEFAULT 0")
        columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(films)")}
        if "poster" not in columns:
            self.conn.execute("ALTER TABLE films ADD COLUMN poster TEXT NOT NULL DEFAULT ''")

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()

    def commit(self) -> None:
        self.conn.commit()

    # films

    @staticmethod
    def _film(row: sqlite3.Row) -> Film:
        return Film(row["slug"], row["title"], row["year"], row["tmdb_id"], row["poster"])

    def upsert_film(self, film: Film) -> None:
        """Insert, or fill in what an earlier, sparser record lacked."""
        self.conn.execute(
            """INSERT INTO films (slug, title, year, tmdb_id, poster) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(slug) DO UPDATE SET
                 title = CASE WHEN excluded.title != excluded.slug THEN excluded.title ELSE films.title END,
                 year = COALESCE(excluded.year, films.year),
                 tmdb_id = COALESCE(excluded.tmdb_id, films.tmdb_id),
                 poster = CASE WHEN excluded.poster != '' THEN excluded.poster ELSE films.poster END""",
            (film.slug, film.title, film.year, film.tmdb_id, film.poster),
        )

    def film(self, slug: str) -> Film | None:
        row = self.conn.execute("SELECT * FROM films WHERE slug = ?", (slug,)).fetchone()
        return self._film(row) if row else None

    def films(self) -> list[Film]:
        return [self._film(r) for r in self.conn.execute("SELECT * FROM films")]

    # critiques

    @staticmethod
    def _critique(row: sqlite3.Row) -> Critique:
        return Critique(row["url"], row["source"], Kind(row["kind"]), row["title"], row["published"], row["summary"])

    def add_critique(self, c: Critique) -> bool:
        """True if it is new. A known critique keeps its links but gets the fresh text."""
        new = self.conn.execute("SELECT 1 FROM critiques WHERE url = ?", (c.url,)).fetchone() is None
        self.conn.execute(
            """INSERT INTO critiques (url, source, kind, title, published, summary) VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(url) DO UPDATE SET title = excluded.title, summary = excluded.summary,
                 published = CASE WHEN excluded.published != '' THEN excluded.published ELSE critiques.published END""",
            (c.url, c.source, c.kind.value, c.title, c.published, c.summary),
        )
        return new

    def critique(self, url: str) -> Critique | None:
        row = self.conn.execute("SELECT * FROM critiques WHERE url = ?", (url,)).fetchone()
        return self._critique(row) if row else None

    def critiques(self) -> list[Critique]:
        return [self._critique(r) for r in self.conn.execute("SELECT * FROM critiques")]

    def latest_linked(self, limit: int = 20) -> list[tuple[Critique, list[Film]]]:
        """The newest critiques that are linked to at least one film, with their films."""
        rows = self.conn.execute(
            """SELECT * FROM critiques c WHERE EXISTS
                  (SELECT 1 FROM links l WHERE l.critique_url = c.url AND l.method IN ('manual', 'auto'))
                ORDER BY c.published DESC LIMIT ?""", (limit,))
        return [(c, self.films_for(c.url)) for c in map(self._critique, rows)]

    def unlinked(self, limit: int = 50) -> list[Critique]:
        """Critiques with no film yet (mentions don't count): the curation queue."""
        rows = self.conn.execute(
            """SELECT * FROM critiques c WHERE NOT c.ignored AND NOT EXISTS
                 (SELECT 1 FROM links l WHERE l.critique_url = c.url AND l.method IN ('manual', 'auto'))
               ORDER BY c.published DESC LIMIT ?""", (limit,))
        return [self._critique(r) for r in rows]

    def ignore(self, url: str) -> None:
        self.conn.execute("UPDATE critiques SET ignored = 1 WHERE url = ?", (url,))

    def source_counts(self) -> dict[str, tuple[int, str]]:
        """Per source name: number of critiques, date of the newest."""
        return {r["source"]: (r["n"], r["latest"]) for r in self.conn.execute(
            "SELECT source, COUNT(*) n, MAX(published) latest FROM critiques WHERE NOT ignored GROUP BY source")}

    # links

    def set_link(self, critique_url: str, film_slug: str, method: str) -> None:
        """Manual choices (manual, rejected) override everything; the matcher never overrides them."""
        if method in ("manual", "rejected"):
            self.conn.execute(
                "INSERT OR REPLACE INTO links (critique_url, film_slug, method) VALUES (?, ?, ?)",
                (critique_url, film_slug, method))
        else:
            self.conn.execute(
                """INSERT INTO links (critique_url, film_slug, method) VALUES (?, ?, ?)
                   ON CONFLICT(critique_url, film_slug) DO UPDATE SET method = excluded.method
                   WHERE links.method IN ('auto', 'mention')""",
                (critique_url, film_slug, method))

    def auto_link(self, films: Iterable[Film], critiques: Iterable[Critique]) -> int:
        """Run the matcher over every pair; return how many matches it found."""
        films = list(films)
        count = 0
        for critique in critiques:
            for film in films:
                method = matching.match(critique, film)
                if method:
                    self.set_link(critique.url, film.slug, method)
                    count += 1
                else:  # the matcher changed its mind (new rules, new text): drop its old link
                    self.conn.execute(
                        "DELETE FROM links WHERE critique_url = ? AND film_slug = ? AND method IN ('auto', 'mention')",
                        (critique.url, film.slug))
        return count

    def critiques_for(self, film_slug: str) -> list[tuple[Critique, str]]:
        """Linked critiques, title matches and manual links first, newest first."""
        rows = self.conn.execute(
            f"""SELECT c.*, l.method FROM links l JOIN critiques c ON c.url = l.critique_url
                WHERE l.film_slug = ? AND l.method IN {_SHOWN_SQL}
                ORDER BY l.method = 'mention', c.published DESC""",
            (film_slug,),
        )
        return [(self._critique(r), r["method"]) for r in rows]

    def films_for(self, critique_url: str) -> list[Film]:
        rows = self.conn.execute(
            """SELECT f.* FROM links l JOIN films f ON f.slug = l.film_slug
               WHERE l.critique_url = ? AND l.method IN ('manual', 'auto') ORDER BY f.title""",
            (critique_url,))
        return [self._film(r) for r in rows]
