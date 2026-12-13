from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from filcritique import http, service
from filcritique.web import create_app, film_slug

FIX = Path(__file__).parent / "fixtures"
HOST = "http://testserver"


def fixture(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


PAGES = {
    "https://pod/rss": fixture("podcast.xml"),
    "https://tube/feed": fixture("youtube.xml"),
    "https://letterboxd.com/someone/rss/": fixture("letterboxd_rss.xml"),
    "https://letterboxd.com/someone/": fixture("letterboxd_profile.html"),
    "https://letterboxd.com/someone/watchlist/page/1/": "<html></html>",
}


def fake_get(url: str) -> str:
    if url not in PAGES:
        raise http.FetchError(f"{url}: HTTP 404")
    return PAGES[url]


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr("filcritique.http.get", fake_get)
    service.clear_cache()
    sources = tmp_path / "sources.toml"
    sources.write_text('[[source]]\nname = "Pod"\nkind = "podcast"\nfeed = "https://pod/rss"\n'
                       '[[source]]\nname = "Tube"\nkind = "video"\nfeed = "https://tube/feed"\n', encoding="utf-8")
    app = create_app(tmp_path / "t.db", sources, admin=True, refresh=False)
    with TestClient(app, headers={"origin": HOST}) as c:
        yield c


def test_member_page_shows_critiques_by_section(client: TestClient) -> None:
    assert client.post("/admin/fetch").status_code == 200
    page = client.get("/u/someone").text
    favourites = page.split("Favourites")[1].split("Watchlist")[0]
    assert "Ep. 120 - Burning" in favourites and "Why High and Low is a perfect film" in favourites
    assert "mentioned in passing" in favourites  # High and Low, in the Burning episode's summary
    assert "1 film without critiques yet" in favourites and "Secrets &amp; Lies" in favourites


def test_home_lists_latest_linked_critiques(client: TestClient) -> None:
    client.post("/admin/fetch")
    client.get("/u/someone")  # makes the films known, so the matcher can link them
    home = client.get("/").text
    assert "Why High and Low is a perfect film" in home and 'href="/film/high-and-low"' in home


def test_manual_link_and_unlink(client: TestClient) -> None:
    client.post("/admin/fetch")
    assert "Ep. 119 - Her" in client.get("/admin").text  # "Her" is not a known film yet: waits for one
    r = client.post("/admin/link", data={"url": "https://pod.example.com/119", "film": "https://letterboxd.com/film/her/"},
                    headers={"referer": f"{HOST}/admin"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin"
    assert "Ep. 119 - Her" in client.get("/film/her").text
    assert "Ep. 119 - Her" not in client.get("/admin").text
    client.post("/admin/unlink", data={"url": "https://pod.example.com/119", "film": "her"})
    assert "Ep. 119 - Her" not in client.get("/film/her").text


def test_ignore_takes_it_out_of_the_queue(client: TestClient) -> None:
    client.post("/admin/fetch")
    client.post("/admin/ignore", data={"url": "https://pod.example.com/119"})
    assert "Ep. 119 - Her" not in client.get("/admin").text


def test_add_critique_by_hand(client: TestClient) -> None:
    client.post("/admin/add", data={"url": "https://site/dune", "source": "Site", "kind": "text",
                                    "title": "Dune, reviewed", "film": "dune-2021"})
    assert "Dune, reviewed" in client.get("/film/dune-2021").text
    page = client.get("/u/someone").text  # the RSS now gives the film its title and poster
    assert "Dune, reviewed" in page and 'src="https://a.ltrbxd.com/dune.jpg"' in page


def test_cross_site_post_is_refused(client: TestClient) -> None:
    r = client.post("/admin/fetch", headers={"origin": "https://evil.example"})
    assert r.status_code == 403


def test_admin_hidden_when_off(tmp_path: Path) -> None:
    app = create_app(tmp_path / "t.db", FIX.parent.parent / "sources.toml", admin=False, refresh=False)
    with TestClient(app, headers={"origin": HOST}) as c:
        assert c.get("/admin").status_code == 404
        assert c.post("/admin/fetch").status_code == 404
        assert "Curate" not in c.get("/").text


def test_member_errors(client: TestClient) -> None:
    assert client.get("/u/bad%20name").status_code == 404
    assert client.get("/u/nobody").status_code == 404
    assert client.get("/member", params={"u": "https://letterboxd.com/someone/"}, follow_redirects=False
                      ).headers["location"] == "/u/someone"


def test_blocked_profile_still_shows_diary(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(url: str) -> str:
        if url.endswith("/rss/"):
            return fixture("letterboxd_rss.xml")
        raise http.FetchError(f"{url}: HTTP 403")
    monkeypatch.setattr("filcritique.http.get", blocked)
    page = client.get("/u/someone")
    assert page.status_code == 200 and "did not let us read this part" in page.text


def test_pages_render_and_send_csp(client: TestClient) -> None:
    for path in ("/", "/sources", "/admin", "/healthz", "/static/style.css"):
        r = client.get(path)
        assert r.status_code == 200, path
    assert "default-src 'none'" in client.get("/").headers["content-security-policy"]


def test_film_slug() -> None:
    assert film_slug("https://letterboxd.com/film/dune-2021/") == "dune-2021"
    assert film_slug("https://letterboxd.com/dave/film/dune-2021/3/") == "dune-2021"
    assert film_slug("dune-2021") == "dune-2021"
    assert film_slug("<script>") is None
