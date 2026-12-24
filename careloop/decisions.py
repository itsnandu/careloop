"""Everything a staff member can decide. Each function checks who is asking and writes to the audit log."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from careloop import audit, jobs, stalls
from careloop.config import get_rules
from careloop.models import (
    LANGUAGES,
    LIVE_STALL,
    UNDECIDED,
    Event,
    Job,
    Member,
    Message,
    Proposal,
    Stall,
    User,
)
from careloop.sending import check_can_send, queue_message
from careloop.templates import TEMPLATES, allowed_for, language_for, render

MAX_TEXT = 1000


class NotAllowed(Exception):
    """The request cannot be carried out. The text is shown to staff."""


class DraftRefreshed(NotAllowed):
    """The draft was out of date and has been rewritten. The caller commits the new text."""


def guard(user: User, member: Member) -> None:
    if user.is_demo and member.channel != "simulator":
        raise NotAllowed("The demo login can only act on made-up members.")


def _lock(session: Session, model, row_id: int):
    """Lock a row and read it fresh, even if this session has already loaded an older copy."""
    return session.get(model, row_id, with_for_update=True, populate_existing=True)


def _undecided_proposal(session: Session, user: User, proposal_id: int) -> tuple[Proposal, Member]:
    proposal = _lock(session, Proposal, proposal_id)
    if proposal is None:
        raise NotAllowed("That suggestion does not exist.")
    member = session.get_one(Member, proposal.member_id)
    guard(user, member)
    if proposal.status not in UNDECIDED:
        raise NotAllowed(f"Someone has already dealt with this one ({proposal.status}).")
    return proposal, member


def templates_for(proposal: Proposal, session: Session) -> list[str]:
    if proposal.stall_id:
        return allowed_for(session.get_one(Stall, proposal.stall_id).type)
    if proposal.trigger_message_id:
        label = session.get_one(Message, proposal.trigger_message_id).label
        return allowed_for(label or "general") or allowed_for("general")
    return list(TEMPLATES)


def approve(session: Session, user: User, proposal_id: int, now: datetime) -> Message:
    proposal, member = _undecided_proposal(session, user, proposal_id)
    if not proposal.template_name or not proposal.draft:
        raise NotAllowed("There is no draft to approve. Pick a template first.")
    fresh = render(proposal.template_name, member, get_rules(), now, proposal.language)
    if proposal.draft != fresh:
        # The caller commits this, so the next approval is for text the staff member has seen.
        proposal.draft = fresh
        raise DraftRefreshed(
            "The times in this draft had passed, so it now offers new ones. Check it and approve again."
        )
    return _send_decision(
        session, user, proposal, member, proposal.template_name, proposal.draft, "approved", now
    )


def edit(
    session: Session, user: User, proposal_id: int, template_name: str, body: str, now: datetime
) -> Message:
    """Send different wording. Text that still matches a template counts as that template."""
    proposal, member = _undecided_proposal(session, user, proposal_id)
    body = body.strip()
    if not body or len(body) > MAX_TEXT:
        raise NotAllowed(f"Write between 1 and {MAX_TEXT} characters.")
    language = None
    if template_name in templates_for(proposal, session):
        wordings = {code: render(template_name, member, get_rules(), now, code) for code in LANGUAGES}
        language = next((code for code, wording in wordings.items() if wording == body), None)
    status = "approved" if body == proposal.draft else "edited"
    return _send_decision(
        session, user, proposal, member, template_name if language else None, body, status, now
    )


def _send_decision(session, user, proposal, member, template_name, body, status, now) -> Message:
    message = queue_message(session, member, body, user, now, template_name, proposal.id)
    proposal.status, proposal.final_text = status, body
    proposal.decided_by_id, proposal.decided_at = user.id, now
    if proposal.stall_id:
        stall = session.get_one(Stall, proposal.stall_id)
        if stall.status == "open":
            stall.status = "contacted"
        if stall.type == "late_refill":
            jobs.enqueue(
                session, "ops_task", f"ops:stall:{stall.id}", now, status="manual",
                member_id=member.id, stall_id=stall.id, event_id=stall.event_id,
                title="Place the next medicine order",
            )  # fmt: skip
    if proposal.trigger_message_id:
        trigger = session.get_one(Message, proposal.trigger_message_id)
        trigger.handled_at, trigger.handled_by_id = now, user.id
    audit.log(session, now, audit.staff(user), f"proposal.{status}", member.id, ("proposal", proposal.id))
    return message


def reject(session: Session, user: User, proposal_id: int, note: str, now: datetime) -> None:
    """No message goes out, and the stall or message behind it is closed."""
    proposal, member = _undecided_proposal(session, user, proposal_id)
    proposal.status, proposal.note = "rejected", note.strip()[:MAX_TEXT] or proposal.note
    proposal.decided_by_id, proposal.decided_at = user.id, now
    if proposal.stall_id:
        session.flush()
        stalls.close(session, session.get_one(Stall, proposal.stall_id), "dismissed", now, audit.staff(user))
    if proposal.trigger_message_id:
        trigger = session.get_one(Message, proposal.trigger_message_id)
        trigger.handled_at, trigger.handled_by_id = now, user.id
    audit.log(
        session, now, audit.staff(user), "proposal.rejected", member.id, ("proposal", proposal.id), note=note
    )


def write_proposal(
    session: Session, user: User, member_id: int, template_name: str, reason: str, now: datetime
) -> Proposal:
    """A hand-written suggestion. It goes through the same approval as one from the AI."""
    member = session.get(Member, member_id)
    if member is None or template_name not in TEMPLATES or not reason.strip():
        raise NotAllowed("Pick a member and a template, and say why.")
    guard(user, member)
    stall = session.scalar(
        select(Stall).where(
            Stall.member_id == member_id,
            Stall.status.in_(LIVE_STALL),
            Stall.type.in_(TEMPLATES[template_name].situations),
            Stall.id.not_in(
                select(Proposal.stall_id).where(
                    Proposal.status.in_(UNDECIDED), Proposal.stall_id.is_not(None)
                )
            ),
        )
    )
    language = language_for(session, member_id)
    proposal = Proposal(
        member_id=member_id,
        stall_id=stall.id if stall else None,
        source="staff",
        reason=reason.strip()[:MAX_TEXT],
        template_name=template_name,
        language=language,
        draft=render(template_name, member, get_rules(), now, language),
        created_at=now,
    )
    session.add(proposal)
    session.flush()
    audit.log(session, now, audit.staff(user), "proposal.written", member_id, ("proposal", proposal.id))
    return proposal


def _inbound(session: Session, user: User, message_id: int) -> tuple[Message, Member]:
    message = _lock(session, Message, message_id)
    if message is None or message.direction != "in":
        raise NotAllowed("That message does not exist.")
    member = session.get_one(Member, message.member_id)
    guard(user, member)
    if message.handled_at:
        raise NotAllowed("Someone has already handled this message.")
    return message, member


def reply(session: Session, user: User, message_id: int, body: str, now: datetime) -> Message:
    message, member = _inbound(session, user, message_id)
    body = body.strip()
    if not body or len(body) > MAX_TEXT:
        raise NotAllowed(f"Write between 1 and {MAX_TEXT} characters.")
    sent = queue_message(session, member, body, user, now, reply_to_id=message.id)
    _handle(session, user, message, now, "replied")
    return sent


def mark_handled(session: Session, user: User, message_id: int, now: datetime) -> None:
    message, _ = _inbound(session, user, message_id)
    _handle(session, user, message, now, "marked handled")


def _handle(session: Session, user: User, message: Message, now: datetime, how: str) -> None:
    message.handled_at, message.handled_by_id = now, user.id
    if message.status == "received":
        message.status = "triaged"
    audit.log(
        session,
        now,
        audit.staff(user),
        "message.handled",
        message.member_id,
        ("message", message.id),
        how=how,
    )


def _undelivered(session: Session, user: User, message_id: int) -> tuple[Message, Member]:
    message = _lock(session, Message, message_id)
    if (
        message is None
        or message.direction != "out"
        or message.status not in ("failed", "unknown")
        or message.handled_at
    ):
        raise NotAllowed("This message is not waiting for a decision.")
    member = session.get_one(Member, message.member_id)
    guard(user, member)
    return message, member


def send_again(session: Session, user: User, message_id: int, now: datetime) -> None:
    message, member = _undelivered(session, user, message_id)
    check_can_send(session, member, message.template_name, now, is_reply=message.reply_to_id is not None)
    job = session.scalar(select(Job).where(Job.unique_key == f"send:{message.id}").with_for_update())
    # A fault set by the "Break it" page is not carried into the retry.
    job.payload = {"message_id": message.id}
    job.status, job.attempts, job.run_at, job.last_error, job.finished_at = "queued", 0, now, None, None
    message.status, message.error = "queued", None
    audit.log(session, now, audit.staff(user), "message.send_again", member.id, ("message", message.id))


def settle_delivery(session: Session, user: User, message_id: int, arrived: bool, now: datetime) -> None:
    """Staff checked with the member or the provider, or decided to leave it."""
    message, member = _undelivered(session, user, message_id)
    if arrived:
        message.status, message.sent_at = "sent", message.created_at
    message.handled_at, message.handled_by_id = now, user.id
    audit.log(
        session,
        now,
        audit.staff(user),
        "message.settled",
        member.id,
        ("message", message.id),
        arrived=arrived,
    )


def complete_event(session: Session, user: User, event_id: int, now: datetime) -> None:
    """An order was placed or a test was booked. This is what makes a member count as recovered."""
    event = _lock(session, Event, event_id)
    if event is None or event.kind not in ("order", "test") or event.done_at or event.booked_at:
        raise NotAllowed("That is already done.")
    guard(user, session.get_one(Member, event.member_id))
    if event.kind == "test":
        event.booked_at = now
    else:
        event.done_at = now
    session.flush()
    actor = audit.staff(user)
    audit.log(session, now, actor, f"{event.kind}.completed", event.member_id, ("event", event.id))
    stalls.recover_resolved(session, now, actor, event.member_id)
    for job in session.scalars(
        select(Job).where(Job.kind == "ops_task", Job.status == "manual").with_for_update()
    ):
        if job.payload["event_id"] == event.id:
            jobs.finish(job, now)
