# FilCritique

A website that collects film critiques (articles, podcast episodes, videos) from the
critics you like, links each one to the film(s) it discusses, and shows them for a
Letterboxd member: give a username, see their recent films, favourites and watchlist,
each with its critiques.

## Run it locally

```sh
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # Windows; .venv/bin/python elsewhere
.venv/Scripts/python -m filcritique                       # http://127.0.0.1:8000, curation pages on
```

Python 3.11+. Data lives in `data/filcritique.db` (SQLite, not committed).

## Pages

| Path | What |
|---|---|
| `/` | Username form, latest critiques linked to a film |
| `/u/<username>` | The member's recently watched films (RSS, ~50), favourites, watchlist (`?watchlist=N` pages), each with its critiques |
| `/film/<slug>` | Every critique of a film (slug = Letterboxd's, e.g. `dune-2021`) |
| `/sources` | The critics read, with counts |
| `/admin` | Curation, only when `FILCRITIQUE_ADMIN=1`: fetch now, link the critiques the matcher could not place, ignore what is not a critique, add a critique by hand |

## Sources

List the critics in `sources.toml`, one `[[source]]` each, with `name`, `kind`
(`text`, `podcast` or `video`) and an RSS/Atom `feed`. A YouTube channel's feed is
`https://www.youtube.com/feeds/videos.xml?channel_id=UC...`. The site reads every feed
at start-up and every 6 hours. Feeds only carry recent items: add older critiques by hand
on `/admin`.

## How it works

- `filcritique/web.py`: FastAPI, pages rendered on the server from `templates/`, no JavaScript.
  Strict CSP (only Letterboxd's image host is allowed besides the site itself); POSTs must come from the site's own pages.
- `letterboxd.py`: Letterboxd has no open API. The member RSS feed is reliable (and
  gives TMDB ids and posters). The profile and watchlist HTML are best effort:
  Letterboxd's bot protection sometimes answers 403, and the page then says that part
  could not be read. Results are cached 15 minutes per member.
- `matching.py`: a film named in a critique's title is linked; one named only in its
  summary is shown as "mentioned in passing". A one-word title also needs the year,
  quotes, or to stand alone in a part of the title (`Review: Dune`). Matching runs
  against the films the site knows, i.e. the films of the members looked up so far.
  Manual links and "Not about this film" always win over the matcher.
- `db.py`: SQLite, tables `films`, `critiques`, `links` (method `manual`, `auto`, `mention` or `rejected`).
- Design: the "mletz cubist" design system (paper, ink, hard shadows, Archivo). Markers:
  red square = text, ochre triangle = podcast, blue circle = video.

## Configuration

| Variable | Default | |
|---|---|---|
| `FILCRITIQUE_DB` | `data/filcritique.db` | SQLite file |
| `FILCRITIQUE_SOURCES` | `sources.toml` | sources file |
| `FILCRITIQUE_ADMIN` | off (on with `python -m filcritique`) | `1` turns on `/admin`. In production put `/admin` behind Cloudflare Access |
| `FILCRITIQUE_REFRESH` | `1` | `0` stops the 6-hourly feed reading |

## Deploying

`Dockerfile` builds the production image (uvicorn on :8080, user 1000, `/healthz`,
database in `/data`). It is not deployed yet; the home server checklist
(`homeserver/CLAUDE.md`, section 8) covers adding it as `filcritique.mletz.com`.

## Development

```sh
.venv/Scripts/python -m pytest
.venv/Scripts/python -m mypy filcritique tests
```

## Next ideas

- Find films a critique discusses with an LLM, from its text or transcript, instead of title matching.
- Read a Letterboxd data export (ZIP of CSVs) when the HTML pages are blocked.
- Edit the sources from `/admin` instead of `sources.toml`.
