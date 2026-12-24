"""What is waiting for staff, in the order it should be dealt with."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, joinedload

from careloop.models import LIVE_STALL, Job, Member, Message, Proposal, Stall, User
from careloop.stalls import STALL_NAMES

SECTIONS = (
    ("urgent", "Symptom reported"),
    ("person", "Needs a person"),
    ("delivery", "Delivery problems"),
    ("task", "Tasks"),
    ("review", "Suggestions to review"),
)
UNCHECKED_AFTER = timedelta(minutes=2)


@dataclass
class Item:
    section: str
    url: str
    member: Member
    headline: str
    at: datetime
    preview: str = ""


def visible_to(user: User):
    """Demo logins never see members who are on a real chat channel."""
    return Member.channel == "simulator" if user.is_demo else Member.id.is_not(None)


def build_queue(session: Session, user: User, now: datetime) -> dict[str, list[Item]]:
    queue: dict[str, list[Item]] = {name: [] for name, _ in SECTIONS}
    can_see = visible_to(user)

    inbound = session.scalars(
        select(Message)
        .join(Member, Message.member_id == Member.id)
        .options(joinedload(Message.member))
        .where(
            can_see,
            Message.direction == "in",
            Message.handled_at.is_(None),
            or_(
                Message.is_urgent,
                Message.needs_person,
                (Message.status == "received") & (Message.created_at < now - UNCHECKED_AFTER),
            ),
        )
        .order_by(Message.created_at)
    )
    for m in inbound:
        section = "urgent" if m.is_urgent else "person"
        headline = "Symptom" if m.is_urgent else m.person_reason or "Not checked yet"
        queue[section].append(
            Item(section, f"/queue/message/{m.id}", m.member, headline, m.created_at, m.body)
        )

    outbound = session.scalars(
        select(Message)
        .join(Member, Message.member_id == Member.id)
        .options(joinedload(Message.member))
        .where(
            can_see,
            Message.direction == "out",
            Message.status.in_(("failed", "unknown")),
            Message.handled_at.is_(None),
        )
        .order_by(Message.created_at)
    )
    for m in outbound:
        headline = "Not delivered" if m.status == "failed" else "May or may not have arrived"
        queue["delivery"].append(
            Item("delivery", f"/queue/message/{m.id}", m.member, headline, m.created_at, m.body)
        )

    proposals = session.scalars(
        select(Proposal)
        .join(Member, Proposal.member_id == Member.id)
        .options(
            joinedload(Proposal.member), joinedload(Proposal.stall), joinedload(Proposal.trigger_message)
        )
        .where(can_see, Proposal.status.in_(("pending", "needs_person")))
        .order_by(Proposal.created_at, Proposal.id)
    )
    for p in proposals:
        section = "review" if p.status == "pending" else "person"
        headline = (
            STALL_NAMES[p.stall.type]
            if p.stall
            else "Reply to a message"
            if p.trigger_message
            else "Follow-up"
        )
        preview = p.trigger_message.body if p.trigger_message else p.reason or p.note or ""
        queue[section].append(
            Item(section, f"/queue/proposal/{p.id}", p.member, headline, p.created_at, preview)
        )

    tasks = session.execute(
        select(Job, Member)
        .join(Member, Job.payload["member_id"].as_integer() == Member.id)
        .where(can_see, Job.kind == "ops_task", Job.status == "manual")
        .order_by(Job.created_at)
    )
    for job, member in tasks:
        queue["task"].append(
            Item("task", f"/queue/task/{job.id}", member, job.payload["title"], job.created_at)
        )
    return queue


def first_url(queue: dict[str, list[Item]]) -> str | None:
    return next((items[0].url for items in queue.values() if items), None)


def stalled_events(session: Session, member_ids: list[int]) -> dict[int, set[int]]:
    found: dict[int, set[int]] = defaultdict(set)
    query = select(Stall.member_id, Stall.event_id).where(
        Stall.member_id.in_(member_ids), Stall.status.in_(LIVE_STALL)
    )
    for member_id, event_id in session.execute(query):
        found[member_id].add(event_id)
    return found
