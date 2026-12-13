"""A stand-in for Wikidata's SPARQL endpoint: answers the queries wikidata.py sends,
from a small table of films and people."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

WD = "http://www.wikidata.org/entity/"


@dataclass
class F:
    qid: str
    labels: list[str]  # first one is the French label
    year: int | None
    directors: list[str]  # person qids
    slug: str = ""
    tmdb: int | None = None
    sitelinks: int = 5
    aliases: list[str] = field(default_factory=list)


@dataclass
class P:
    qid: str
    name: str
    aliases: list[str] = field(default_factory=list)
    director_job: bool = False


class FakeWikidata:
    def __init__(self, films: list[F], people: list[P]) -> None:
        self.films = films
        self.people = {p.qid: p for p in people}
        self.queries: list[str] = []

    def works(self, qid: str) -> int:
        return sum(qid in f.directors for f in self.films)

    def _film_rows(self, film: F, label: str | None = None) -> list[dict[str, str]]:
        rows = []
        for d in film.directors or [None]:  # type: ignore[list-item]
            row = {"film": WD + film.qid, "filmLabel": film.labels[0], "filmLang": "fr", "links": str(film.sitelinks)}
            if label is not None:
                row["label"] = label
            if film.slug:
                row["lb"] = film.slug
            if film.tmdb:
                row["tmdb"] = str(film.tmdb)
            if film.year:
                row["date"] = f"{film.year}-01-01T00:00:00Z"
            if d:
                row.update(dir=WD + d, dirLabel=self.people[d].name, dirLang="fr")
            rows.append(row)
        return rows

    def __call__(self, query: str) -> list[dict[str, str]]:
        self.queries.append(query)
        found = re.search(r"VALUES \?\w+ \{(.*?)\}", query, re.S)
        values = found.group(1) if found else ""
        literals = re.findall(r'"((?:[^"\\]|\\.)*)"(?:@\w+)?', values)
        literals = [lit.replace('\\"', '"') for lit in literals]
        rows: list[dict[str, str]] = []
        if "EntitySearch" in query:  # prefix search, case and accents aside
            def norm(s: str) -> str:
                return re.sub(r"[^a-z0-9]", "", s.lower().replace("ō", "o").replace("à", "a"))
            for lit in literals:
                if "wd:Q5" in query:
                    for p in self.people.values():
                        if any(norm(n).startswith(norm(lit)) for n in [p.name, *p.aliases]) and \
                                (self.works(p.qid) or p.director_job):
                            rows.append({"label": lit, "film": WD + p.qid, "pLabel": p.name,
                                         "works": str(self.works(p.qid))})
                else:
                    for f in self.films:
                        if any(norm(n).startswith(norm(lit)) for n in f.labels + f.aliases):
                            rows += self._film_rows(f, lit)
            return rows
        if "VALUES ?key" in query:
            for f in self.films:
                if ("P6127" in query and f.slug in literals) or ("P4947" in query and str(f.tmdb) in literals) \
                        or ("BIND(?key" in query and f"wd:{f.qid} " in values + " "):
                    rows += self._film_rows(f)
            return rows
        if "VALUES ?p {" in query:
            return [{"p": WD + q, "pLabel": self.people[q].name} for q in self.people if f"wd:{q} " in values + " "]
        if "wd:Q5" in query:  # directors by exact name
            for lit in set(literals):
                for p in self.people.values():
                    if lit in [p.name, *p.aliases] and (self.works(p.qid) or p.director_job):
                        rows.append({"p": WD + p.qid, "label": lit, "pLabel": p.name, "works": str(self.works(p.qid))})
            return rows
        for lit in set(literals):  # films by exact title
            for f in self.films:
                if lit in f.labels + f.aliases and f.directors:
                    rows += self._film_rows(f, lit)
        return rows


PEOPLE = [P("Q1", "Lee Chang-dong"), P("Q2", "Akira Kurosawa"), P("Q3", "Bong Joon-ho"),
          P("Q4", "Spike Jonze"), P("Q5", "Hong Sang-soo"), P("Q6", "Kōji Wakamatsu", director_job=True),
          P("Q7", "Anaïs Barbeau-Lavalette"), P("Q8", "Samuel Fuller"), P("Q9", "Mike Leigh"),
          P("Q10", "Mehdi Benallal", director_job=True), P("Q11", "Denis Villeneuve")]
FILMS = [
    F("Q100", ["Burning"], 2018, ["Q1"], "burning-2018", 491584, 60),
    F("Q101", ["Entre le ciel et l'enfer", "High and Low"], 1963, ["Q2"], "high-and-low", 12493, 50),
    F("Q102", ["Mickey 17"], 2025, ["Q3"], "mickey-17", 696506, 40),
    F("Q103", ["Her"], 2013, ["Q4"], "her", 152601, 80),
    F("Q104", ["Ha ha ha"], 2010, ["Q5"], "ha-ha-ha-2010", 60098, 10),
    F("Q105", ["Dressé pour tuer", "White Dog"], 1982, ["Q8"], "white-dog", 47955, 30),
    F("Q106", ["Chien blanc", "White Dog"], 2022, ["Q7"], "white-dog-2022", 913243, 4),
    F("Q107", ["Secrets et Mensonges", "Secrets & Lies"], 1996, ["Q9"], "secrets-lies", 11159, 40),
    F("Q108", ["Dune"], 2021, ["Q11"], "dune-2021", 438631, 90),
    F("Q109", ["Dune"], 1984, ["Q12"], "dune", 841, 70),
    F("Q110", ["Joker"], 2019, ["Q13"], "joker-2019", 475557, 100),
    F("Q111", ["Joker"], 1993, ["Q14"], "", None, 2),
    F("Q112", ["Her"], 1990, ["Q14"], "her-1990", None, 40),  # so that "Her" alone is ambiguous
]
PEOPLE += [P("Q12", "David Lynch"), P("Q13", "Todd Phillips"), P("Q14", "Vamsi")]


def fake() -> FakeWikidata:
    return FakeWikidata(FILMS, PEOPLE)
