"""Command line: ``python -m filcritique <command> ...``."""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from . import feeds, http, letterboxd
from .db import Store
from .models import Critique, Film, Kind

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "filcritique.db"
DEFAULT_SOURCES = ROOT / "sources.toml"
ICONS = {Kind.TEXT: "[text]", Kind.PODCAST: "[podcast]", Kind.VIDEO: "[video]"}

_FILM_URL = re.compile(r"letterboxd\.com/(?:[^/]+/)?film/([^/]+)")


def film_slug(arg: str) -> str:
    """Accept a slug (``dune-2021``) or any Letterboxd film URL."""
    m = _FILM_URL.search(arg)
    return m.group(1) if m else arg.strip("/")


def cmd_sources(args: argparse.Namespace, store: Store) -> int:
    for s in feeds.load_sources(args.sources):
        print(f"{s.name:30} {s.kind.value:8} {s.feed}")
    return 0


def cmd_fetch(args: argparse.Namespace, store: Store) -> int:
    sources = feeds.load_sources(args.sources)
    if args.source:
        sources = [s for s in sources if s.name in args.source]
        if not sources:
            print(f"no source named {', '.join(args.source)} in {args.sources}", file=sys.stderr)
            return 1
    failed = 0
    for source in sources:
        try:
            critiques = feeds.parse_feed(http.get(source.feed), source)
        except (http.FetchError, feeds.ET.ParseError) as e:
            print(f"{source.name}: {e}", file=sys.stderr)
            failed += 1
            continue
        new = sum(store.add_critique(c) for c in critiques)
        print(f"{source.name}: {len(critiques)} items, {new} new")
    linked = store.auto_link(store.films(), store.critiques())
    print(f"{linked} film/critique matches")
    return 1 if failed else 0


def cmd_add(args: argparse.Namespace, store: Store) -> int:
    """Record a critique that is not (or no longer) in a feed."""
    store.add_critique(Critique(args.url, args.source, Kind(args.kind), args.title or args.url, args.date or ""))
    for arg in args.film:
        slug = film_slug(arg)
        if store.film(slug) is None:
            store.upsert_film(Film(slug, slug))  # title filled in when a Letterboxd page shows it
        store.set_link(args.url, slug, "manual")
    print(f"added {args.url}" + (f", linked to {len(args.film)} film(s)" if args.film else ""))
    return 0


def cmd_link(args: argparse.Namespace, store: Store) -> int:
    if store.critique(args.url) is None:
        print(f"unknown critique {args.url}: run fetch, or add it with `add`", file=sys.stderr)
        return 1
    slug = film_slug(args.film)
    if store.film(slug) is None:
        store.upsert_film(Film(slug, slug))
    store.set_link(args.url, slug, "rejected" if args.command == "unlink" else "manual")
    print(f"{args.command}ed {args.url} <-> {slug}")
    return 0


def _print_film(store: Store, film: Film, label: str, show_empty: bool) -> bool:
    found = store.critiques_for(film.slug)
    if not found and not show_empty:
        return False
    print(f"  {film}{label}  {film.url}")
    for critique, method in found:
        note = " (mentioned)" if method == "mention" else ""
        date = f"{critique.published}  " if critique.published else ""
        print(f"      {ICONS[critique.kind]:10} {date}{critique.source}: {critique.title}{note}")
        print(f"                 {critique.url}")
    return bool(found)


def cmd_user(args: argparse.Namespace, store: Store) -> int:
    user = args.username
    sections: list[tuple[str, list[tuple[Film, str]]]] = []
    try:  # the RSS feed is the reliable part: without it, give up
        diary = letterboxd.recent(user)
    except http.FetchError as e:
        print(f"cannot read Letterboxd member {user}: {e}", file=sys.stderr)
        return 1
    sections.append(("Recently watched", [
        (e.film, f" - {e.watched}" + (f" {e.rating:g}/5" if e.rating else "") + (" <3" if e.liked else ""))
        for e in diary]))
    # HTML pages: Letterboxd's bot protection sometimes answers 403, so they are best effort
    try:
        sections.append(("Favourites", [(f, "") for f in letterboxd.favourites(user)]))
    except http.FetchError as e:
        print(f"skipping favourites: {e}", file=sys.stderr)
    if args.watchlist:
        try:
            sections.append(("Watchlist", [(f, "") for f in letterboxd.watchlist(user, args.watchlist)]))
        except http.FetchError as e:
            print(f"skipping watchlist: {e}", file=sys.stderr)

    films = {f.slug: f for _, entries in sections for f, _ in entries}
    for film in films.values():
        store.upsert_film(film)
    store.auto_link(films.values(), store.critiques())

    for heading, entries in sections:
        print(f"\n{heading} ({len(entries)})")
        shown = [_print_film(store, f, label, args.all) for f, label in entries]
        if not args.all and not any(shown):
            print("  no critique yet")
        elif not args.all and not all(shown):
            print(f"  ... and {shown.count(False)} film(s) without critique (--all to list them)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="filcritique",
        description="Link film critiques (texts, podcasts, videos) from your sources to films, "
                    "and show them for a Letterboxd member's films.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"database (default {DEFAULT_DB.relative_to(ROOT)})")
    parser.add_argument("--sources", type=Path, default=DEFAULT_SOURCES, help="sources file (default sources.toml)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("sources", help="list the sources of sources.toml").set_defaults(run=cmd_sources)

    p = sub.add_parser("fetch", help="read the sources' feeds, store new critiques, match them to known films")
    p.add_argument("source", nargs="*", help="only these sources (by name)")
    p.set_defaults(run=cmd_fetch)

    p = sub.add_parser("add", help="record a critique by hand (an old article, a video not in a feed)")
    p.add_argument("url")
    p.add_argument("--source", required=True)
    p.add_argument("--kind", required=True, choices=[k.value for k in Kind])
    p.add_argument("--title")
    p.add_argument("--date", help="YYYY-MM-DD")
    p.add_argument("--film", action="append", default=[], help="film slug or Letterboxd URL (repeatable)")
    p.set_defaults(run=cmd_add)

    for name, text in (("link", "link a critique to a film"),
                       ("unlink", "remove a link; the matcher will not bring it back")):
        p = sub.add_parser(name, help=text)
        p.add_argument("url", help="critique URL")
        p.add_argument("film", help="film slug or Letterboxd URL")
        p.set_defaults(run=cmd_link)

    p = sub.add_parser("user", help="a Letterboxd member's recent films and favourites, with their critiques")
    p.add_argument("username")
    p.add_argument("--watchlist", type=int, default=0, metavar="PAGES", help="also the first PAGES watchlist pages")
    p.add_argument("--all", action="store_true", help="list films without critiques too")
    p.set_defaults(run=cmd_user)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    store = Store(args.db)
    try:
        return int(args.run(args, store))
    except ValueError as e:  # bad sources.toml
        print(e, file=sys.stderr)
        return 1
    finally:
        store.close()
