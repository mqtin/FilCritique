# Fil Critique

A website that collects film critiques (articles, podcast episodes, videos) from the
critics you like and links each one to what it is about: **a film**, or **a director**
(and so all of their films). Give a Letterboxd username, see their recent films,
and watchlist, each with its critiques.

## Run it locally

```sh
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # Windows; .venv/bin/python elsewhere
.venv/Scripts/python -m filcritique                       # http://127.0.0.1:8000, curation pages on
```

Python 3.11+. Data lives in `data/filcritique.db` (SQLite, not committed). A fresh
database is empty: fill it with `python -m filcritique.tools backfill "<source>"` for
each source (below), or wait for the 6-hourly refresh (latest items only).

## Pages

| Path | What |
|---|---|
| `/` (Fil) | Username form, latest linked critiques |
| `/u/<username>` | Three tabs: Recently watched (RSS, ~50), Films (all films watched, 72 a page, liked first: the grid has no watch dates; opened first when the diary is empty) and Watchlist. A tab's Letterboxd page is read only when it is opened. Each film with the critiques about it and about its director |
| `/film/<id>` | A film (Wikidata id, or `lb:<letterboxd slug>`) |
| `/director/<Wikidata id>` | Critiques about a director, and their films that have critiques |
| `/search?q=` | Films and directors that have critiques, by title (or Letterboxd slug) or name; accents and case aside. The box is in every page's header |
| `/sources` | The critics read, with counts. A visitor can untick some: their critiques then disappear from every page (a cookie, `hidden_sources`, lists the unticked ones, so a new source shows until unticked) |
| `/admin` | Curation, only when `FILCRITIQUE_ADMIN=1` (see below) |

A film card shows its 3 newest critiques (`CARD_LIMIT` in `web.py`) and the rest behind "N more critiques"
(a `<details>`, no JavaScript); a film's own page shows them all.

## How critiques are linked: metadata only

A critique is **never read**: no article text, no audio, no video. Only what the source
publishes about it: title, date, categories and, for podcasts and videos, the episode
notes. (A text's feed description is usually the start of the article, so it is not kept.)

```
metadata ──rules (sources.toml)──▶ claims ──Wikidata──▶ links to a film / a director
```

1. **Rules.** Each source has regular expressions over its metadata, with named groups:
   `film` (+ `director`, `year`) or `person`. E.g. Le Rayon Vert's titles are
   `« Film » de Réalisateur : …`; La Gêne occasionnée's notes say `du film "X" de Y.`;
   Microciné's titles are `Réalisateur feat. Invité` or `Film (Réalisateur)`. A source
   without rules gets generic ones (`extract.py`). Items matching a source's `skip`
   patterns (book reviews) are ignored, and so, for a general magazine with `only` patterns
   (Jacobin: `^Film and TV$` over its categories), are the items matching none.
2. **Wikidata** (`wikidata.py`, SPARQL, no key) turns claims into films and people:
   exact titles first (several spellings: case, apostrophes, `À`/`A`, ` : `), then
   Wikidata's fuzzy search. `resolve.py` decides: the named director must match; else
   the named year; else a single film with that title; else the one released in the two
   years before the critique; else one clearly better known (3× the Wikipedia articles).
   Otherwise nobody guesses: the critique waits in the curation queue with the candidates.
   Answers are cached (`claim_cache`); "not found" is asked again after a week.
3. **Letterboxd films** (slug, TMDB id) are matched to Wikidata the same way, which
   gives their directors: that is how a critique about a director reaches their films.

Link methods: `auto`, `manual` (a person said so, wins over everything), `rejected`
(a person removed it; automatic linking never brings it back).

## Curation (`/admin`)

The queue lists critiques with no link, per source, showing what the metadata named and
Wikidata's candidates as one-click buttons. Or link by hand to a film (Letterboxd address,
slug, Wikidata id) or a director (Wikidata id or name); ignore what is not a critique;
add a critique that is in no feed. On every film and director, "Not about this…" removes a
wrong link for good.

