"""Find which films a critique talks about, from its title and summary.

A film whose title appears in the critique's title is linked (method ``auto``);
one that appears only in the summary is a ``mention`` (a podcast episode that
lists the films it touches, say). Short one-word titles (``Her``, ``Up``) also
need the film's year in the text, or every critique would match them.
"""
from __future__ import annotations

import re
import unicodedata

from .models import Critique, Film

_NON_WORD = re.compile(r"[^a-z0-9]+")
_LEADING_ARTICLE = re.compile(r"^(the|a|an|le|la|les|l) ")


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower().replace("&", " and ")
    return " " + " ".join(_NON_WORD.sub(" ", text).split()) + " "


def _contains(haystack: str, film: Film) -> bool:
    title = normalize(film.title).strip()
    variants = {title, _LEADING_ARTICLE.sub("", title)}
    if not any(v and f" {v} " in haystack for v in variants):
        return False
    ambiguous = " " not in title and len(title) <= 5
    return not ambiguous or (film.year is not None and f" {film.year} " in haystack)


def match(critique: Critique, film: Film) -> str | None:
    """``auto``, ``mention`` or None."""
    if _contains(normalize(critique.title), film):
        return "auto"
    if critique.summary and _contains(normalize(critique.title + " " + critique.summary), film):
        return "mention"
    return None
