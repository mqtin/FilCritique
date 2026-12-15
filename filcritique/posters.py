"""Posters for films that came from Wikidata or from a poster grid without one.

Letterboxd's RSS feed gives a poster with each diary entry; every other film (found by a
critique, or in a watchlist grid) has none. Its Letterboxd page has it: the
pages a visitor is shown ask for their missing posters, and one background thread reads
them, one page at a time, so a page never waits. A film is asked about once a month at most.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from . import http, letterboxd
from .db import Store
from .letterboxd import Fetch

PAUSE = 1.0  # seconds between two Letterboxd pages
COOLDOWN = 15 * 60  # seconds without asking after Letterboxd refused a page
log = logging.getLogger(__name__)


class Refused(Exception):
    """Letterboxd said 403 or 429: stop asking for a while."""


def fill(store: Store, slugs: Iterable[str], fetch: Fetch | None = None, pause: float = PAUSE) -> int:
    """Read the posters of these films (those still missing); how many were found.
    Raises Refused when Letterboxd refuses (what was read before stays saved)."""
    found = 0
    for i, slug in enumerate(store.posters_wanted(slugs)):
        if i:
            time.sleep(pause)
        try:
            url = letterboxd.poster(slug, fetch)
        except http.FetchError as e:
            log.info("poster of %s: %s", slug, e)
            if "HTTP 403" in str(e) or "HTTP 429" in str(e):
                raise Refused(str(e)) from e  # try again another time, do not insist
            if "HTTP 404" in str(e):
                store.set_poster(slug, "")  # no such page: do not ask again this month
            # anything else (a timeout, a 5xx) is passing: asked again next time
        else:
            store.set_poster(slug, url)
            found += bool(url)
        store.commit()
    return found


class PosterQueue:
    """Films whose posters a page wanted, read by one background thread."""

    def __init__(self, db_path: Path | str, fetch: Fetch | None = None, pause: float = PAUSE) -> None:
        self.db_path, self.fetch, self.pause = db_path, fetch, pause
        self.queue: queue.Queue[str] = queue.Queue()
        self.pending: set[str] = set()
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.paused_until = 0.0  # after a refusal: no asking, no queueing

    def want(self, slugs: Iterable[str]) -> None:
        with self.lock:
            if time.monotonic() < self.paused_until:
                return
            for slug in slugs:
                if slug and slug not in self.pending:
                    self.pending.add(slug)
                    self.queue.put(slug)
            if self.thread is None and self.pending:
                self.thread = threading.Thread(target=self._run, name="posters", daemon=True)
                self.thread.start()

    def _run(self) -> None:
        while True:
            slug = self.queue.get()
            try:
                store = Store(self.db_path)
                try:
                    fill(store, [slug], self.fetch, self.pause)
                finally:
                    store.close()
            except Refused:
                with self.lock:  # drop what waits: the pages ask again after the pause
                    self.paused_until = time.monotonic() + COOLDOWN
                    while not self.queue.empty():
                        self.pending.discard(self.queue.get_nowait())
            except Exception:  # the site must not care
                log.exception("poster of %s", slug)
            with self.lock:
                self.pending.discard(slug)
            time.sleep(self.pause)
