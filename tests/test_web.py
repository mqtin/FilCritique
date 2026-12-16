from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakewikidata import fake
from filcritique import http, service
from filcritique.db import Store
from filcritique.models import About, Claim, Critique, Film, Kind
from filcritique.web import create_app

FIX = Path(__file__).parent / "fixtures"
HOST = "http://testserver"


def fixture(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


PAGES = {
    "https://pod/rss": fixture("podcast.xml"),
    "https://tube/feed": fixture("youtube.xml"),
    "https://letterboxd.com/someone/rss/": fixture("letterboxd_rss.xml"),
    "https://letterboxd.com/someone/": fixture("letterboxd_profile.html"),
    "https://letterboxd.com/someone/watchlist/": fixture("letterboxd_profile.html"),  # its poster grid
    "https://letterboxd.com/someone/films/": fixture("letterboxd_films.html"),
    "https://letterboxd.com/quiet/rss/": '<rss><channel><title>quiet</title></channel></rss>',
    "https://letterboxd.com/quiet/films/": fixture("letterboxd_films.html"),
}
SOURCES = r'''
[[source]]
name = "Pod"
kind = "podcast"
feed = "https://pod/rss"
[[source.rule]]
field = "title"
pattern = '^Ep\. \d+ - (?P<film>[^(]+?)(?: \((?P<director>[^)]+)\))?$'
[[source]]
name = "Tube"
kind = "video"
feed = "https://tube/feed"
[[source.rule]]
field = "title"
pattern = '^Why (?P<film>.+?) is a perfect film$'
'''


def fake_get(url: str) -> str:
    if url not in PAGES:
        raise http.FetchError(f"{url}: HTTP 404", 404)
    return PAGES[url]


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr("filcritique.http.get", fake_get)
    service.clear_cache()
    sources = tmp_path / "sources.toml"
    sources.write_text(SOURCES, encoding="utf-8")
    app = create_app(tmp_path / "t.db", sources, admin=True, refresh=False, query=fake(), posters=False)
    with TestClient(app, headers={"origin": HOST}) as c:
        yield c


def test_member_page_shows_both_kinds_of_links(client: TestClient) -> None:
    assert client.post("/admin/fetch").status_code == 200
    # a critique about Akira Kurosawa, the director of a film in the watchlist
    client.post("/admin/add", data={"url": "https://site/kurosawa", "source": "Site", "kind": "text",
                                    "title": "Kurosawa, the emperor", "director": "Akira Kurosawa"})
    page = client.get("/u/someone?tab=watchlist").text
    assert "Favourites" not in page
    assert "Ep. 120 - Burning (Lee Chang-dong)" in page  # about the film
    assert "Why High and Low is a perfect film" in page
    assert "About its director" in page and "Kurosawa, the emperor" in page
    assert "2 films without critiques yet" in page and "Secrets et Mensonges" in page


def test_film_and_director_pages(client: TestClient) -> None:
    client.post("/admin/fetch")
    film = client.get("/film/Q100").text
    assert "Burning" in film and "Lee Chang-dong" in film and "Ep. 120" in film
    client.post("/admin/link", data={"url": "https://pod.example.com/119", "about": "director", "ref": "Q4"})
    director = client.get("/director/Q4").text
    assert "Spike Jonze" in director and "Ep. 119 - Her" in director
    assert client.get("/director/Q999").status_code == 404


def test_home_lists_latest_linked_critiques(client: TestClient) -> None:
    client.post("/admin/fetch")
    home = client.get("/").text
    assert "Why High and Low is a perfect film" in home and 'href="/film/Q101"' in home


def test_queue_offers_wikidata_candidates(client: TestClient) -> None:
    client.post("/admin/fetch")
    admin = client.get("/admin").text
    assert "Ep. 119 - Her" in admin  # two films called "Her", nothing to choose between them
    assert "Her (2013, Spike Jonze)" in admin  # offered as a one-click choice
    r = client.post("/admin/link", data={"url": "https://pod.example.com/119", "about": "film",
                                         "ref": "https://letterboxd.com/film/her/"},
                    headers={"referer": f"{HOST}/admin"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin"
    assert "Ep. 119 - Her" in client.get("/film/Q103").text
    assert "Ep. 119 - Her" not in client.get("/admin").text
    client.post("/admin/unlink", data={"url": "https://pod.example.com/119", "about": "film", "ref": "Q103"})
    assert "Ep. 119 - Her" not in client.get("/film/Q103").text


def test_bad_reference_is_a_400(client: TestClient) -> None:
    client.post("/admin/fetch")
    r = client.post("/admin/link", data={"url": "https://pod.example.com/119", "about": "director", "ref": "Nobody Atall"})
    assert r.status_code == 400 and "no single director" in r.text


def test_ignore_takes_it_out_of_the_queue(client: TestClient) -> None:
    client.post("/admin/fetch")
    client.post("/admin/ignore", data={"url": "https://pod.example.com/119"})
    assert "Ep. 119 - Her" not in client.get("/admin").text


def test_cross_site_post_is_refused(client: TestClient) -> None:
    assert client.post("/admin/fetch", headers={"origin": "https://evil.example"}).status_code == 403


def test_admin_hidden_when_off(tmp_path: Path) -> None:
    app = create_app(tmp_path / "t.db", FIX.parent.parent / "sources.toml", admin=False, refresh=False, query=fake(), posters=False)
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
        raise http.FetchError(f"{url}: HTTP 403", 403)
    monkeypatch.setattr("filcritique.http.get", blocked)
    page = client.get("/u/someone?tab=watchlist")
    assert page.status_code == 200 and "did not let us read this part" in page.text


def test_pages_render_and_send_csp(client: TestClient) -> None:
    client.post("/admin/fetch")
    for path in ("/", "/sources", "/admin", "/admin?source=Pod", "/healthz", "/static/style.css"):
        assert client.get(path).status_code == 200, path
    assert "default-src 'none'" in client.get("/").headers["content-security-policy"]


def test_several_candidates_and_typed_films_in_one_go(client: TestClient) -> None:
    client.post("/admin/fetch")
    r = client.post("/admin/link", data={"url": "https://pod.example.com/119", "pick": ["film:Q103", "director:Q2"],
                                         "about": "film", "ref": "burning-2018, Q102"})
    assert r.status_code == 200
    for path in ("/film/Q103", "/film/Q100", "/film/Q102", "/director/Q2"):
        assert "Ep. 119 - Her" in client.get(path).text, path
    assert client.post("/admin/link", data={"url": "https://pod.example.com/119"}).status_code == 400


def test_partly_linked_queue(client: TestClient, tmp_path: Path) -> None:
    client.post("/admin/fetch")
    # the metadata names two films; only one gets linked
    client.post("/admin/add", data={"url": "https://site/two", "source": "Site", "kind": "text", "title": "Two films",
                                    "film": "Q100"})
    store = Store(tmp_path / "t.db")
    store.set_claims("https://site/two", [Claim(About.FILM, "Burning"), Claim(About.FILM, "Her")])
    store.commit()
    store.close()
    page = client.get("/admin?queue=partly").text
    assert "Two films" in page and "Links are complete" in page
    client.post("/admin/complete", data={"url": "https://site/two"})
    assert "Two films" not in client.get("/admin?queue=partly").text


def test_relink_asks_for_confirmation_first(client: TestClient) -> None:
    page = client.get("/admin").text
    assert "<details" in page and "Yes, link everything again" in page and "Your own choices" in page


def test_tabs_recent_and_watchlist(client: TestClient) -> None:
    client.post("/admin/fetch")
    recent = client.get("/u/someone").text
    assert '<a href="/u/someone?tab=recent" aria-current="page">Recently watched</a>' in recent
    assert "Dune" in recent and "Rocky II" not in recent
    watchlist = client.get("/u/someone?tab=watchlist").text
    assert 'aria-current="page">Watchlist</a>' in watchlist and "Rocky II" in watchlist and "Dune" not in watchlist


def test_header_has_fil(client: TestClient) -> None:
    assert '<a href="/" aria-current="page">Fil</a>' in client.get("/").text
    assert '<a href="/sources" aria-current="page">Sources</a>' in client.get("/sources").text


def test_films_tab_puts_liked_films_first(client: TestClient) -> None:
    client.post("/admin/fetch")
    page = client.get("/u/someone?tab=films").text
    assert 'aria-current="page">Films</a>' in page and "Liked films first" in page
    # Burning (liked, 5/5) and Her (liked) before High and Low (4/5, not liked)
    assert page.index("Burning") < page.index("Entre le ciel")  # among the films with critiques
    assert "1 film without critiques yet" in page and 'Her</a> <span class="liked" title="liked">♥</span>' in page
    assert "5/5, liked" in page and "4/5" in page


def test_empty_diary_opens_the_films_tab(client: TestClient) -> None:
    page = client.get("/u/quiet").text
    assert 'aria-current="page">Films</a>' in page and "Liked films first" in page


def test_search_finds_films_and_directors(client: TestClient) -> None:
    client.post("/admin/fetch")
    page = client.get("/search?q=burn").text
    assert 'href="/film/Q100"' in page and "Ep. 120 - Burning" in page
    # by the Letterboxd slug (the title is the French one), and whatever the accents and case
    assert 'href="/film/Q101"' in client.get("/search?q=HIGH and low").text
    assert 'href="/film/Q101"' in client.get("/search?q=entre le ciel et l’énfer").text
    # directors of films with critiques
    page = client.get("/search?q=kurosawa").text
    assert 'href="/director/Q2"' in page and "Directors" in page


def test_search_without_results(client: TestClient) -> None:
    client.post("/admin/fetch")
    page = client.get("/search?q=dune").text  # in the fake Wikidata, but no critique about it
    assert "No film or director with critiques matches" in page and 'href="/film/Q108"' not in page
    assert "Type a film or a director" in client.get("/search").text
    assert 'name="q"' in client.get("/").text  # the box is in the header


def test_fold() -> None:
    from filcritique.db import fold
    assert fold("L’Été  meurtrier") == "l ete meurtrier"
    assert fold("Kōji Wakamatsu") == "koji wakamatsu"
    assert fold("high-and-low") == "high and low"


def test_search_puts_word_starts_first(tmp_path: Path) -> None:
    store = Store(":memory:")
    for i, title in enumerate(["L'Atalante", "La Balade sauvage", "Clara"]):
        store.upsert_film(Film(f"Q{i}", title, slug=title.lower().replace("'", "")))
        store.add_critique(Critique(f"https://c/{i}", "S", Kind.TEXT, title))
        store.link_film(f"https://c/{i}", f"Q{i}", "manual")
    # the title starting with it, then the others: "latalante", the slug, does not count as starting with "la"
    assert [f.title for f in store.search_films("la")] == ["La Balade sauvage", "Clara", "L'Atalante"]


def test_unticked_sources_disappear_from_every_page(client: TestClient) -> None:
    client.post("/admin/fetch")
    sources = client.get("/sources").text
    assert sources.count('name="show"') == 2 and sources.count(" checked") == 2
    client.post("/sources", data={"show": ["Pod"]})  # Tube unticked
    assert 'value="Tube"' in client.get("/sources").text
    assert client.get("/sources").text.count(" checked") == 1
    home = client.get("/").text
    assert "Why High and Low is a perfect film" not in home and "Ep. 120" in home
    assert "Why High and Low" not in client.get("/film/Q101").text
    assert "High and Low" not in client.get("/search?q=high").text
    assert "Why High and Low" not in client.get("/u/someone?tab=watchlist").text
    client.post("/sources", data={"show": ["Pod", "Tube"]})  # every source again: no cookie left
    assert "hidden_sources" not in client.cookies
    assert "Why High and Low is a perfect film" in client.get("/").text


def test_film_card_shows_a_few_critiques_and_the_rest_on_demand(client: TestClient) -> None:
    for i in range(5):
        client.post("/admin/add", data={"url": f"https://site/burning-{i}", "source": "Site", "kind": "text",
                                        "title": f"Burning, take {i}", "date": f"2020-01-0{i + 1}", "film": "Q100"})
    page = client.get("/search?q=burning").text
    assert page.count('class="critique"') == 5
    shown, rest = page.split('<details class="more">')
    assert shown.count('class="critique"') == 3 and "2 more critiques" in rest
    assert "Burning, take 4" in shown and "Burning, take 0" in rest  # newest first
    assert "<details" not in client.get("/film/Q100").text  # a film's own page shows everything


def test_sources_show_a_flag_and_name_youtube(client: TestClient, tmp_path: Path) -> None:
    page = client.get("/sources").text
    assert page.count('class="flag"') == 2 and 'aria-label="Français"' in page
