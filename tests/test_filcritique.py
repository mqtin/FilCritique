from __future__ import annotations

from pathlib import Path

import pytest

from filcritique import cli, feeds, http, letterboxd
from filcritique.db import Store
from filcritique.matching import match
from filcritique.models import Critique, Film, Kind, Source

FIX = Path(__file__).parent / "fixtures"
PODCAST = Source("Pod", Kind.PODCAST, "https://pod.example.com/rss")
YOUTUBE = Source("Tube", Kind.VIDEO, "https://www.youtube.com/feeds/videos.xml?channel_id=UC1")


def fixture(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


# letterboxd

def test_rss_gives_diary_entries_and_skips_lists() -> None:
    entries = letterboxd.parse_rss(fixture("letterboxd_rss.xml"))
    assert [e.film.slug for e in entries] == ["dune-2021", "secrets-lies"]
    dune = entries[0]
    assert dune.film == Film("dune-2021", "Dune", 2021, 438631)
    assert (dune.watched, dune.rating, dune.liked, dune.rewatch) == ("2026-12-12", 4.5, True, True)
    assert entries[1].film.title == "Secrets & Lies" and entries[1].rating is None


def test_favourites_only_from_their_section() -> None:
    films = letterboxd.parse_favourites(fixture("letterboxd_profile.html"))
    assert films == [Film("high-and-low", "High and Low", 1963), Film("burning-2018", "Burning", 2018),
                     Film("secrets-lies", "Secrets & Lies", 1996)]


def test_watchlist_stops_at_empty_page() -> None:
    pages = {"https://letterboxd.com/u/watchlist/page/1/": fixture("letterboxd_profile.html"),
             "https://letterboxd.com/u/watchlist/page/2/": "<html></html>"}
    films = letterboxd.watchlist("u", pages=5, fetch=pages.__getitem__)
    assert [f.slug for f in films] == ["high-and-low", "burning-2018", "secrets-lies", "rocky-ii"]


# feeds

def test_podcast_feed_falls_back_to_enclosure_and_strips_html() -> None:
    items = feeds.parse_feed(fixture("podcast.xml"), PODCAST)
    assert items[0].url == "https://cdn.example.com/ep120.mp3"
    assert items[0].published == "2026-12-08"
    assert items[0].summary == "We discuss Burning , and also mention High and Low."
    assert items[1].url == "https://pod.example.com/119" and items[1].kind is Kind.PODCAST


def test_youtube_atom_feed() -> None:
    [video] = feeds.parse_feed(fixture("youtube.xml"), YOUTUBE)
    assert video.url == "https://www.youtube.com/watch?v=abc123"
    assert (video.title, video.published, video.kind) == ("Why High and Low is a perfect film", "2026-11-30", Kind.VIDEO)
    assert video.summary == "Kurosawa's 1963 thriller."


def test_load_sources(tmp_path: Path) -> None:
    path = tmp_path / "s.toml"
    path.write_text('[[source]]\nname = "A"\nkind = "video"\nfeed = "https://x"\n', encoding="utf-8")
    assert feeds.load_sources(path) == [Source("A", Kind.VIDEO, "https://x")]
    path.write_text('[[source]]\nname = "A"\nkind = "radio"\nfeed = "https://x"\n', encoding="utf-8")
    with pytest.raises(ValueError):
        feeds.load_sources(path)


def test_example_sources_file_parses() -> None:
    assert feeds.load_sources(cli.DEFAULT_SOURCES) == []


# matching

def crit(title: str, summary: str = "") -> Critique:
    return Critique("https://x/1", "S", Kind.TEXT, title, summary=summary)


@pytest.mark.parametrize("title, film, expected", [
    ("Review: Burning", Film("burning-2018", "Burning", 2018), "auto"),
    ("Spoilers: SECRETS AND LIES revisited", Film("secrets-lies", "Secrets & Lies", 1996), "auto"),
    ("Amélie, twenty years on", Film("amelie", "Amelie", 2001), "auto"),
    ("Godfather Part II is better", Film("the-godfather-part-ii", "The Godfather Part II", 1974), "auto"),
    ("Burningham's new novel", Film("burning-2018", "Burning", 2018), None),
    ("Her", Film("her", "Her", 2013), None),  # short title: needs the year
    ("Her (2013)", Film("her", "Her", 2013), "auto"),
])
def test_title_match(title: str, film: Film, expected: str | None) -> None:
    assert match(crit(title), film) == expected


def test_summary_only_is_a_mention() -> None:
    assert match(crit("Ep. 120", "we also talk about High and Low"), Film("high-and-low", "High and Low", 1963)) == "mention"


# store

def test_matcher_never_overrides_manual_choices() -> None:
    store = Store(":memory:")
    film = Film("burning-2018", "Burning", 2018)
    store.upsert_film(film)
    store.upsert_film(Film("other", "Other"))
    c = crit("Review: Burning")
    store.add_critique(c)
    store.auto_link([film], [c])
    assert [m for _, m in store.critiques_for("burning-2018")] == ["auto"]

    store.set_link(c.url, "burning-2018", "rejected")
    store.auto_link([film], [c])
    assert store.critiques_for("burning-2018") == []

    store.set_link(c.url, "other", "manual")
    assert [m for _, m in store.critiques_for("other")] == ["manual"]


def test_upsert_keeps_real_title_over_slug_placeholder() -> None:
    store = Store(":memory:")
    store.upsert_film(Film("burning-2018", "Burning", 2018, 491584))
    store.upsert_film(Film("burning-2018", "burning-2018"))
    assert store.film("burning-2018") == Film("burning-2018", "Burning", 2018, 491584)


# cli

def test_film_slug_accepts_urls() -> None:
    assert cli.film_slug("https://letterboxd.com/film/dune-2021/") == "dune-2021"
    assert cli.film_slug("https://letterboxd.com/dave/film/dune-2021/3/") == "dune-2021"
    assert cli.film_slug("dune-2021") == "dune-2021"


def test_user_command_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    sources = tmp_path / "sources.toml"
    sources.write_text('[[source]]\nname = "Pod"\nkind = "podcast"\nfeed = "https://pod/rss"\n'
                       '[[source]]\nname = "Tube"\nkind = "video"\nfeed = "https://tube/feed"\n', encoding="utf-8")
    pages = {
        "https://pod/rss": fixture("podcast.xml"),
        "https://tube/feed": fixture("youtube.xml"),
        "https://letterboxd.com/someone/rss/": fixture("letterboxd_rss.xml"),
        "https://letterboxd.com/someone/": fixture("letterboxd_profile.html"),
    }
    monkeypatch.setattr("filcritique.http.get", pages.__getitem__)
    base = ["--db", str(tmp_path / "t.db"), "--sources", str(sources)]

    assert cli.main(base + ["fetch"]) == 0
    assert cli.main(base + ["user", "someone"]) == 0
    out = capsys.readouterr().out
    favourites = out.split("Favourites")[1]
    assert "Burning (2018)" in favourites and "Ep. 120 - Burning" in favourites
    assert "Why High and Low is a perfect film" in favourites
    assert "(mentioned)" in favourites  # High and Low, in the Burning episode's summary
    assert "1 film(s) without critique" in favourites  # Secrets & Lies


def test_user_command_survives_blocked_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    def fetch(url: str) -> str:
        if url.endswith("/rss/"):
            return fixture("letterboxd_rss.xml")
        raise http.FetchError(f"{url}: HTTP 403")

    monkeypatch.setattr("filcritique.http.get", fetch)
    assert cli.main(["--db", str(tmp_path / "t.db"), "user", "someone"]) == 0
    captured = capsys.readouterr()
    assert "Recently watched (2)" in captured.out and "skipping favourites" in captured.err
