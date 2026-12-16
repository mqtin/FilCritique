"""Turn a critique's metadata into claims: "about film X (by Y)", "about director Z".

Each source can give its own rules in sources.toml (a regular expression per metadata
field, with named groups); a source without rules gets DEFAULT_RULES, which read the
common ways titles name a film: « Film » de X, "Film" by X, Film (X), Film (1999).
Only metadata is read (see feeds.py): never the critique itself.
"""
from __future__ import annotations

import re

from .models import About, Claim, Critique, Rule, Source

UPPER = "A-ZÀ-ÖØ-Þ"
DEFAULT_RULES = (
    Rule("title", r"[«“\"]\s*(?P<film>[^»”\"]{1,100}?)\s*[»”\"]\s*(?:de|d['’]|by|par)\s*"
                  rf"(?P<director>[{UPPER}][^:;|()«»“”\"]+?)\s*(?=[:;|(]|$)"),
    Rule("title", rf"(?:^|[-–|:/]\s)(?P<film>[^()\-–|:/&«»]{{1,80}}?)\s*\((?P<director>[{UPPER}][^()0-9#]+?)"
                  r"(?:,\s*(?P<year>\d{4}))?\)"),
    Rule("title", r"(?:^|[-–|:/]\s)(?P<film>[^()\-–|:/&«»]{1,80}?)\s*\((?P<year>(?:19|20)\d\d)\)"),
)
_SPLIT_FILMS = re.compile(r"\s+/\s+")  # "Les Passagers de la nuit / Il buco" (not "15/18")
_SPLIT_PEOPLE = re.compile(r"\s+(?:et|and|&)\s+|\s*/\s*|\s*,\s*")
_SPLIT_SUBJECT = re.compile(r"\s+(?:et|and|&)\s+|\s*/\s*")  # not commas: "Jeanne Dielman, 23, quai …"
_SENTENCE = re.compile(r"[:?!]")
_TRAILING = re.compile(r"[\s,;:@\-–]+$")  # a title may end with ! ? . ("Au poste !", "K.O.")
_LEADING = re.compile(r"^[\s@#\-–:]+")


def clean(text: str) -> str:
    text = text.replace(" ", " ").replace(" ", " ")
    return _LEADING.sub("", _TRAILING.sub("", " ".join(text.split())))


def split_people(text: str) -> list[str]:
    """``Charlotte Devillers et Arnaud Dufeys`` → both names."""
    return [n for n in (clean(p) for p in _SPLIT_PEOPLE.split(text)) if n]


_TIMESTAMP = re.compile(r"(?:^|(?<=\s))\(?\d{1,2}:\d\d(?::\d\d)?\)?\s*[:\-–]?\s*")


def chapters(description: str) -> list[str]:
    """The chapters a video's description lists, one text per timestamp, as YouTube shows them:
    "00:15 : Aprile (Nanni Moretti) 48:42 Digger (…)" → ["Aprile (Nanni Moretti)", "Digger (…)"]."""
    marks = list(_TIMESTAMP.finditer(description))
    if len(marks) < 2:  # one time in a text is not a list of chapters
        return []
    ends = [m.start() for m in marks[1:]] + [len(description)]
    return [text for m, end in zip(marks, ends) if (text := clean(description[m.end():end].split("\n")[0]))]


def _field_values(critique: Critique, field: str) -> list[str]:
    if field == "title":
        return [critique.title]
    if field == "description":
        return [critique.summary] if critique.summary else []
    if field == "chapters":
        return chapters(critique.summary)
    return list(critique.categories)


def skipped(critique: Critique, source: Source) -> bool:
    """The source says items like this one are not about cinema: they match a ``skip`` pattern
    (a book review, say), or the source has ``only`` patterns (a magazine's film section) and
    none matches."""
    text = f"{critique.title}\n{critique.summary}"
    if any(re.search(p, text) for p in source.skip):
        return True
    with_categories = "\n".join([text, *critique.categories])
    return bool(source.only) and not any(re.search(p, with_categories, re.MULTILINE) for p in source.only)


def claims(critique: Critique, source: Source) -> list[Claim]:
    found: list[Claim] = []
    published = int(critique.published[:4]) if critique.published[:4].isdigit() else None
    for rule in source.rules or DEFAULT_RULES:
        pattern = re.compile(rule.pattern)
        for value in _field_values(critique, rule.field):
            for m in pattern.finditer(value):
                groups = {k: v for k, v in m.groupdict().items() if v}
                if "film" in groups:
                    name = clean(groups["film"])
                    year = int(groups["year"]) if groups.get("year", "").isdigit() else None
                    names = [n for n in (clean(x) for x in _SPLIT_FILMS.split(name)) if n]
                    director = clean(groups.get("director", "")) if len(names) == 1 else ""
                    found.extend(Claim(About.FILM, n, director, year, published) for n in names)
                if "person" in groups:
                    found.extend(Claim(About.DIRECTOR, n) for n in split_people(groups["person"]))
                if "subject" in groups:  # a film or a director, the metadata does not say which: ask for both
                    films = [n for n in (clean(x) for x in _SPLIT_FILMS.split(groups["subject"])) if n]
                    found.extend(Claim(About.FILM, n, published=published, either=True) for n in films)
                    if not _SENTENCE.search(groups["subject"]):  # "Trump, l'IA et le cinéma : …?" names nobody
                        found.extend(Claim(About.DIRECTOR, n, either=True)
                                     for n in (clean(x) for x in _SPLIT_SUBJECT.split(groups["subject"])) if n)
    sure = {(c.name.lower()) for c in found if not c.either}
    found = [c for c in found if not c.either or c.name.lower() not in sure]  # a precise rule said what it is
    unique: list[Claim] = []
    for claim in found:  # the same film from two rules or fields: keep the most precise
        same = [c for c in unique if c.about is claim.about and c.name.lower() == claim.name.lower()]
        if not same:
            unique.append(claim)
        elif claim.director and not same[0].director:
            unique[unique.index(same[0])] = claim
    return unique
