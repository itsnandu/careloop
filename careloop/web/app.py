"""The web app: staff pages and webhooks."""

import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from starlette.middleware.sessions import SessionMiddleware

from careloop.auth import LoginRequired
from careloop.config import get_settings
from careloop.db import new_session
from careloop.web import pages, webhooks
from careloop.web.render import render_page

STATIC = Path(__file__).resolve().parent.parent / "static"
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    stop, thread = threading.Event(), None
    if get_settings().run_worker_in_web:
        from careloop.worker import run_forever

        thread = threading.Thread(target=run_forever, args=(stop,), name="worker", daemon=True)
        thread.start()
    yield
    stop.set()
    if thread:
        thread.join(timeout=20)


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="CareLoop", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret,
        session_cookie="careloop",
        https_only=settings.env == "production",
        same_site="lax",
        max_age=8 * 3600,
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        for name, value in HEADERS.items():
            response.headers.setdefault(name, value)
        if not request.url.path.startswith("/static"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(LoginRequired)
    async def go_to_login(request: Request, _: LoginRequired):
        if request.headers.get("HX-Request"):
            return PlainTextResponse("", 401, headers={"HX-Redirect": "/login"})
        return RedirectResponse("/login", 303)

    @app.exception_handler(HTTPException)
    async def show_error(request: Request, error: HTTPException):
        if request.url.path.startswith("/webhooks"):
            return PlainTextResponse(str(error.detail), error.status_code)
        return render_page(request, "error.html", None, status=error.status_code, message=error.detail)

    @app.get("/healthz", response_class=PlainTextResponse)
    def health():
        with new_session() as session:
            session.execute(text("SELECT 1"))
        return "ok"

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    app.include_router(webhooks.router)
    app.include_router(pages.router, default_response_class=HTMLResponse)
    logging.getLogger("careloop").setLevel(logging.INFO)
    return app
