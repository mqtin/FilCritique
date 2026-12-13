"""Find which films a critique talks about, from its title and summary.

A film named in the critique's title is linked (method ``auto``); one named only in
the summary is a ``mention`` (a podcast episode that lists the films it touches).

A title of several words is trusted wherever it appears. A one-word title (*Dune*,
*Her*, *The Return* once its article is dropped) is an ordinary word too often, so it
also needs a sign that the film is meant: the film's year nearby, the word in quotes,
or the word standing alone in a part of the critique's title (``Review: Dune``,
``Dune, reviewed``, ``Ep. 119 - Her``).
"""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

from .models import Critique, Film

_NON_WORD = re.compile(r"[^a-z0-9]+")
_LEADING_ARTICLE = re.compile(r"^(the|a|an|le|la|les|l) ")
_SEGMENT_SPLIT = re.compile(r"\s[-–—]\s|[:|()\[\],!?]")
_QUOTED = re.compile(r"[\"“”'‘’«»]\s*([^\"“”‘’«»]+?)\s*[\"“”'‘’«»]")
# words around a film's name in a critique's title that do not change what it is about
_CRITIC_WORDS = {"review", "reviews", "reviewed", "critique", "analysis", "explained", "ending", "essay",
                 "revisited", "retrospective", "rewatch", "discussion", "breakdown", "spoilers", "spoiler",
                 "film", "movie", "recap", "reaction", "podcast", "episode", "ep", "on", "of", "and"}


@lru_cache(maxsize=8192)  # the same critiques and titles are compared again and again
def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower().replace("&", " and ")
    return " " + " ".join(_NON_WORD.sub(" ", text).split()) + " "


def _found(haystack: str, film: Film) -> str | None:
    """The form of the film's title found in ``haystack`` (normalized), if any."""
    title = normalize(film.title).strip()
    for variant in (title, _LEADING_ARTICLE.sub("", title)):
        if variant and f" {variant} " in haystack:
            return variant
    return None


def _stands_alone(word: str, raw_title: str) -> bool:
    """``word`` is a whole part of the title (beside critic words) or is quoted in it."""
    for quoted in _QUOTED.findall(raw_title):
        if normalize(quoted).strip() == word:
            return True
    for segment in _SEGMENT_SPLIT.split(raw_title):
        words = [w for w in normalize(segment).split() if not w.isdigit()]
        if word in words and all(w == word or w in _CRITIC_WORDS for w in words):
            return True
    return False


def _sure(variant: str, haystack: str, film: Film, raw_title: str) -> bool:
    if " " in variant:
        return True
    if film.year is not None and f" {film.year} " in haystack:
        return True
    return bool(raw_title) and _stands_alone(variant, raw_title)


def match(critique: Critique, film: Film) -> str | None:
    """``auto``, ``mention`` or None."""
    title = normalize(critique.title)
    variant = _found(title, film)
    if variant and _sure(variant, title, film, critique.title):
        return "auto"
    if critique.summary:
        text = normalize(critique.title + " " + critique.summary)
        variant = _found(text, film)
        if variant and _sure(variant, text, film, ""):
            return "mention"
    return None
