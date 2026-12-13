"""Posters for films that came from Wikidata or from a poster grid without one.

Letterboxd's RSS feed gives a poster with each diary entry; every other film (found by a
critique, or in a watchlist or favourites grid) has none. Its Letterboxd page has it: the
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
log = logging.getLogger(__name__)


def fill(store: Store, slugs: Iterable[str], fetch: Fetch | None = None, pause: float = PAUSE) -> int:
    """Read the posters of these films (those still missing); how many were found."""
    found = 0
    for i, slug in enumerate(store.posters_wanted(slugs)):
        if i:
            time.sleep(pause)
        try:
            url = letterboxd.poster(slug, fetch)
        except http.FetchError as e:
            log.info("poster of %s: %s", slug, e)
            if "HTTP 403" in str(e) or "HTTP 429" in str(e):
                break  # refused: try again another time, do not insist
            store.set_poster(slug, "")  # no such page: do not ask again this month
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

    def want(self, slugs: Iterable[str]) -> None:
        with self.lock:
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
            except Exception:  # the site must not care
                log.exception("poster of %s", slug)
            with self.lock:
                self.pending.discard(slug)
            time.sleep(self.pause)
