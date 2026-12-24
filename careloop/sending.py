"""Sending: only after staff approval, and only if the consent and 24-hour checks pass."""

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from careloop import audit, jobs
from careloop.channels import (
    ChannelRejected,
    ChannelUnavailable,
    DeliveryUnknown,
    get_channel,
)
from careloop.config import get_rules
from careloop.db import new_session
from careloop.models import Job, Member, Message, User


class SendBlocked(Exception):
    """A rule says this message may not go out. The text is shown to staff."""


def window_open(member: Member, now: datetime) -> bool:
    last = member.last_inbound_at
    return last is not None and now - last < timedelta(hours=get_rules().window_hours)


def has_open_urgent(session: Session, member_id: int) -> bool:
    query = select(Message.id).where(
        Message.member_id == member_id, Message.is_urgent, Message.handled_at.is_(None)
    )
    return session.scalar(query.limit(1)) is not None


def check_can_send(
    session: Session, member: Member, template_name: str | None, now: datetime, is_reply: bool = False
) -> None:
    if not member.opted_in:
        raise SendBlocked("This member has not agreed to receive messages. Phone them instead.")
    if not is_reply and has_open_urgent(session, member.id):
        raise SendBlocked("This member reported a symptom. Handle that first.")
    if template_name is None and not window_open(member, now):
        raise SendBlocked(
            f"The member last wrote more than {get_rules().window_hours} hours ago, "
            "so only an approved template can be sent. Pick one without changing its text."
        )


def queue_message(
    session: Session,
    member: Member,
    body: str,
    user: User,
    now: datetime,
    template_name: str | None = None,
    proposal_id: int | None = None,
    reply_to_id: int | None = None,
    **job_payload,
) -> Message:
    """Save the message and its send job together. Requires a staff user: there is no other caller."""
    check_can_send(session, member, template_name, now, is_reply=reply_to_id is not None)
    message = Message(
        member_id=member.id,
        direction="out",
        channel=member.channel,
        body=body,
        status="queued",
        template_name=template_name,
        proposal_id=proposal_id,
        reply_to_id=reply_to_id,
        approved_by_id=user.id,
        created_at=now,
    )
    session.add(message)
    session.flush()
    jobs.enqueue(session, "send", f"send:{message.id}", now, message_id=message.id, **job_payload)
    audit.log(
        session,
        now,
        audit.staff(user),
        "message.queued",
        member.id,
        ("message", message.id),
        template=template_name,
    )
    return message


def mark_unknown(session: Session, message: Message, now: datetime, why: str) -> None:
    message.status = "unknown"
    message.error = why
    audit.log(session, now, "system", "message.unknown", message.member_id, ("message", message.id), why=why)


def fail(session: Session, message: Message, now: datetime, why: str) -> None:
    message.status = "failed"
    message.error = why
    audit.log(session, now, "system", "message.failed", message.member_id, ("message", message.id), why=why)


def run_send(job: Job, now: datetime) -> None:
    """Deliver one message. "sending" is committed before the call, so a crash leaves a visible trace."""
    message_id = job.payload["message_id"]
    with new_session() as session:
        message = session.get_one(Message, message_id, with_for_update=True)
        if message.status == "sending":
            mark_unknown(session, message, now, "The app stopped while sending this.")
            session.commit()
            return
        if message.status != "queued":
            return
        member = session.get_one(Member, message.member_id)
        try:
            # Checked again here: the 24 hours may have run out while the message waited for a retry.
            check_can_send(
                session, member, message.template_name, now, is_reply=message.reply_to_id is not None
            )
        except SendBlocked as blocked:
            fail(session, message, now, str(blocked))
            session.commit()
            return
        message.status = "sending"
        session.commit()
        to, body, channel = member.channel_user_id, message.body, message.channel

    outcome, detail = "sent", ""
    try:
        detail = get_channel(channel).send(to, body, message_id, fault=job.payload.get("fault"))
    except ChannelUnavailable as error:
        outcome, detail = "retry", str(error)
    except ChannelRejected as error:
        outcome, detail = "failed", str(error)
    except DeliveryUnknown as error:
        outcome, detail = "unknown", str(error)

    with new_session() as session:
        message = session.get_one(Message, message_id, with_for_update=True)
        if outcome == "sent":
            message.status, message.external_id, message.sent_at, message.error = "sent", detail, now, None
            audit.log(session, now, "system", "message.sent", message.member_id, ("message", message.id))
        elif outcome == "failed":
            fail(session, message, now, detail)
        elif outcome == "unknown":
            mark_unknown(session, message, now, detail)
        else:
            message.status, message.error = "queued", detail
            audit.log(
                session, now, "system", "message.attempt_failed", message.member_id, ("message", message.id),
                attempt=job.attempts, why=detail,
            )  # fmt: skip
        session.commit()
    if outcome == "retry":
        raise ChannelUnavailable(detail)


def send_exhausted(session: Session, job: Job, now: datetime) -> None:
    message = session.get_one(Message, job.payload["message_id"], with_for_update=True)
    if message.status == "sending":
        mark_unknown(session, message, now, "The app stopped while sending this.")
    elif message.status == "queued":
        fail(
            session, message, now, f"Gave up after {job.attempts} attempts: {message.error or job.last_error}"
        )
