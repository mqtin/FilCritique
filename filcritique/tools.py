"""Tools to add sources and keep the links right: ``python -m filcritique.tools <command>``.

    find      find the feed of a podcast (by name), a YouTube channel or a site
    try       show what the rules extract from a source's latest items, and (--resolve) what
              Wikidata makes of it, without saving anything: to write or fix a source's rules
    backfill  store a source's whole archive (WordPress archive, every YouTube video)
    fetch     what the site does every 6 hours: read every source, link what is new. Exit status 3 when
              a source or Wikidata failed (the rest is saved)
    relink    extract and look up again every critique (after changing rules); --retry-missing
              asks Wikidata again about what it could not place, --fresh about everything
    stats     per source: critiques, linked, waiting; the claims Wikidata could not place
    posters   read the missing posters from Letterboxd (the site also does it as pages are seen)

All commands read sources.toml and data/filcritique.db unless told otherwise
(--sources, --db, or FILCRITIQUE_SOURCES / FILCRITIQUE_DB).
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
from collections.abc import Iterator
from collections import Counter
from pathlib import Path
from urllib.parse import quote, urljoin

from . import extract, feeds, http, linker, posters, service
from .db import Store
from .models import Critique, Source

ROOT = Path(__file__).resolve().parent.parent


def _sources(args: argparse.Namespace) -> list[Source]:
    return feeds.load_sources(args.sources)


def _source(args: argparse.Namespace, name: str) -> Source:
    sources = _sources(args)
    for source in sources:
        if source.name.lower() == name.lower():
            return source
    names = ", ".join(s.name for s in sources)
    raise SystemExit(f"no source named {name!r} in {args.sources} (sources: {names})")


# find

_YT_CHANNEL = re.compile(r"(UC[\w-]{22})")


def find_feeds(query: str) -> list[tuple[str, str, str]]:
    """(kind, label, feed) guesses for a podcast name, a YouTube address or a site address."""
    found: list[tuple[str, str, str]] = []
    if "youtube.com" in query or "youtu.be" in query or query.startswith("@") or _YT_CHANNEL.fullmatch(query):
        channel = _YT_CHANNEL.search(query)
        if not channel:
            channel_id = _youtube_channel_id(query)
            channel = _YT_CHANNEL.search(channel_id or "")
        if channel:
            cid = channel.group(1)
            found.append(("video", f"YouTube channel {cid} (channel_id = \"{cid}\")",
                          f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"))
        return found
    if query.startswith(("http://", "https://")):
        page = http.get(query)
        for m in re.finditer(r"<link[^>]+>", page):
            tag = m.group(0)
            if re.search(r"application/(rss|atom)\+xml", tag) and (href := re.search(r'href="([^"]+)"', tag)):
                title = re.search(r'title="([^"]*)"', tag)
                found.append(("rss", html.unescape(title.group(1)) if title else "feed",
                              urljoin(query, html.unescape(href.group(1)))))
        try:
            json.loads(http.get(query.rstrip("/") + "/wp-json/wp/v2/posts?per_page=1&_fields=id"))
            found.append(("wordpress", "WordPress site: format = \"wordpress\"", query.rstrip("/")))
        except (http.FetchError, ValueError):
            pass
        return found
    data = json.loads(http.get(f"https://itunes.apple.com/search?media=podcast&limit=8&term={quote(query)}"))
    for r in data.get("results", []):
        if r.get("feedUrl"):
            found.append(("podcast", f"{r.get('collectionName')} — {r.get('artistName')} ({r.get('trackCount')} episodes)",
                          r["feedUrl"]))
    return found


def _youtube_channel_id(address: str) -> str | None:
    """A channel's UC… id from a handle or video address, through yt-dlp (it knows YouTube's ways)."""
    try:
        import yt_dlp  # type: ignore[import-untyped]
    except ImportError:
        print("give the channel's address with its UC… id, or install yt-dlp (pip install yt-dlp)", file=sys.stderr)
        return None
    url = address if address.startswith("http") else f"https://www.youtube.com/{address}"
    with yt_dlp.YoutubeDL({"quiet": True, "extract_flat": True, "playlist_items": "1"}) as ydl:
        info = ydl.extract_info(url, download=False)
    return info.get("channel_id") or info.get("id")


def cmd_find(args: argparse.Namespace) -> int:
    found = find_feeds(args.query)
    if not found:
        print("nothing found")
        return 1
    for kind, label, feed in found:
        print(f"{kind:9} {label}\n          {feed}")
    return 0


# try

def _items(source: Source, archive: bool) -> list[Critique]:
    if archive and source.format == "wordpress":
        return [c for batch in feeds.wordpress_pages(source, pages=None, per_page=100) for c in batch]
    if archive and source.channel_id:
        return [c for batch in youtube_videos(source, details=False) for c in batch]
    return feeds.fetch_source(source)


def cmd_try(args: argparse.Namespace) -> int:
    source = _source(args, args.source)
    items = _items(source, args.archive)[: args.limit]
    store = Store(":memory:")  # nothing is saved
    for critique in items:
        store.add_critique(critique)
    report = linker.link(store, [source], store.critiques()) if args.resolve else None
    skipped = no_claim = 0
    for critique in items:
        if extract.skipped(critique, source):
            skipped += 1
            if args.verbose:
                print(f"- SKIP {critique.title}")
            continue
        claims = extract.claims(critique, source)
        no_claim += not claims
        if args.only_missing and (claims if not report else (store.films_of(critique.url) or store.people_of(critique.url))):
            continue
        print(f"- {critique.title}")
        for claim in claims:
            line = f"    {claim}"
            if report:
                row = store.cached_claim(claim)
                if row and row["film_id"]:
                    film = store.film(row["film_id"])
                    line += f"  →  FILM {film} {film.id if film else ''} {film.url if film else ''}"
                elif row and row["person_qid"]:
                    person = store.person(row["person_qid"])
                    line += f"  →  DIRECTOR {person.name if person else ''} {row['person_qid']}"
                else:
                    candidates = store.claim_candidates(claim)
                    line += "  →  ?" + (f" candidates: {'; '.join(label for _, label in candidates)}" if candidates else "")
            print(line)
        if not claims:
            print("    (no claim: no rule matched)")
    print(f"\n{len(items)} items, {skipped} skipped, {len(items) - skipped - no_claim} with claims, "
          f"{no_claim} without" + (f", {report.linked} linked, {report.looked_up} claims looked up" if report else ""))
    if report and report.error:
        print(f"Wikidata error: {report.error}")
    return 0


# backfill

YOUTUBE_PAUSE = 2.0  # seconds between two videos' details: YouTube refused us after ~500 at 1 s
MAX_FAILURES = 10  # refusals in a row: YouTube is limiting us, stop


def youtube_videos(source: Source, details: bool, known: set[str] = frozenset(),  # type: ignore[assignment]
                   batch: int = 25) -> Iterator[list[Critique]]:
    """Every video of the channel, in batches (store each one: an interruption loses little).

    Without ``details``: titles only, from the channel's list (one minute for a thousand).
    With ``details``: also each video's date and description (chapters), one request per
    video, so slow; the videos in ``known`` (details already stored) are skipped."""
    try:
        import yt_dlp
    except ImportError:
        raise SystemExit("backfilling YouTube needs yt-dlp: pip install yt-dlp")
    options = {"quiet": True, "no_warnings": True, "extractor_args": {"youtube": {"lang": [source.lang]}}}
    url = f"https://www.youtube.com/channel/{source.channel_id}/videos"
    with yt_dlp.YoutubeDL({**options, "extract_flat": True}) as ydl:
        listing = ydl.extract_info(url, download=False)
    entries = [e for e in listing.get("entries", []) if e.get("id")]
    if not details:
        yield [Critique(f"https://www.youtube.com/watch?v={e['id']}", source.name, source.kind, e.get("title") or "")
               for e in entries]
        return
    todo = [e for e in entries if f"https://www.youtube.com/watch?v={e['id']}" not in known]
    print(f"  {len(entries)} videos, {len(entries) - len(todo)} already detailed, {len(todo)} to read", file=sys.stderr)
    done: list[Critique] = []
    failures = 0
    with yt_dlp.YoutubeDL(options) as ydl:
        for i, e in enumerate(todo, 1):
            link = f"https://www.youtube.com/watch?v={e['id']}"
            try:
                info = ydl.extract_info(link, download=False, process=False)
            except Exception as err:  # one bad video should not stop the rest
                print(f"  {link}: {err}", file=sys.stderr)
                failures += 1
                if failures >= MAX_FAILURES:  # a row of refusals: YouTube is limiting us
                    print(f"  YouTube refused {failures} videos in a row: stopping. Run the same command again "
                          "in an hour or two; it goes on where it stopped.", file=sys.stderr)
                    break
                continue
            failures = 0
            d = info.get("upload_date") or ""
            description = info.get("description") or ""
            done.append(Critique(link, source.name, source.kind, info.get("title") or e.get("title") or "",
                                 f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 else "",
                                 description[:3000] if "description" in source.kept_fields else ""))
            if len(done) >= batch:
                print(f"  {i}/{len(todo)} videos read", file=sys.stderr)
                yield done
                done = []
            time.sleep(YOUTUBE_PAUSE)
    if done:
        yield done


def cmd_backfill(args: argparse.Namespace) -> int:
    source = _source(args, args.source)
    store = Store(args.db)
    try:
        if source.format == "wordpress":
            items = new = 0
            for batch in feeds.wordpress_pages(source, pages=None, per_page=100):
                i, n = service.store_items(store, batch)
                items, new = items + i, new + n
                print(f"  {items} posts read", file=sys.stderr)
        elif source.channel_id:
            known = {c.url for c in store.critiques(source=source.name) if c.published}
            items = new = 0
            for videos in youtube_videos(source, details=args.details, known=known):
                i, n = service.store_items(store, videos)
                items, new = items + i, new + n
                store.commit()
        else:  # podcasts: the feed usually holds every episode already
            items, new = service.store_items(store, feeds.fetch_source(source))
        store.commit()
        print(f"{source.name}: {items} items, {new} new. Linking…")
        report = linker.link(store, _sources(args), store.critiques(unprocessed_only=True))
        _print_link_report(report)
    finally:
        store.close()
    return 0


def _print_link_report(report: linker.LinkReport) -> None:
    print(f"{report.critiques} critiques processed: {report.linked} linked, {len(report.unresolved)} waiting, "
          f"{report.skipped} skipped; {report.looked_up} claims looked up on Wikidata")
    if report.error:
        print(f"Wikidata error (they stay unprocessed, run again later): {report.error}")


# fetch, relink, stats

INCOMPLETE = 3  # fetch's exit status when a source or Wikidata failed (1 and 2 are Python's: a crash, bad arguments)

def cmd_fetch(args: argparse.Namespace) -> int:
    store = Store(args.db)
    try:
        result = service.refresh(store, _sources(args))
    finally:
        store.close()
    for r in result.feeds:
        print(f"{r.source}: " + (f"FAILED: {r.error}" if r.error else f"{r.items} items, {r.new} new"))
    _print_link_report(result.links)
    return INCOMPLETE if result.links.error or any(r.error for r in result.feeds) else 0


def cmd_relink(args: argparse.Namespace) -> int:
    store = Store(args.db)
    try:
        if args.fresh or args.retry_missing:
            store.clear_claim_cache(unfound_only=not args.fresh)
        critiques = store.critiques(source=_source(args, args.source).name if args.source else None)
        report = linker.link(store, _sources(args), critiques)
    finally:
        store.close()
    _print_link_report(report)
    return 0


def cmd_posters(args: argparse.Namespace) -> int:
    store = Store(args.db)
    try:
        slugs = store.posters_wanted(limit=args.limit)
        print(f"{len(slugs)} films without a poster; about {len(slugs) * 2 // 60 + 1} min", file=sys.stderr)
        try:
            found = posters.fill(store, slugs)
        except posters.Refused as e:
            print(f"Letterboxd refused ({e}): stopped, what was found is saved; try again later",
                  file=sys.stderr)
            return 1
    finally:
        store.close()
    print(f"{found} posters found")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    store = Store(args.db)
    try:
        counts = store.source_counts()
        for source in _sources(args):
            c = counts.get(source.name, {"count": 0, "linked": 0})
            n, linked = int(c["count"]), int(c["linked"])
            print(f"{source.name:28} {n:5} critiques  {linked:5} linked ({100 * linked // max(n, 1)} %)")
        waiting = store.unlinked(limit=100000)
        reasons: Counter[str] = Counter()
        for critique, claims in waiting:
            if not claims:
                reasons["no claim (no rule matched the metadata)"] += 1
            else:
                reasons["claims Wikidata could not place"] += 1
        print("\nWaiting for a link:", sum(reasons.values()))
        for reason, n in reasons.most_common():
            print(f"  {n:5}  {reason}")
        if args.verbose:
            for critique, claims in waiting[: args.limit]:
                print(f"- [{critique.source}] {critique.title}")
                for claim in claims:
                    print(f"    {claim}  ?  {'; '.join(label for _, label in store.claim_candidates(claim))}")
    finally:
        store.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m filcritique.tools", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("FILCRITIQUE_DB") or ROOT / "data" / "filcritique.db"))
    parser.add_argument("--sources", type=Path, default=Path(os.environ.get("FILCRITIQUE_SOURCES") or ROOT / "sources.toml"))
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("find", help="find a feed: podcast name, YouTube address/@handle, or site address")
    p.add_argument("query")
    p.set_defaults(run=cmd_find)

    p = sub.add_parser("try", help="show what a source's rules extract (nothing is saved)")
    p.add_argument("source")
    p.add_argument("--resolve", action="store_true", help="also ask Wikidata")
    p.add_argument("--archive", action="store_true", help="the whole archive, not just the feed")
    p.add_argument("--limit", type=int, default=1000)
    p.add_argument("--only-missing", action="store_true", help="list only items without claims (or links, with --resolve)")
    p.add_argument("--verbose", "-v", action="store_true")
    p.set_defaults(run=cmd_try)

    p = sub.add_parser("backfill", help="store a source's whole archive, then link it")
    p.add_argument("source")
    p.add_argument("--details", action="store_true", help="YouTube: also each video's date and description, with its chapters (one request "
                        "per video: about 3 s each; can be stopped and run again, it goes on where it was)")
    p.set_defaults(run=cmd_backfill)

    sub.add_parser("fetch", help="read every source, link what is new").set_defaults(run=cmd_fetch)

    p = sub.add_parser("relink", help="extract and look up every critique again")
    p.add_argument("--source", help="only this source")
    p.add_argument("--fresh", action="store_true", help="forget all of Wikidata's earlier answers (slow)")
    p.add_argument("--retry-missing", action="store_true",
                   help="ask Wikidata again about the claims it could not place (after improving the lookup)")
    p.set_defaults(run=cmd_relink)

    p = sub.add_parser("posters", help="read the missing posters from Letterboxd, a page a second")
    p.add_argument("--limit", type=int, default=1000)
    p.set_defaults(run=cmd_posters)

    p = sub.add_parser("stats", help="how well each source is linked")
    p.add_argument("--verbose", "-v", action="store_true", help="list what waits for a link")
    p.add_argument("--limit", type=int, default=60)
    p.set_defaults(run=cmd_stats)

    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    return int(args.run(args))


if __name__ == "__main__":
    sys.exit(main())
