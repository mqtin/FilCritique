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
    tmdb_id INTEGER
);
CREATE TABLE IF NOT EXISTS critiques (
    url TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    published TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS links (
    critique_url TEXT NOT NULL REFERENCES critiques(url),
    film_slug TEXT NOT NULL REFERENCES films(slug),
    method TEXT NOT NULL CHECK (method IN ('manual', 'auto', 'mention', 'rejected')),
    PRIMARY KEY (critique_url, film_slug)
);
"""

SHOWN = ("manual", "auto", "mention")


class Store:
    def __init__(self, path: Path | str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()

    # films

    def upsert_film(self, film: Film) -> None:
        """Insert, or fill in what an earlier, sparser record lacked."""
        self.conn.execute(
            """INSERT INTO films (slug, title, year, tmdb_id) VALUES (?, ?, ?, ?)
               ON CONFLICT(slug) DO UPDATE SET
                 title = CASE WHEN excluded.title != excluded.slug THEN excluded.title ELSE films.title END,
                 year = COALESCE(excluded.year, films.year),
                 tmdb_id = COALESCE(excluded.tmdb_id, films.tmdb_id)""",
            (film.slug, film.title, film.year, film.tmdb_id),
        )

    def film(self, slug: str) -> Film | None:
        row = self.conn.execute("SELECT * FROM films WHERE slug = ?", (slug,)).fetchone()
        return Film(row["slug"], row["title"], row["year"], row["tmdb_id"]) if row else None

    def films(self) -> list[Film]:
        return [Film(r["slug"], r["title"], r["year"], r["tmdb_id"])
                for r in self.conn.execute("SELECT * FROM films")]

    # critiques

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

    @staticmethod
    def _critique(row: sqlite3.Row) -> Critique:
        return Critique(row["url"], row["source"], Kind(row["kind"]), row["title"], row["published"], row["summary"])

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
        """Run the matcher over every pair; return how many links it set."""
        films = list(films)
        count = 0
        for critique in critiques:
            for film in films:
                method = matching.match(critique, film)
                if method:
                    self.set_link(critique.url, film.slug, method)
                    count += 1
        return count

    def critiques_for(self, film_slug: str) -> list[tuple[Critique, str]]:
        """Linked critiques, title matches and manual links first, newest first."""
        rows = self.conn.execute(
            f"""SELECT c.*, l.method FROM links l JOIN critiques c ON c.url = l.critique_url
                WHERE l.film_slug = ? AND l.method IN ({",".join("?" * len(SHOWN))})
                ORDER BY l.method = 'mention', c.published DESC""",
            (film_slug, *SHOWN),
        )
        return [(self._critique(r), r["method"]) for r in rows]
