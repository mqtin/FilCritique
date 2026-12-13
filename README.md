# FilCritique

Collect film critiques (articles, podcast episodes, videos) from the critics you
like, link each one to the film(s) it discusses, and show them for the films a
Letterboxd member has watched recently, their favourites and their watchlist.

## Setup

```sh
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # Windows; .venv/bin/python elsewhere
```

Python 3.11+. Data lives in `data/filcritique.db` (SQLite, not committed).

## Use

1. List your critics in `sources.toml`, one `[[source]]` each, with `name`,
   `kind` (`text`, `podcast` or `video`) and an RSS/Atom `feed`. A YouTube channel's
   feed is `https://www.youtube.com/feeds/videos.xml?channel_id=UC...`.
2. Pull their latest items:

   ```sh
   python -m filcritique fetch            # every source
   python -m filcritique fetch "Some pod" # just one
   ```

3. Show a member's films with their critiques:

   ```sh
   python -m filcritique user <username> [--watchlist PAGES] [--all]
   ```

Feeds only carry recent items. Record older critiques by hand, and fix links:

```sh
python -m filcritique add <url> --source "Name" --kind video --title "..." --film dune-2021
python -m filcritique link   <critique-url> <film slug or Letterboxd URL>
python -m filcritique unlink <critique-url> <film>   # the matcher will not re-add it
```

## How it works

- **Films** are keyed by their Letterboxd slug (`dune-2021`), which every
  Letterboxd page and feed shows. The TMDB id is kept when the RSS gives it.
- **Letterboxd** has no open API, so `filcritique/letterboxd.py` reads:
  the member RSS feed (about the 50 latest diary entries: reliable), and the profile
  and watchlist HTML (best effort: Letterboxd's bot protection sometimes answers 403;
  the command then skips that section with a warning).
- **Matching** (`filcritique/matching.py`): a film whose title appears in a
  critique's title is linked (`auto`). One that appears only in the summary is shown
  as *mentioned*. One-word titles of 5 letters or fewer (*Her*, *Up*) also need the
  year. Manual `link`/`unlink` always win over the matcher.

## Development

```sh
.venv/Scripts/python -m pytest
.venv/Scripts/python -m mypy filcritique tests
```

## Next ideas

- Find films a critique discusses with an LLM, from its transcript or text, instead of title matching.
- Read a Letterboxd data export (ZIP of CSVs) when the HTML pages are blocked.
- A web page for the report, in place of the terminal output.
