"""The FilCritique website (FastAPI, pages rendered on the server, no JavaScript).

Public pages: home, a Letterboxd member's films with their critiques (about the film,
and about its director), a film, a director, a search for either, the sources. Curation pages under /admin
exist only when FILCRITIQUE_ADMIN=1; in production they must sit behind Cloudflare Access.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
from collections.abc import AsyncIterator, Iterable, Iterator
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import feeds, http, linker, service, wikidata
from .db import Store
from .models import About, Critique, Film, Kind, Source
from .posters import PosterQueue

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REFRESH_SECONDS = 6 * 3600
SEARCH_LIMIT = 30
USERNAME = re.compile(r"^[A-Za-z0-9_]{1,40}$")
CARD_LIMIT = 3  # critiques a film card shows before "N more critiques"
HIDDEN_COOKIE = "hidden_sources"  # the sources a visitor unticked on /sources; none: every source

CSP = ("default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self' https://a.ltrbxd.com; "
       "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")

log = logging.getLogger(__name__)


def hidden_sources(request: Request) -> frozenset[str]:
    """The sources this visitor unticked (names, URL-encoded and comma-separated in a cookie)."""
    raw = request.cookies.get(HIDDEN_COOKIE, "")
    return frozenset(name for part in raw.split(",")[:200] if (name := unquote(part).strip()))


def create_app(db_path: Path | str | None = None, sources_path: Path | None = None,
               admin: bool | None = None, refresh: bool | None = None,
               query: wikidata.Query | None = None, posters: bool | None = None) -> FastAPI:
    db_path = db_path or os.environ.get("FILCRITIQUE_DB") or ROOT / "data" / "filcritique.db"
    sources_path = sources_path or Path(os.environ.get("FILCRITIQUE_SOURCES") or ROOT / "sources.toml")
    admin = os.environ.get("FILCRITIQUE_ADMIN") == "1" if admin is None else admin
    refresh = os.environ.get("FILCRITIQUE_REFRESH", "1") == "1" if refresh is None else refresh
    ask: wikidata.Query = query or (lambda q: wikidata.sparql(q))  # late-bound, so tests can replace it
    # a visitor's page never queues behind a refresh nor waits through retries: it does without
    quick: wikidata.Query = query or (lambda q: wikidata.quick_sparql(q))
    posters = os.environ.get("FILCRITIQUE_POSTERS", "1") == "1" if posters is None else posters
    poster_queue = PosterQueue(db_path) if posters else None

    def want_posters(store: Store, films: Iterable[Film]) -> None:
        """Missing posters of the films a page shows: read in the background, there next time."""
        if poster_queue:
            poster_queue.want(store.posters_wanted(f.slug for f in films if not f.poster and f.slug))

    parsed: list[tuple[float, list[Source]]] = []  # (the file's modification time, its sources)

    def load_sources() -> list[Source]:
        """sources.toml, parsed again only when it changed (the pages ask for it each time)."""
        mtime = sources_path.stat().st_mtime
        if not parsed or parsed[0][0] != mtime:
            parsed[:] = [(mtime, feeds.load_sources(sources_path))]
        return list(parsed[0][1])

    def refresh_now() -> service.RefreshResult:
        store = Store(db_path)
        try:
            return service.refresh(store, load_sources(), ask)
        finally:
            store.close()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async def loop() -> None:
            while True:
                try:
                    await asyncio.to_thread(refresh_now)
                except Exception:  # keep the site up whatever a feed does
                    log.exception("refresh failed")
                await asyncio.sleep(REFRESH_SECONDS)
        task = asyncio.create_task(loop()) if refresh else None
        yield
        if task:
            task.cancel()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals.update(admin=admin, Kind=Kind, card_limit=CARD_LIMIT)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
        if request.method == "POST":  # forms only come from our own pages
            origin = request.headers.get("origin") or request.headers.get("referer") or ""
            if urlparse(origin).netloc != request.headers.get("host"):
                return PlainTextResponse("cross-site form refused", status_code=403)
        response: Response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return response

    def get_store() -> Iterator[Store]:
        store = Store(db_path)
        try:
            yield store
        finally:
            store.close()

    def need_admin() -> None:
        if not admin:
            raise HTTPException(404)

    def page(request: Request, name: str, status: int = 200, **context: object) -> HTMLResponse:
        context.setdefault("hidden", hidden_sources(request))
        return templates.TemplateResponse(request, name, context, status_code=status)

    def admin_page(request: Request, store: Store, source: str | None = None, partly: bool = False,
                   result: service.RefreshResult | None = None) -> HTMLResponse:
        items = (store.partly_linked if partly else store.unlinked)(60, source or None)
        queue = [(c, [(claim, store.claim_candidates(claim)) for claim in claims],
                  store.films_of(c.url), store.people_of(c.url)) for c, claims in items]
        return page(request, "admin.html", queue=queue, sources=load_sources(), source=source or "",
                    partly=partly, counts=store.source_counts(), partly_counts=store.count_partly_linked(),
                    total=store.count_critiques(),
                    result=result)

    def back(request: Request, fallback: str = "/admin") -> RedirectResponse:
        referer = urlparse(request.headers.get("referer", ""))
        target = referer.path + (f"?{referer.query}" if referer.query else "") if referer.path else fallback
        return RedirectResponse(target, status_code=303)

    # public pages

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> PlainTextResponse:
        return PlainTextResponse("ok")

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, store: Store = Depends(get_store)) -> HTMLResponse:
        hidden = hidden_sources(request)
        latest = store.latest_linked(12, hidden)
        want_posters(store, [f for _, films, _ in latest for f in films])
        return page(request, "home.html", latest=latest,
                    source_count=sum(s.name not in hidden for s in load_sources()))

    @app.get("/member")
    def member_form(u: str = "") -> RedirectResponse:
        name = u.strip().lstrip("@")
        m = re.search(r"letterboxd\.com/([^/?#]+)", name)
        return RedirectResponse(f"/u/{m.group(1) if m else name}" if name else "/", status_code=303)

    @app.get("/u/{username}", response_class=HTMLResponse)
    def member(request: Request, username: str, tab: str = "", pages: int = 1,
               store: Store = Depends(get_store)) -> HTMLResponse:
        if not USERNAME.match(username):
            return page(request, "error.html", 404, message=f"“{username}” is not a Letterboxd username.")
        tab = tab if tab in service.TABS else ""
        pages = max(1, min(pages, 5))
        try:  # a tab's Letterboxd page is read only when the tab is open
            sections = service.member_report(store, username, tab or "recent", pages, quick,
                                                hidden_sources(request))
            if not tab and not sections[0].entries:  # nothing in the diary: show the films watched
                tab = "films"
                sections = service.member_report(store, username, tab, pages, quick, hidden_sources(request))
        except http.FetchError as e:
            missing = e.status == 404
            return page(request, "error.html", 404 if missing else 502,
                        message=f"No Letterboxd member called “{username}”." if missing
                        else "Letterboxd did not answer. Try again in a minute.")
        want_posters(store, [e.film for s in sections for e in s.entries])
        by_title = {s.title: s for s in sections}
        tab = tab or "recent"
        return page(request, "member.html", username=username, tab=tab, pages=pages, tabs=service.TABS,
                    shown=by_title.get(service.TABS[tab]), per_page={"films": 72, "watchlist": 28}.get(tab, 0))

    @app.get("/film/{film_id}", response_class=HTMLResponse)
    def film(request: Request, film_id: str, store: Store = Depends(get_store)) -> HTMLResponse:
        found = store.film(film_id) or store.film_by_slug(film_id)
        if found is None:
            return page(request, "error.html", 404, message="No critique for this film yet.")
        want_posters(store, [found])
        return page(request, "film.html", e=service.entry(store, found, hidden=hidden_sources(request)))

    @app.get("/director/{qid}", response_class=HTMLResponse)
    def director(request: Request, qid: str, store: Store = Depends(get_store)) -> HTMLResponse:
        person = store.person(qid)
        if person is None:
            return page(request, "error.html", 404, message="No critique about this director yet.")
        hidden = hidden_sources(request)
        films = [service.entry(store, f, hidden=hidden) for f in store.films_by(qid)]
        want_posters(store, [e.film for e in films if e.about_film])
        return page(request, "director.html", person=person, critiques=store.critiques_about_person(qid, hidden),
                    films=[e for e in films if e.about_film])

    @app.get("/search", response_class=HTMLResponse)
    def search(request: Request, q: str = "", store: Store = Depends(get_store)) -> HTMLResponse:
        q = q.strip()[:100]
        hidden = hidden_sources(request)
        films = [service.entry(store, f, hidden=hidden) for f in store.search_films(q, SEARCH_LIMIT, hidden)] if q else []
        people = store.search_people(q, hidden=hidden) if q else []
        want_posters(store, [e.film for e in films])
        return page(request, "search.html", q=q, films=films, people=people, cut=len(films) == SEARCH_LIMIT)

    @app.get("/sources", response_class=HTMLResponse)
    def sources(request: Request, saved: str = "", store: Store = Depends(get_store)) -> HTMLResponse:
        return page(request, "sources.html", sources=load_sources(), counts=store.source_counts(), saved=bool(saved))

    @app.post("/sources")
    def choose_sources(show: list[str] = Form([])) -> RedirectResponse:
        """Keep the unticked sources in a cookie: the ones added later are shown until unticked too."""
        hidden = sorted({s.name for s in load_sources()} - set(show))
        response = RedirectResponse("/sources?saved=1", status_code=303)
        if hidden:
            response.set_cookie(HIDDEN_COOKIE, ",".join(quote(n, safe="") for n in hidden),
                                max_age=400 * 24 * 3600, httponly=True, samesite="lax")
        else:
            response.delete_cookie(HIDDEN_COOKIE)
        return response

    # curation (admin only)

    @app.get("/admin", response_class=HTMLResponse, dependencies=[Depends(need_admin)])
    def admin_home(request: Request, source: str = "", queue: str = "",
                   store: Store = Depends(get_store)) -> HTMLResponse:
        return admin_page(request, store, source, partly=queue == "partly")

    @app.post("/admin/fetch", response_class=HTMLResponse, dependencies=[Depends(need_admin)])
    def admin_fetch(request: Request, store: Store = Depends(get_store)) -> HTMLResponse:
        return admin_page(request, store, result=service.refresh(store, load_sources(), ask))

    @app.post("/admin/relink", response_class=HTMLResponse, dependencies=[Depends(need_admin)])
    def admin_relink(request: Request, store: Store = Depends(get_store)) -> HTMLResponse:
        report = linker.link(store, load_sources(), store.critiques(), ask)
        return admin_page(request, store, result=service.RefreshResult([], report))

    def _link(store: Store, url: str, about: str, ref: str, method: str) -> None:
        if store.critique(url) is None:
            raise HTTPException(404, "unknown critique")
        try:
            if about == About.DIRECTOR.value:
                store.link_person(url, linker.person_for_reference(store, ref, ask).qid, method)
            else:
                store.link_film(url, linker.film_for_reference(store, ref, ask).id, method)
        except (linker.BadReference, wikidata.WikidataError) as e:
            raise HTTPException(400, str(e))
        store.commit()

    @app.post("/admin/link", dependencies=[Depends(need_admin)])
    def admin_link(request: Request, url: str = Form(...), about: str = Form("film"), ref: str = Form(""),
                   pick: list[str] = Form([]), store: Store = Depends(get_store)) -> RedirectResponse:
        """Link to every ticked candidate ("film:Q123", "director:Q5") and every reference typed
        (comma-separated): one episode about three films gets its three links in one go."""
        picked = [tuple(p.split(":", 1)) for p in pick if ":" in p]
        typed = [(about, r.strip()) for r in ref.split(",") if r.strip()]
        if not picked and not typed:
            raise HTTPException(400, "Tick a candidate or type a film or a director.")
        for kind, one in picked + typed:
            _link(store, url, kind, one, "manual")
        return back(request)

    @app.post("/admin/unlink", dependencies=[Depends(need_admin)])
    def admin_unlink(request: Request, url: str = Form(...), about: str = Form("film"), ref: str = Form(...),
                     store: Store = Depends(get_store)) -> RedirectResponse:
        if about == About.DIRECTOR.value:
            store.link_person(url, ref, "rejected")
        else:
            store.link_film(url, ref, "rejected")
        store.commit()
        return back(request)

    @app.post("/admin/complete", dependencies=[Depends(need_admin)])
    def admin_complete(request: Request, url: str = Form(...), store: Store = Depends(get_store)) -> RedirectResponse:
        store.mark_complete(url)
        store.commit()
        return back(request)

    @app.post("/admin/ignore", dependencies=[Depends(need_admin)])
    def admin_ignore(request: Request, url: str = Form(...), store: Store = Depends(get_store)) -> RedirectResponse:
        store.ignore(url)
        store.commit()
        return back(request)

    @app.post("/admin/add", dependencies=[Depends(need_admin)])
    def admin_add(request: Request, url: str = Form(...), source: str = Form(...), kind: str = Form(...),
                  title: str = Form(""), date: str = Form(""), film: str = Form(""), director: str = Form(""),
                  store: Store = Depends(get_store)) -> RedirectResponse:
        if urlparse(url).scheme not in ("http", "https"):
            raise HTTPException(400, "the critique needs an http(s) address")
        if kind not in {k.value for k in Kind}:
            raise HTTPException(400, f"unknown kind {kind}")
        store.add_critique(Critique(url, source.strip(), Kind(kind), title.strip() or url, date.strip()))
        store.set_claims(url, [])  # linked by hand: the extractor leaves it alone
        for about, refs in ((About.FILM.value, film), (About.DIRECTOR.value, director)):
            for one in filter(None, (r.strip() for r in refs.split(","))):
                _link(store, url, about, one, "manual")
        store.commit()
        return back(request)

    return app


app = create_app()
