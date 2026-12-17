"""The site under load or trouble: the write lock, Wikidata and Letterboxd misbehaving, many visitors."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from fakewikidata import fake
from filcritique import feeds, http, linker, posters, service, tools, wikidata
from filcritique.db import Store
from filcritique.models import Critique, Film, Kind, Source


def other_writer(path: Path) -> sqlite3.Connection:
    """A second connection that gives up on the write lock at once."""
    return sqlite3.connect(path, timeout=0.05)


def test_opening_a_store_needs_no_write_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "t.db"
    writer = Store(path)
    writer.add_critique(Critique("https://x/1", "S", Kind.TEXT, "t"))  # a refresh, mid-write
    connect = sqlite3.connect
    monkeypatch.setattr("filcritique.db.sqlite3.connect", lambda *a, **k: connect(*a, **{**k, "timeout": 0.05}))
    try:
        page = Store(path)  # used to write the schema version every time: "database is locked"
        assert page.critiques() == []  # and the page reads
        page.close()
    finally:
        writer.close()


def test_refresh_commits_before_each_fetch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "t.db"
    store = Store(path)
    sources = [Source("A", Kind.TEXT, "https://a"), Source("B", Kind.TEXT, "https://b")]
    locked_during_fetch: list[bool] = []

    def fetch_source(source: Source) -> list[Critique]:
        conn = other_writer(path)
        try:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('probe', ?)", (source.name,))
            conn.commit()
            locked_during_fetch.append(False)
        except sqlite3.OperationalError:
            locked_during_fetch.append(True)
        finally:
            conn.close()
        return [Critique(f"https://{source.name}/1", source.name, Kind.TEXT, "no film here")]

    monkeypatch.setattr(feeds, "fetch_source", fetch_source)
    service.refresh(store, sources, fake())
    store.close()
    assert locked_during_fetch == [False, False]


def test_wikidata_failure_does_not_mark_films_checked() -> None:
    store = Store(":memory:")

    def down(query: str) -> list[dict[str, str]]:
        raise wikidata.WikidataError("busy")
    film = Film("lb:mickey-17", "Mickey 17", 2025, "mickey-17", 696506)
    assert [f.id for f in linker.identify_films(store, [film], down)] == ["lb:mickey-17"]
    assert store.needs_check("lb:mickey-17")  # asked again next time, not in a week
    assert [f.id for f in linker.identify_films(store, [film], fake())] == ["Q102"]


def test_quick_query_does_not_wait_behind_a_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wikidata, "QUICK_WAIT", 0.05)
    with wikidata._lock:  # a refresh is asking
        started = time.monotonic()
        with pytest.raises(wikidata.WikidataError):
            wikidata.quick_sparql("SELECT 1")
        assert time.monotonic() - started < 1


class Answer:
    def __init__(self, status: int, body: object = None, headers: dict[str, str] | None = None) -> None:
        self.status_code, self.body, self.headers, self.text = status, body, headers or {}, "x"

    def json(self) -> object:
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


def test_unreadable_or_refused_answers_are_wikidata_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wikidata, "MIN_INTERVAL", 0)
    monkeypatch.setattr(wikidata.requests, "post", lambda *a, **k: Answer(200, ValueError("not JSON")))
    with pytest.raises(wikidata.WikidataError, match="unreadable"):
        wikidata.sparql("SELECT 1")
    calls: list[int] = []

    def busy(*a: object, **k: object) -> Answer:
        calls.append(1)
        return Answer(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})
    monkeypatch.setattr(wikidata.requests, "post", busy)
    with pytest.raises(wikidata.WikidataError):
        wikidata.quick_sparql("SELECT 1")  # no retries, no sleeping, a date as Retry-After is fine
    assert calls == [1]


def test_member_cache_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "MEMBER_CACHE_SIZE", 3)
    monkeypatch.setattr(service.letterboxd, "recent", lambda user: [])
    service.clear_cache()
    for i in range(10):
        service._letterboxd_films(f"user{i}", "recent", 1)
    assert sorted(k[0] for k in service._cache) == ["user7", "user8", "user9"]
    service.clear_cache()


def test_posters_only_a_404_means_none() -> None:
    store = Store(":memory:")
    store.upsert_film(Film("Q1", "A", 2000, "a"))
    store.upsert_film(Film("Q2", "B", 2000, "b"))

    def fetch(url: str) -> str:
        raise http.FetchError(f"{url}: HTTP", 404 if '/a/' in url else 503)
    posters.fill(store, ["a", "b"], fetch, pause=0)
    assert store.posters_wanted() == ["b"]  # a passing 503: asked again


def test_refused_poster_pauses_the_queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store(tmp_path / "t.db")
    for slug in ("a", "b", "c"):
        store.upsert_film(Film(f"lb:{slug}", slug.upper(), 2000, slug))
    store.close()
    asked: list[str] = []

    def fetch(url: str) -> str:
        asked.append(url)
        raise http.FetchError(f"{url}: HTTP 403", 403)
    queue = posters.PosterQueue(tmp_path / "t.db", fetch, pause=0)
    queue.want(["a", "b"])
    for _ in range(200):
        if queue.paused_until and not queue.pending:
            break
        time.sleep(0.01)
    assert queue.paused_until > time.monotonic()
    assert len(asked) == 1  # "b" was dropped, not asked
    queue.want(["c"])
    assert not queue.pending  # nothing queued during the pause
    with pytest.raises(posters.Refused):
        posters.fill(Store(tmp_path / "t.db"), ["a"], fetch, pause=0)


def test_only_web_links_become_critiques() -> None:
    xml = """<rss><channel>
      <item><title>Good</title><link>https://site/good</link></item>
      <item><title>Bad</title><link>javascript:alert(1)</link></item>
      <item><title>Audio only</title><enclosure url="data:text/html,x"/></item>
    </channel></rss>"""
    assert [c.title for c in feeds.parse_feed(xml, Source("Pod", Kind.PODCAST, "https://pod"))] == ["Good"]


def test_non_latin_titles_are_not_all_alike() -> None:
    from filcritique.resolve import _squash, _title_matches, same_person
    from filcritique.text import fold
    from filcritique.wikidata import FilmRecord
    assert fold("L’Été  meurtrier") == "l ete meurtrier" and fold("是枝裕和") == "是枝裕和"
    assert not _title_matches(FilmRecord("Q1", "花样年华"), {_squash("東京物語")})
    assert _title_matches(FilmRecord("Q2", "東京物語"), {_squash("東京物語")})
    assert not same_person("王家卫", "是枝裕和") and same_person("Bong Joon Ho", "Bong Joon-ho")


def test_sources_file_is_read_again_when_it_changes(tmp_path: Path) -> None:
    import os
    from fastapi.testclient import TestClient
    from filcritique.web import create_app
    path = tmp_path / "sources.toml"
    path.write_text('[[source]]\nname = "One"\nkind = "text"\nfeed = "https://one"\n', encoding="utf-8")
    client = TestClient(create_app(tmp_path / "t.db", path, admin=False, refresh=False, posters=False))
    assert "One" in client.get("/sources").text
    path.write_text('[[source]]\nname = "Two"\nkind = "text"\nfeed = "https://two"\n', encoding="utf-8")
    os.utime(path, (1, 1))  # a different modification time, however fast the test runs
    page = client.get("/sources").text
    assert "Two" in page and "One" not in page


@pytest.mark.parametrize(("feed_fails", "wikidata_fails", "status"), [
    (False, False, 0), (True, False, tools.INCOMPLETE), (False, True, tools.INCOMPLETE)])
def test_fetch_tells_the_scheduler_what_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, feed_fails: bool,
                                               wikidata_fails: bool, status: int) -> None:
    """Its exit status is all cron sees. What could be read is saved either way."""
    (tmp_path / "s.toml").write_text(
        '[[source]]\nname = "A"\nkind = "text"\nfeed = "https://a"\n'
        '[[source]]\nname = "B"\nkind = "text"\nfeed = "https://b"\n', encoding="utf-8")

    def fetch(source: Source, fetch: object = None) -> list[Critique]:
        if feed_fails and source.name == "A":
            raise http.FetchError("https://a: HTTP 503", 503)
        return [Critique(f"https://{source.name}/1", source.name, Kind.TEXT, "« Un film » de Jean Dupont")]

    def query(q: str) -> list[dict[str, str]]:
        if wikidata_fails:
            raise wikidata.WikidataError("down")
        return []

    monkeypatch.setattr(feeds, "fetch_source", fetch)
    refresh = service.refresh
    monkeypatch.setattr(service, "refresh", lambda store, sources: refresh(store, sources, query))
    db = tmp_path / "t.db"
    assert tools.main(["--db", str(db), "--sources", str(tmp_path / "s.toml"), "fetch"]) == status
    store = Store(db)
    assert len(store.critiques()) == (1 if feed_fails else 2)
    store.close()
