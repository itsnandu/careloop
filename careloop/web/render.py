"""Jinja setup shared by every page."""

from datetime import datetime
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from careloop.ai import LABELS, get_brain
from careloop.auth import csrf_token
from careloop.config import get_rules, get_settings
from careloop.db import utcnow
from careloop.models import User
from careloop.stalls import STALL_NAMES
from careloop.templates import LANGUAGE_NAMES, TEMPLATES
from careloop.web import tour

templates = Jinja2Templates(directory=Path(__file__).with_name("templates"))
env = templates.env
env.trim_blocks = env.lstrip_blocks = True


def local(moment: datetime | None, pattern: str = "%d %b, %H:%M") -> str:
    return get_rules().local(moment).strftime(pattern).lstrip("0") if moment else ""


def ago(moment: datetime) -> str:
    seconds = (utcnow() - moment).total_seconds()
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            count = int(seconds // size)
            return f"{count} {unit}{'s' if count > 1 else ''} ago"
    return "just now"


def words(code: str | None) -> str:
    return (code or "").replace("_", " ").capitalize()


env.filters.update(local=local, ago=ago, words=words)
env.globals.update(STALL_NAMES=STALL_NAMES, TEMPLATES=TEMPLATES, LABELS=LABELS, LANGUAGE_NAMES=LANGUAGE_NAMES)


def render_page(request: Request, name: str, user: User | None, status: int = 200, **context) -> HTMLResponse:
    context.setdefault("flash", request.session.pop("flash", None))
    if user:
        context["tour"] = tour.state(request)
    if get_settings().demo_reset:
        context["resets_at"] = get_rules().demo_reset_time
    return templates.TemplateResponse(
        request,
        name,
        {"user": user, "csrf": csrf_token(request), "brain": get_brain(), **context},
        status_code=status,
    )
