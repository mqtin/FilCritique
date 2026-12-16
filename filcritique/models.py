"""Plain data types shared by the whole package.

Films are identified by their Wikidata id (``Q112977213``) when Wikidata knows them,
which also gives their Letterboxd slug, TMDB id and directors; a film Wikidata does
not know is ``lb:<letterboxd slug>``. People (directors) are always Wikidata ids.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Kind(str, Enum):
    TEXT = "text"
    PODCAST = "podcast"
    VIDEO = "video"


class About(str, Enum):
    """What a critique is about: a work, or a director (and so all their films)."""
    FILM = "film"
    DIRECTOR = "director"


@dataclass(frozen=True)
class Person:
    qid: str
    name: str

    @property
    def url(self) -> str:
        return f"https://www.wikidata.org/wiki/{self.qid}"


@dataclass
class Film:
    id: str  # Wikidata id, or "lb:<slug>"
    title: str
    year: int | None = None
    slug: str = ""  # Letterboxd
    tmdb_id: int | None = None
    poster: str = ""
    directors: list[Person] = field(default_factory=list)

    @property
    def qid(self) -> str:
        return "" if self.id.startswith("lb:") else self.id

    @property
    def url(self) -> str:
        if self.slug:
            return f"https://letterboxd.com/film/{self.slug}/"
        if self.tmdb_id:
            return f"https://letterboxd.com/tmdb/{self.tmdb_id}/"
        return f"https://www.wikidata.org/wiki/{self.id}"

    @property
    def display_title(self) -> str:
        """A film added by slug alone has its slug as title until a Letterboxd page names it."""
        return self.slug.replace("-", " ").capitalize() if self.title == self.slug else self.title

    def __str__(self) -> str:
        return f"{self.title} ({self.year})" if self.year else self.title


@dataclass(frozen=True)
class Rule:
    """A regular expression over one metadata field. Named groups say what it found:
    ``film`` (with optional ``director`` and ``year``) or ``person`` (a director)."""
    field: str  # title, description or categories
    pattern: str


@dataclass(frozen=True)
class Source:
    name: str
    kind: Kind
    feed: str  # RSS/Atom URL, or the site's address for format = "wordpress"
    format: str = "rss"  # rss (RSS 2.0 or Atom) or wordpress (the site's REST API)
    fields: tuple[str, ...] = ()  # metadata fields kept; empty = the default for the kind
    rules: tuple[Rule, ...] = ()
    skip: tuple[str, ...] = ()  # patterns (title + description): not about cinema, ignore
    only: tuple[str, ...] = ()  # patterns (title + description + categories): when given, the rest is ignored
    site: str = ""
    channel_id: str = ""  # YouTube, for backfilling the whole channel
    lang: str = "fr"  # YouTube: the language its titles are read in (it machine-translates the others)

    @property
    def kept_fields(self) -> tuple[str, ...]:
        if self.fields:
            return self.fields
        # a text's feed description is usually the start of the article: content, not metadata
        return ("title", "categories") if self.kind is Kind.TEXT else ("title", "description", "categories")


@dataclass
class Critique:
    url: str
    source: str  # Source.name
    kind: Kind
    title: str
    published: str = ""  # ISO 8601 date, empty if unknown
    summary: str = ""  # the feed's description, only for sources whose descriptions are metadata
    categories: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Claim:
    """What the metadata says a critique is about, before Wikidata resolves it."""
    about: About
    name: str  # film title, or person's name
    director: str = ""  # for a film: the director named next to it
    year: int | None = None  # for a film: the year named next to it
    published: int | None = None  # the critique's year: a film reviewed in 2019 is likely a recent one
    either: bool = False  # one of a film/director pair for the same name ("X feat. guest"): keep the one found

    def __str__(self) -> str:
        if self.about is About.DIRECTOR:
            return f"director {self.name}"
        extra = ", ".join(x for x in (self.director, str(self.year or "")) if x)
        return f"film {self.name}" + (f" ({extra})" if extra else "")


@dataclass(frozen=True)
class DiaryEntry:
    film: Film
    watched: str  # ISO date
    rating: float | None
    liked: bool
    rewatch: bool
