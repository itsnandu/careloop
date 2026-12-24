"""The care line: eight weeks of a member's events on one line, which breaks where they went quiet."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from careloop.config import Rules
from careloop.models import Event

BACK, AHEAD = 56, 7
KIND_NAMES = {"check_in": "Check-in", "order": "Medicine order", "test": "Blood test", "consult": "Consult"}


@dataclass
class Mark:
    x: float  # 0 to 100
    kind: str
    done: bool
    title: str


@dataclass
class Strip:
    marks: list[Mark]
    today: float
    gap_from: float | None  # where the line breaks
    summary: str


def is_done(event: Event) -> bool:
    return bool(event.done_at or (event.kind == "test" and event.booked_at))


def position(days_ago: int) -> float:
    return round((BACK - days_ago) / (BACK + AHEAD) * 100, 2)


def build_strips(
    session: Session, member_ids: list[int], stalled_events: dict[int, set[int]], rules: Rules, now: datetime
) -> dict[int, Strip]:
    """stalled_events maps a member to the events behind their live stalls."""
    rows = session.scalars(
        select(Event)
        .where(
            Event.member_id.in_(member_ids),
            Event.due_at >= now - timedelta(days=BACK),
            Event.due_at <= now + timedelta(days=AHEAD),
        )
        .order_by(Event.due_at)
    )
    by_member: dict[int, list[Event]] = defaultdict(list)
    for event in rows:
        by_member[event.member_id].append(event)

    strips = {}
    for member_id in member_ids:
        marks, gap = [], None
        for event in by_member[member_id]:
            days_ago = (rules.today(now) - rules.today(event.due_at)).days
            x, done = position(days_ago), is_done(event)
            when = (
                "today" if days_ago == 0 else f"{abs(days_ago)} days {'ago' if days_ago > 0 else 'from now'}"
            )
            name = "Medicine runs out" if event.kind == "order" else KIND_NAMES[event.kind]
            marks.append(Mark(x, event.kind, done, f"{name}, {when}: {'done' if done else 'not done'}"))
            if event.id in stalled_events.get(member_id, set()):
                gap = min(x, gap if gap is not None else 100)
        missing = [m.title for m in marks if not m.done]
        strips[member_id] = Strip(marks, position(0), gap, "; ".join(missing) or "Everything is up to date")
    return strips
