"""The FilCritique website (FastAPI, pages rendered on the server, no JavaScript).

Public pages: home, a Letterboxd member's films with their critiques, a film, the sources.
Curation pages under /admin exist only when FILCRITIQUE_ADMIN=1; in production they
must sit behind Cloudflare Access.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import feeds, http, service
from .db import Store
from .models import Critique, Film, Kind, Source

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REFRESH_SECONDS = 6 * 3600
USERNAME = re.compile(r"^[A-Za-z0-9_]{1,40}$")
_FILM_URL = re.compile(r"letterboxd\.com/(?:[^/]+/)?film/([^/?#]+)")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")

CSP = ("default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self' https://a.ltrbxd.com; "
       "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")

log = logging.getLogger(__name__)


def film_slug(arg: str) -> str | None:
    """A slug (``dune-2021``) or any Letterboxd film URL, else None."""
    m = _FILM_URL.search(arg)
    slug = (m.group(1) if m else arg.strip().strip("/")).lower()
    return slug if _SLUG.match(slug) else None


def create_app(db_path: Path | str | None = None, sources_path: Path | None = None,
               admin: bool | None = None, refresh: bool | None = None) -> FastAPI:
    db_path = db_path or os.environ.get("FILCRITIQUE_DB") or ROOT / "data" / "filcritique.db"
    sources_path = sources_path or Path(os.environ.get("FILCRITIQUE_SOURCES") or ROOT / "sources.toml")
    admin = os.environ.get("FILCRITIQUE_ADMIN") == "1" if admin is None else admin
    refresh = os.environ.get("FILCRITIQUE_REFRESH", "1") == "1" if refresh is None else refresh

    def load_sources() -> list[Source]:
        return feeds.load_sources(sources_path)

    def refresh_now() -> list[service.FeedResult]:
        store = Store(db_path)
        try:
            return service.refresh_feeds(store, load_sources())
        finally:
            store.close()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async def loop() -> None:
            while True:
                try:
                    await asyncio.to_thread(refresh_now)
                except Exception:  # keep the site up whatever a feed does
                    log.exception("feed refresh failed")
                await asyncio.sleep(REFRESH_SECONDS)
        task = asyncio.create_task(loop()) if refresh else None
        yield
        if task:
            task.cancel()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals.update(admin=admin, Kind=Kind)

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
        return templates.TemplateResponse(request, name, context, status_code=status)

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
        return page(request, "home.html", latest=store.latest_linked(12), source_count=len(load_sources()))

    @app.get("/member")
    def member_form(u: str = "") -> RedirectResponse:
        name = u.strip().lstrip("@")
        m = re.search(r"letterboxd\.com/([^/?#]+)", name)
        return RedirectResponse(f"/u/{m.group(1) if m else name}" if name else "/", status_code=303)

    @app.get("/u/{username}", response_class=HTMLResponse)
    def member(request: Request, username: str, watchlist: int = 1,
               store: Store = Depends(get_store)) -> HTMLResponse:
        if not USERNAME.match(username):
            return page(request, "error.html", 404, message=f"“{username}” is not a Letterboxd username.")
        try:
            sections = service.member_report(store, username, max(0, min(watchlist, 5)))
        except http.FetchError as e:
            missing = "HTTP 404" in str(e)
            return page(request, "error.html", 404 if missing else 502,
                        message=f"No Letterboxd member called “{username}”." if missing
                        else "Letterboxd did not answer. Try again in a minute.")
        return page(request, "member.html", username=username, sections=sections, watchlist=watchlist)

    @app.get("/film/{slug}", response_class=HTMLResponse)
    def film(request: Request, slug: str, store: Store = Depends(get_store)) -> HTMLResponse:
        found = store.film(slug)
        if found is None:
            return page(request, "error.html", 404, message="No critique for this film yet.")
        return page(request, "film.html", film=found, critiques=store.critiques_for(slug))

    @app.get("/sources", response_class=HTMLResponse)
    def sources(request: Request, store: Store = Depends(get_store)) -> HTMLResponse:
        return page(request, "sources.html", sources=load_sources(), counts=store.source_counts())

    # curation (admin only)

    @app.get("/admin", response_class=HTMLResponse, dependencies=[Depends(need_admin)])
    def admin_page(request: Request, store: Store = Depends(get_store)) -> HTMLResponse:
        return page(request, "admin.html", queue=store.unlinked(50), sources=load_sources(), results=None)

    @app.post("/admin/fetch", response_class=HTMLResponse, dependencies=[Depends(need_admin)])
    def admin_fetch(request: Request, store: Store = Depends(get_store)) -> HTMLResponse:
        results = service.refresh_feeds(store, load_sources())
        return page(request, "admin.html", queue=store.unlinked(50), sources=load_sources(), results=results)

    def _link(store: Store, critique_url: str, film_arg: str, method: str) -> None:
        slug = film_slug(film_arg)
        if slug is None:
            raise HTTPException(400, f"not a film: {film_arg}")
        if store.critique(critique_url) is None:
            raise HTTPException(404, "unknown critique")
        if store.film(slug) is None:
            store.upsert_film(Film(slug, slug))  # title filled in when a Letterboxd page shows it
        store.set_link(critique_url, slug, method)

    @app.post("/admin/link", dependencies=[Depends(need_admin)])
    def admin_link(request: Request, url: str = Form(...), film: str = Form(...),
                   store: Store = Depends(get_store)) -> RedirectResponse:
        for one in filter(None, (f.strip() for f in film.split(","))):
            _link(store, url, one, "manual")
        return back(request)

    @app.post("/admin/unlink", dependencies=[Depends(need_admin)])
    def admin_unlink(request: Request, url: str = Form(...), film: str = Form(...),
                     store: Store = Depends(get_store)) -> RedirectResponse:
        _link(store, url, film, "rejected")
        return back(request)

    @app.post("/admin/ignore", dependencies=[Depends(need_admin)])
    def admin_ignore(request: Request, url: str = Form(...), store: Store = Depends(get_store)) -> RedirectResponse:
        store.ignore(url)
        return back(request)

    @app.post("/admin/add", dependencies=[Depends(need_admin)])
    def admin_add(request: Request, url: str = Form(...), source: str = Form(...), kind: str = Form(...),
                  title: str = Form(""), date: str = Form(""), film: str = Form(""),
                  store: Store = Depends(get_store)) -> RedirectResponse:
        if urlparse(url).scheme not in ("http", "https"):
            raise HTTPException(400, "the critique needs an http(s) address")
        if kind not in {k.value for k in Kind}:
            raise HTTPException(400, f"unknown kind {kind}")
        store.add_critique(Critique(url, source.strip(), Kind(kind), title.strip() or url, date.strip()))
        for one in filter(None, (f.strip() for f in film.split(","))):
            _link(store, url, one, "manual")
        return back(request)

    return app


app = create_app()
