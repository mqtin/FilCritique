"""Plain data types shared by the whole package.

A film is identified by its Letterboxd slug (``dune-2021``): it appears in every
Letterboxd page and feed, so no lookup is needed to key a film.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Kind(str, Enum):
    TEXT = "text"
    PODCAST = "podcast"
    VIDEO = "video"


@dataclass(frozen=True)
class Film:
    slug: str
    title: str
    year: int | None = None
    tmdb_id: int | None = None
    poster: str = ""  # image URL, when a Letterboxd feed gave one

    @property
    def url(self) -> str:
        return f"https://letterboxd.com/film/{self.slug}/"

    @property
    def display_title(self) -> str:
        """A film added by slug alone has its slug as title until a Letterboxd page names it."""
        return self.slug.replace("-", " ").capitalize() if self.title == self.slug else self.title

    def __str__(self) -> str:
        return f"{self.title} ({self.year})" if self.year else self.title


@dataclass(frozen=True)
class Source:
    name: str
    kind: Kind
    feed: str  # RSS or Atom URL (blog, podcast, YouTube channel feed)


@dataclass
class Critique:
    url: str
    source: str  # Source.name
    kind: Kind
    title: str
    published: str = ""  # ISO 8601 date, empty if unknown
    summary: str = ""
    film_slugs: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DiaryEntry:
    film: Film
    watched: str  # ISO date
    rating: float | None
    liked: bool
    rewatch: bool
