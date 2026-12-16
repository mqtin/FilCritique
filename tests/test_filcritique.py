from __future__ import annotations

from pathlib import Path

import pytest

from fakewikidata import fake
from filcritique import extract, feeds, letterboxd, linker, posters, wikidata
from filcritique.db import Store
from filcritique.models import About, Claim, Critique, Film, Kind, Person, Rule, Source
from filcritique.resolve import pick_film, resolve, same_person
from filcritique.wikidata import FilmRecord

FIX = Path(__file__).parent / "fixtures"
SOURCES = {s.name: s for s in feeds.load_sources(Path(__file__).parent.parent / "sources.toml")}
PODCAST = Source("Pod", Kind.PODCAST, "https://pod.example.com/rss")
YOUTUBE = Source("Tube", Kind.VIDEO, "https://www.youtube.com/feeds/videos.xml?channel_id=UC1")


def fixture(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


# letterboxd

def test_rss_gives_diary_entries_and_skips_lists() -> None:
    entries = letterboxd.parse_rss(fixture("letterboxd_rss.xml"))
    assert [e.film.slug for e in entries] == ["dune-2021", "secrets-lies"]
    dune = entries[0]
    assert dune.film == Film("lb:dune-2021", "Dune", 2021, "dune-2021", 438631, "https://a.ltrbxd.com/dune.jpg")
    assert (dune.watched, dune.rating, dune.liked, dune.rewatch) == ("2026-12-12", 4.5, True, True)
    assert entries[1].film.title == "Secrets & Lies" and entries[1].rating is None


def test_watchlist_stops_at_empty_page() -> None:
    pages = {"https://letterboxd.com/u/watchlist/": fixture("letterboxd_profile.html"),
             "https://letterboxd.com/u/watchlist/page/2/": "<html></html>"}
    films = letterboxd.watchlist("u", pages=5, fetch=pages.__getitem__)
    assert [f.slug for f in films] == ["high-and-low", "burning-2018", "secrets-lies", "rocky-ii"]


# feeds: metadata only

def test_podcast_feed_keeps_episode_notes() -> None:
    items = feeds.parse_feed(fixture("podcast.xml"), PODCAST)
    assert items[0].url == "https://cdn.example.com/ep120.mp3"
    assert items[0].published == "2026-12-08"
    assert items[0].summary == "We discuss Burning , and also mention High and Low."


def test_text_feed_never_keeps_the_text() -> None:
    text = Source("Blog", Kind.TEXT, "https://b/rss")
    item = feeds.parse_feed(fixture("podcast.xml"), text)[0]
    assert item.summary == ""  # a text's feed description is the start of the article


def test_youtube_atom_feed() -> None:
    [video] = feeds.parse_feed(fixture("youtube.xml"), YOUTUBE)
    assert video.url == "https://www.youtube.com/watch?v=abc123"
    assert (video.title, video.published, video.kind) == ("Why High and Low is a perfect film", "2026-11-30", Kind.VIDEO)


def test_wordpress_reads_titles_and_categories_not_content() -> None:
    source = Source("RV", Kind.TEXT, "https://rv.example", format="wordpress")
    pages = {"https://rv.example/wp-json/wp/v2/categories?per_page=100&page=1&_fields=id,name": fixture("wp_categories.json"),
             "https://rv.example/wp-json/wp/v2/posts?per_page=50&page=1&_fields=date,link,title,categories":
                 fixture("wp_posts.json")}
    [batch] = list(feeds.wordpress_pages(source, pages=None, fetch=pages.__getitem__))
    assert batch[0].title == "« Burning » de Lee Chang-dong : Bouquet volcanique"
    assert batch[0].categories == ["Critique"] and batch[0].published == "2026-12-09"
    assert batch[1].title == "Interview d’Akira Kurosawa : « La porte »"


def test_sources_file_rules_compile() -> None:
    assert {"La Gêne occasionnée", "Microciné", "Le Rayon Vert"} <= set(SOURCES)


def test_bad_rule_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "s.toml"
    path.write_text('[[source]]\nname="A"\nkind="text"\nfeed="https://x"\n[[source.rule]]\nfield="title"\npattern="(?P<x>.+)"\n',
                    encoding="utf-8")
    with pytest.raises(ValueError, match="no \\(\\?P<film>"):
        feeds.load_sources(path)


# extraction: the real rules of sources.toml on real titles

def claims_of(source: str, title: str, description: str = "", published: str = "2026-01-01") -> list[str]:
    critique = Critique("u", source, SOURCES[source].kind, title, published, description)
    return [str(c) for c in extract.claims(critique, SOURCES[source])]


@pytest.mark.parametrize("title, description, expected", [
    ("Episode 80 : Mickey 17", 'Critique cinéma par François Bégaudeau du film "Mickey 17" de Bong Joon-ho. Dans les années…',
     ["film Mickey 17 (Bong Joon-ho)"]),
    ("Episode 5 : Joker", "", ["film Joker"]),
    ("Episode 44 : Les Passagers de la nuit / Il buco", "", ["film Les Passagers de la nuit", "film Il buco"]),
])
def test_gene_occasionnee_rules(title: str, description: str, expected: list[str]) -> None:
    assert claims_of("La Gêne occasionnée", title, description) == expected


def test_gene_occasionnee_skips_books() -> None:
    c = Critique("u", "La Gêne occasionnée", Kind.PODCAST, "Episode 77 : Bristol",
                 summary='Critique littéraire par François Bégaudeau du roman "Bristol" de Jean Echenoz.')
    assert extract.skipped(c, SOURCES["La Gêne occasionnée"])


@pytest.mark.parametrize("title, expected", [
    ("Annette (Leos Carax) feat. Judith Langendorff", ["film Annette (Leos Carax)"]),
    ("Les Bonnes intentions - Ep. 4 - White dog (Samuel Fuller)", ["film White dog (Samuel Fuller)"]),
    ("TVB 19 - Merci d'être venu (Alain Cavalier) & Paper Tiger (James Gray)",
     ["film Merci d'être venu (Alain Cavalier)", "film Paper Tiger (James Gray)"]),
    # "X feat.": a film or a director, both are asked (the linker keeps what Wikidata finds)
    ("Sam Raimi feat. Nico Prat", ["film Sam Raimi", "director Sam Raimi"]),
    ("Fellini / Pasolini feat. Anne-Violaine Houcke",
     ["film Fellini", "film Pasolini", "director Fellini", "director Pasolini"]),
    ("EN SALLES - Mikio Naruse feat. Emmanuel Atlan", ["film Mikio Naruse", "director Mikio Naruse"]),
    ("Uncut Gems feat. Nicolas Moreno & Séverine Danflous", ["film Uncut Gems", "director Uncut Gems"]),
    ("Jeanne Dielman, 23, quai du commerce, 1080 Bruxelles feat. Corinne Maury",
     ["film Jeanne Dielman, 23, quai du commerce, 1080 Bruxelles",
      "director Jeanne Dielman, 23, quai du commerce, 1080 Bruxelles"]),
    ("Festival Microciné 2023 - Mandingo feat. Nicolas Tellop", ["film Mandingo", "director Mandingo"]),
    ("Mehdi Benallal, cinéaste", ["director Mehdi Benallal"]),
    ("Céline Rouzet, cinéaste (140 km à l'ouest du paradis)",
     ["director Céline Rouzet", "film 140 km à l'ouest du paradis (Céline Rouzet)"]),
    ("#12 Cycle Hong Sangsoo - Ha Ha Ha feat. Jérémy Quicke", ["film Ha Ha Ha (Hong Sangsoo)"]),
    ("Fabio Frizzi, compositeur", []),
    ("Trump, l’IA et le cinéma : quel avenir pour l’humain ? feat. David da Silva",
     ["film Trump, l’IA et le cinéma : quel avenir pour l’humain ?"]),  # finds nothing: stays in the queue
])
def test_microcine_rules(title: str, expected: list[str]) -> None:
    assert claims_of("Microciné", title) == expected


def test_chapters_from_a_description() -> None:
    assert extract.chapters("00:15 : Aprile (Nanni Moretti)\n1:27:07 : Digger (A. G. Iñárritu)\nAbonnez-vous !") == [
        "Aprile (Nanni Moretti)", "Digger (A. G. Iñárritu)"]
    assert extract.chapters("Rendez-vous à 20:30 au cinéma") == []  # one time is not a list of chapters


def test_microcine_chapters_one_film_each() -> None:
    description = ('00:15 : "L\'Argent de poche" (François Truffaut) et discussion autour des revendications\n'
                   "12:25 : Écrire la vie : Annie Ernaux racontée par des lycéennes et des lycéens (Claire Simon)\n"
                   "48:42 : Aprile (Nanni Moretti)\n1:27:07 : Digger (Alejandro Gonzales Iñárritu)")
    assert claims_of("Microciné", "La Bande des 4 - Episode 14 (Claire Simon, Nanni Moretti, Alejandro Iñárritu)",
                     description) == [
        "film L'Argent de poche (François Truffaut)",
        "film Écrire la vie : Annie Ernaux racontée par des lycéennes et des lycéens (Claire Simon)",
        "film Aprile (Nanni Moretti)", "film Digger (Alejandro Gonzales Iñárritu)"]


def test_poorer_listing_keeps_what_is_known() -> None:
    store = Store(":memory:")
    store.add_critique(Critique("https://y/1", "S", Kind.VIDEO, "T", "2024-05-01", "00:01 A (B) 00:02 C (D)"))
    store.set_claims("https://y/1", [])
    store.add_critique(Critique("https://y/1", "S", Kind.VIDEO, "T"))  # the channel list: title only
    kept = store.critique("https://y/1")
    assert kept is not None and (kept.published, kept.summary) == ("2024-05-01", "00:01 A (B) 00:02 C (D)")
    assert store.critiques(unprocessed_only=True) == []  # nothing changed: not extracted again


def test_microcine_chapters() -> None:
    description = ("00:00:15 Introduction et présentation des intervenants 00:01:32 Les Braves (Coward) de Lukas Dhont "
                   "00:30:27 15/18 de Cédric Kahn 02:06:26 Conclusion et générique")
    assert claims_of("Microciné", "La Bande des 4 - L'Arabe / Gabin / Coward / 15/18", description) == [
        "film Les Braves (Lukas Dhont)", "film 15/18 (Cédric Kahn)"]


@pytest.mark.parametrize("title, expected", [
    ("« Eruption » de Pete Ohs : Bouquet volcanique", ["film Eruption (Pete Ohs)"]),
    ("« Tardes de soledad » d’Albert Serra : La vie ne pèse rien", ["film Tardes de soledad (Albert Serra)"]),
    ("« On vous croit » de Charlotte Devillers et Arnaud Dufeys : Les gueules de l’emploi",
     ["film On vous croit (Charlotte Devillers et Arnaud Dufeys)"]),
    ("Interview d’Albert Serra : « La porte d’entrée, c’est l’organicité »", ["director Albert Serra"]),
    ("Entretien avec Claude Schmitz pour « Sainte-Marie-aux-Mines »",
     ["film Sainte-Marie-aux-Mines (Claude Schmitz)", "director Claude Schmitz"]),
    ("Que faire des chefs-d’œuvre supposément misogynes de l’histoire du cinéma ?", []),
    ("« Tenet » : La croix de Christopher Nolan", ["film Tenet"]),
    ("À partir de « Monsieur Verdoux » : Une trinité de l’obscénité", ["film Monsieur Verdoux"]),
    ("« Anomalisa » & « Her » : Le chant des sirènes contemporaines", ["film Anomalisa", "film Her"]),
    ("« L’Heure de la sortie » : Interview avec Sébastien Marnier", ["film L’Heure de la sortie (Sébastien Marnier)"]),
    ("Être au monde dans le cinéma d’Abdellatif Kechiche : De la lutte des classes", ["director Abdellatif Kechiche"]),
    ("« Advenir » ou les secrets enfouis du cinéma de M. Night Shyamalan", ["film Advenir", "director M. Night Shyamalan"]),
    ("Jean-Luc Godard : Révolution dans la révolution", ["director Jean-Luc Godard"]),
    ("« Au Poste ! » de Quentin Dupieux : L’insupportable Présent", ["film Au Poste ! (Quentin Dupieux)"]),
])
def test_rayon_vert_rules(title: str, expected: list[str]) -> None:
    assert claims_of("Le Rayon Vert", title) == expected


def test_default_rules_for_sources_without_any() -> None:
    plain = Source("Blog", Kind.TEXT, "https://b")

    def names(title: str) -> list[str]:
        return [str(c) for c in extract.claims(Critique("u", "Blog", Kind.TEXT, title), plain)]
    assert names("« Burning » de Lee Chang-dong : la colère") == ["film Burning (Lee Chang-dong)"]
    assert names("Review: Her (2013)") == ["film Her (2013)"]
    assert names("Why we love her") == []


# Wikidata spellings and decisions

def test_variants() -> None:
    assert "À son image" in wikidata.variants("A son image")
    assert "Avatar : La voie de l'eau" in wikidata.variants("Avatar. La voie de l’eau")
    assert "Spider-Man: Brand New Day" in wikidata.variants("Spider-Man : Brand New Day")
    assert {"Les Braves", "Coward"} <= set(wikidata.variants("Les Braves (Coward)"))
    assert "Pacifiction" in wikidata.search_forms("Pacifiction - Tourment sur les îles")
    assert "Down by Law" in wikidata.variants("Down By Law")


def test_same_person() -> None:
    assert same_person("Bong Joon-ho", "Bong Joon Ho")
    assert same_person("Fuller", "Samuel Fuller")
    assert same_person("S. Baker", "Sean Baker")
    assert same_person("Julia Ducourneau", "Julia Ducournau")  # a typo in the critique's title
    assert not same_person("Sean Penn", "Sean Baker")


def rec(qid: str, label: str, year: int, director: str, links: int = 5) -> FilmRecord:
    return FilmRecord(qid, label, year, directors=[Person("Q" + director, director)], sitelinks=links, labels={label})


def test_pick_film_rules() -> None:
    fuller, quebec = rec("Q1", "White Dog", 1982, "Samuel Fuller", 30), rec("Q2", "White Dog", 2022, "Anaïs B", 4)
    assert pick_film(Claim(About.FILM, "White dog", "Samuel Fuller"), [quebec, fuller], fuzzy=False) is fuller
    assert pick_film(Claim(About.FILM, "White dog", "Someone Else"), [quebec, fuller], fuzzy=False) is None
    assert pick_film(Claim(About.FILM, "White dog", year=2022), [quebec, fuller], fuzzy=False) is quebec
    assert pick_film(Claim(About.FILM, "White dog", published=2023), [quebec, fuller], fuzzy=False) is quebec
    # no hint: the far better known one; two alike: nobody decides
    assert pick_film(Claim(About.FILM, "White dog"), [quebec, fuller], fuzzy=False) is fuller
    assert pick_film(Claim(About.FILM, "White dog"), [quebec, rec("Q3", "White Dog", 1990, "X", 5)], fuzzy=False) is None


def test_resolve_against_fake_wikidata() -> None:
    claims = [Claim(About.FILM, "White dog", "Samuel Fuller"), Claim(About.FILM, "Ha Ha Ha", "Hong Sangsoo"),
              Claim(About.DIRECTOR, "Koji Wakamatsu"), Claim(About.DIRECTOR, "Mehdi Benallal"),
              Claim(About.FILM, "Joker", published=2019), Claim(About.FILM, "Nothing like it")]
    results = resolve(claims, fake())
    assert [r.film.qid if r.film else r.person.qid if r.person else None for r in results] == [
        "Q105", "Q104", "Q6", "Q10", "Q110", None]


# store and linker

def test_link_pipeline_and_manual_choices() -> None:
    store = Store(":memory:")
    source = Source("RV", Kind.TEXT, "https://rv", rules=(
        Rule("title", r"«\s*(?P<film>[^»]+?)\s*»\s*de\s*(?P<director>[^:]+?)\s*:"),
        Rule("title", r"^Portrait de (?P<person>[^:]+?)\s*:")))
    a = Critique("https://rv/a", "RV", Kind.TEXT, "« Burning » de Lee Chang-dong : la colère", "2018-09-01")
    b = Critique("https://rv/b", "RV", Kind.TEXT, "Portrait de Lee Chang-dong : poète", "2020-01-01")
    for c in (a, b):
        store.add_critique(c)
    query = fake()
    report = linker.link(store, [source], store.critiques(), query)
    assert report.linked == 2
    assert [c.url for c in store.critiques_about_film("Q100")] == ["https://rv/a"]
    assert [c.url for c in store.critiques_about_person("Q1")] == ["https://rv/b"]
    burning = store.film("Q100")
    assert burning is not None and [p.name for p in burning.directors] == ["Lee Chang-dong"]

    store.link_film(a.url, "Q100", "rejected")  # a person said no: relinking keeps it out
    asked = len(query.queries)
    linker.link(store, [source], store.critiques(), query)
    assert store.critiques_about_film("Q100") == []
    assert len(query.queries) == asked  # Wikidata's answers are cached


def test_identify_letterboxd_films_and_merge() -> None:
    store = Store(":memory:")
    store.upsert_film(Film("lb:mickey-17", "Mickey 17", 2025, "mickey-17", poster="p.jpg"))
    store.add_critique(Critique("https://x", "S", Kind.TEXT, "t"))
    store.link_film("https://x", "lb:mickey-17", "manual")
    films = linker.identify_films(store, [Film("lb:mickey-17", "Mickey 17", 2025, "mickey-17", 696506, "p.jpg"),
                                          Film("lb:unknown", "Unknown", 2026, "unknown")], fake())
    assert [f.id for f in films] == ["Q102", "lb:unknown"]
    assert films[0].poster == "p.jpg" and [p.name for p in films[0].directors] == ["Bong Joon-ho"]
    assert [c.url for c in store.critiques_about_film("Q102")] == ["https://x"]  # the link moved with it
    assert store.film("lb:mickey-17") is None


def test_references_typed_in_curation() -> None:
    store = Store(":memory:")
    query = fake()
    assert linker.film_for_reference(store, "https://letterboxd.com/film/burning-2018/", query).id == "Q100"
    assert linker.film_for_reference(store, "Q103", query).title == "Her"
    assert linker.film_for_reference(store, "not-on-wikidata", query).id == "lb:not-on-wikidata"
    assert linker.person_for_reference(store, "Hong Sangsoo", query).qid == "Q5"
    with pytest.raises(linker.BadReference):
        linker.film_for_reference(store, "<script>", query)


def test_posters_from_letterboxd_film_pages() -> None:
    store = Store(":memory:")
    store.upsert_film(Film("Q100", "Burning", 2018, "burning-2018"))
    store.upsert_film(Film("Q101", "High and Low", 1963, "high-and-low"))
    store.upsert_film(Film("Q103", "Her", 2013, "her", poster="https://a.ltrbxd.com/her.jpg"))
    pages = {"https://letterboxd.com/film/burning-2018/":
             '<meta property="og:image" content="https://a.ltrbxd.com/resized/burning.jpg?v=1&amp;x=2">'}

    def fetch(url: str) -> str:
        if url not in pages:
            raise letterboxd.http.FetchError(f"{url}: HTTP 404", 404)
        return pages[url]
    assert store.posters_wanted() == ["burning-2018", "high-and-low"]  # "her" has one
    assert posters.fill(store, ["burning-2018", "high-and-low", "her"], fetch, pause=0) == 1
    burning = store.film("Q100")
    assert burning is not None and burning.poster == "https://a.ltrbxd.com/resized/burning.jpg?v=1&x=2"
    assert store.posters_wanted() == []  # the page without a poster is not asked again this month


def test_wikidata_error_keeps_the_answers_already_received(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linker, "CHUNK", 1)
    store = Store(":memory:")
    source = Source("RV", Kind.TEXT, "https://rv", rules=(Rule("title", r"^(?P<film>[^:]+?)\s*:"),))
    for i, title in enumerate(["Burning : a", "Her : b"]):
        store.add_critique(Critique(f"https://rv/{i}", "RV", Kind.TEXT, title, "2019-01-01"))
    wikidata_ = fake()
    calls = 0

    def flaky(q: str) -> list[dict[str, str]]:
        nonlocal calls
        calls += 1
        if "Her" in q:
            raise wikidata.WikidataError("timed out")
        return wikidata_(q)
    report = linker.link(store, [source], store.critiques(), flaky)
    assert report.error == "timed out"
    cached = store.cached_claim(Claim(About.FILM, "Burning", published=2019))
    assert cached is not None and cached["film_id"] == "Q100"  # the first chunk's answer stays


def test_either_claims_keep_what_wikidata_found() -> None:
    store = Store(":memory:")
    source = Source("T", Kind.VIDEO, "https://t", rules=(Rule("title", r"^(?P<subject>.+?)\s+feat\b"),))
    for i, title in enumerate(["Her feat. a guest", "Hong Sang-soo feat. another", "Nothing known feat. x"]):
        store.add_critique(Critique(f"https://t/{i}", "T", Kind.VIDEO, title, "2014-01-01"))
    linker.link(store, [source], store.critiques(), fake())
    assert [str(c) for c in store.claims("https://t/0")] == ["film Her"]
    assert [str(c) for c in store.claims("https://t/1")] == ["director Hong Sang-soo"]
    assert [str(c) for c in store.claims("https://t/2")] == ["film Nothing known", "director Nothing known"]
    assert [c.url for c in store.critiques_about_film("Q103")] == ["https://t/0"]
    assert [c.url for c in store.critiques_about_person("Q5")] == ["https://t/1"]


def test_films_grid_gives_rating_and_like() -> None:
    films = letterboxd.parse_watched(fixture("letterboxd_films.html"))
    assert [(f.slug, rating, liked) for f, rating, liked in films] == [
        ("high-and-low", 4.0, False), ("burning-2018", 5.0, True), ("her", None, True)]


def test_entry_cut_keeps_headings_once() -> None:
    from filcritique.service import Entry
    lee = Person("Q1", "Lee Chang-dong")
    cs = [Critique(f"https://x/{i}", "S", Kind.TEXT, str(i)) for i in range(5)]
    e = Entry(Film("Q100", "Burning", 2018), about_film=cs[:2], about_directors=[(lee, cs[2:])])
    shown, rest, more = e.cut(3)
    assert [len(g.critiques) for g in shown] == [2, 1] and more == 2
    assert rest[0].person == lee and rest[0].continued
    assert e.cut(3, skip_person="Q1")[1] == [] and e.cut(10)[2] == 0


@pytest.mark.parametrize("source, title, expected", [
    ("Reverse Shot", "Paper Tiger", ["film Paper Tiger"]),
    ("Reverse Shot", "Los Javis (La Bola Negra)", ["film La Bola Negra (Los Javis)"]),
    ("Reverse Shot", "James Gray: Twilight Zone", ["director James Gray"]),
    ("Film at Lincoln Center (The Close-Up)",
     "James Gray and Jim Jarmusch on Paper Tiger, the Mafia, and Capturing New York City", ["film Paper Tiger"]),
    ("Film at Lincoln Center (The Close-Up)", "Sofia Coppola on Making Marie Antoinette", ["film Marie Antoinette"]),
    ("Film at Lincoln Center (The Close-Up)", "#291 - Steve McQueen on Mangrove & Tsai Ming-liang on Days",
     ["film Mangrove", "film Days"]),
    ("Film at Lincoln Center (The Close-Up)", "#200 - Steven Yeun ('Burning')", ["film Burning"]),
    ("Film at Lincoln Center (The Close-Up)", "#217 - Russell Banks & Paul Schrader",
     ["director Russell Banks", "director Paul Schrader"]),
    ("Blow Up (Arte)", "Vous avez vu Empire d’Andy Warhol ? - Blow Up - ARTE", ["film Empire (Andy Warhol)"]),
    ("Blow Up (Arte)", "Vous connaissez Weekend ? - Blow Up - ARTE", ["film Weekend"]),
    ("Blow Up (Arte)", "Les Génériques de Leos Carax - Blow Up - ARTE", ["director Leos Carax"]),
    ("Blow Up (Arte)", "C'était quoi William Friedkin ? - Blow Up - ARTE", ["director William Friedkin"]),
    ("Blow Up (Arte)", '"Blow-up" de Michelangelo Antonioni en 3 minutes - Blow Up - ARTE',
     ["film Blow-up (Michelangelo Antonioni)"]),
    ("Blow Up (Arte)", "5 raisons de revoir Le Départ de Skolimowski - Blow Up - ARTE", ["film Le Départ (Skolimowski)"]),
    ("Blow Up (Arte)", "Les Volcans au cinéma - Blow Up - ARTE", []),
    ("The House of Tabula (ex-Cinema Cartography)", "Minotaur | DEEP DIVE", ["film Minotaur"]),
    ("The House of Tabula (ex-Cinema Cartography)", "DEEP DIVE | City of God (Cidade de Deus)", ["film City of God"]),
    ("The House of Tabula (ex-Cinema Cartography)", "Ranking Every Stanley Kubrick Film", ["director Stanley Kubrick"]),
    ("Jacobin", "Bong Joon-ho’s Mickey 17 Is a Mess", ["film Mickey 17 (Bong Joon-ho)"]),
    ("Frustration", "Les braves : la tendresse et la Nation", ["film Les braves"]),
])
def test_new_sources_rules(source: str, title: str, expected: list[str]) -> None:
    assert claims_of(source, title) == expected


def test_only_keeps_a_magazines_film_section() -> None:
    jacobin = SOURCES["Jacobin"]
    film = Critique("u", "Jacobin", Kind.TEXT, "La Bola Negra Is Oscar Bait", categories=["Culture", "Film and TV"])
    politics = Critique("v", "Jacobin", Kind.TEXT, "A Socialist Agenda", categories=["Politics"])
    assert not extract.skipped(film, jacobin) and extract.skipped(politics, jacobin)