## Tools: `python -m filcritique.tools <command>`

| Command | What for |
|---|---|
| `find "<podcast name / YouTube address / site>"` | Find a new source's feed (Apple Podcasts directory, YouTube channel id, RSS links, WordPress API) |
| `try "<source>" [--resolve] [--archive] [--only-missing]` | Write or fix a source's rules: shows what they extract and what Wikidata makes of it. Saves nothing |
| `backfill "<source>" [--details]` | Store a source's whole archive: WordPress, every YouTube video (yt-dlp; `--details` adds dates and descriptions, slow) |
| `fetch` | What the site does every 6 hours. Exits with 3 when a source or Wikidata failed (the rest is saved), for a scheduler to notice |
| `relink [--source X] [--fresh]` | Extract and look up everything again, after changing rules |
| `stats [-v]` | Per source: how many critiques are linked; what waits and why |
| `posters` | Read every missing poster from Letterboxd (a page a second). The site also does it in the background for the films its pages show |

**Adding a source:** `find` → add a `[[source]]` to `sources.toml` → `try --resolve
--only-missing` and adjust its rules until what is left is really not about a film or a
director → `backfill` → add a test case for its title formats in `tests/test_filcritique.py`.

## Configuration

| Variable | Default | |
|---|---|---|
| `FILCRITIQUE_DB` | `data/filcritique.db` | SQLite file |
| `FILCRITIQUE_SOURCES` | `sources.toml` | sources file |
| `FILCRITIQUE_ADMIN` | off (on with `python -m filcritique`) | `1` turns on `/admin`. In production put `/admin` behind Cloudflare Access |
| `FILCRITIQUE_REFRESH` | `1` | `0` stops the 6-hourly refresh |
| `FILCRITIQUE_POSTERS` | `1` | `0` stops reading missing posters from Letterboxd's film pages |
| `FILCRITIQUE_CONTACT` | none | An email or URL added to the User-Agent sent to Wikidata, as Wikimedia asks; without it the client counts as "unidentified" and gets lower limits |

## Deploying

`Dockerfile` builds the production image (uvicorn on :8080, user 1000, `/healthz`,
database in `/data`, a volume). Set `FILCRITIQUE_ADMIN=1` only behind an access check
(a reverse proxy or Cloudflare Access on `/admin`): the curation pages have no login.

## Development

```sh
.venv/Scripts/python -m pytest        # offline: Wikidata is faked (tests/fakewikidata.py)
.venv/Scripts/python -m mypy filcritique tests
```

## Analytics

`analytics/` is a separate dbt project (DuckDB) and Streamlit dashboard on the quality of the links: link rate per
source, why critiques wait, and how that changes over time. It reads a copy of the database; the site does not use it.

```sh
cd analytics
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
.venv/Scripts/python copy_db.py                      # ../data/filcritique.db -> app.db
.venv/Scripts/dbt build --profiles-dir .             # app.db -> analytics.duckdb
.venv/Scripts/python -m streamlit run dashboard.py
```

`analytics.duckdb` holds history that cannot be rebuilt (`source_quality_history`, `links_history`). `ANALYTICS_DATA`
is the folder of both databases (default: `analytics/`). `analytics/Dockerfile` is one image for dbt and the dashboard.

## Known limits, next steps

- **Films not on Wikidata yet** (recent or small releases: about one in five of Le Rayon
  Vert's new reviews) wait for curation. TMDB has them, with directors; it needs a free
  API key. With one, it would be the next resolver after Wikidata.
- **Letterboxd's HTML pages** (watchlist; favourites, left out for that reason) are often refused (403); the RSS
  feed works. A Letterboxd data export (ZIP of CSVs) would be a reliable alternative.
- YouTube feeds hold only the latest 15 videos: run `backfill` once per channel. YouTube machine-translates
  titles into the language asked for: set `lang` on a channel that is not French.
- Reverse Shot, Jacobin and Frustration offer no archive (an RSS feed of the latest ~20 items, no WordPress
  API): they fill up from the day they were added.
