"""Incoming messages: save once, check for symptoms, sort the rest."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from careloop import audit, jobs, stalls
from careloop.ai import AIInvalidOutput, AIUnavailable, Brain
from careloop.config import get_rules
from careloop.db import new_session
from careloop.models import UNDECIDED, Event, Job, Member, Message, Proposal
from careloop.symptoms import keyword_hit, normalise

STOP_WORDS = {"stop", "unsubscribe", "stop all", "band karo", "बंद करो"}
MAX_BODY = 4000


@dataclass
class Assessment:
    label: str | None
    source: str  # "keyword" or "ai"
    urgent: bool = False
    failure: str | None = None


def ask_twice(call):
    """One retry when the format is wrong, then give up and let a person take over."""
    try:
        return call()
    except AIInvalidOutput:
        return call()


def assess(text: str, brain: Brain) -> Assessment:
    """Keyword list first, then the brain. Either can escalate; neither can cancel the other."""
    if keyword_hit(text):
        return Assessment("symptom", "keyword", urgent=True)
    try:
        result = ask_twice(lambda: brain.classify(text))
    except AIInvalidOutput:
        return Assessment(None, "ai", failure="The AI gave an unusable answer twice.")
    except AIUnavailable as error:
        return Assessment(None, "ai", failure=f"The AI could not be used ({error}).")
    if result.mentions_symptom or result.label == "symptom":
        return Assessment("symptom", "ai", urgent=True)
    return Assessment(result.label, "ai")


def withdraw_suggestions(session: Session, member_id: int, now: datetime) -> None:
    session.execute(
        update(Proposal)
        .where(Proposal.member_id == member_id, Proposal.status.in_(UNDECIDED), Proposal.source != "staff")
        .values(status="withdrawn", decided_at=now, note="Member reported a symptom")
    )


def escalate(session: Session, message: Message, source: str, now: datetime, **detail) -> None:
    message.label, message.label_source = "symptom", source
    message.is_urgent, message.status = True, "triaged"
    withdraw_suggestions(session, message.member_id, now)
    audit.log(
        session,
        now,
        "system",
        "message.escalated",
        message.member_id,
        ("message", message.id),
        source=source,
        **detail,
    )


def give_to_person(session: Session, message: Message, why: str, now: datetime) -> None:
    message.needs_person, message.person_reason, message.status = True, why, "triaged"
    audit.log(
        session, now, "system", "message.needs_person", message.member_id, ("message", message.id), why=why
    )


def receive(
    session: Session,
    channel: str,
    external_id: str,
    sender: str,
    text: str | None,
    sent_at: datetime,
    now: datetime,
) -> tuple[Message | None, str]:
    """Save an incoming message. Returns (message, outcome); outcome is what the webhook reports.

    text is None for photos, voice notes and other things only a person can judge.
    """
    member = session.scalar(
        select(Member).where(Member.channel == channel, Member.channel_user_id == sender).with_for_update()
    )
    if member is None:
        return None, "unknown_sender"
    # A provider can deliver late, and the 24-hour window counts from when the member wrote.
    sent_at = min(sent_at, now)
    message = session.scalar(
        insert(Message)
        .values(
            member_id=member.id,
            direction="in",
            channel=channel,
            external_id=external_id,
            body=(text or "[photo, voice note or file]")[:MAX_BODY],
            status="received",
            created_at=sent_at,
        )
        .on_conflict_do_nothing(index_elements=["channel", "external_id"])
        .returning(Message)
    )
    if message is None:
        audit.log(session, now, "system", "webhook.duplicate", member.id, external_id=external_id)
        return None, "duplicate"

    member.last_inbound_at = max(filter(None, (member.last_inbound_at, sent_at)))
    audit.log(session, now, "member", "message.received", member.id, ("message", message.id))

    if text is None:
        give_to_person(session, message, "Not a text message, so it was not checked for symptoms.", now)
        return message, "needs_person"
    if hit := keyword_hit(text):
        escalate(session, message, "keyword", now, word=hit)
        mark_check_ins_answered(session, member.id, now)
        return message, "urgent"
    if normalise(text).strip(" .!।") in STOP_WORDS:
        opt_out(session, member, message, "keyword", now)
        return message, "opted_out"
    mark_check_ins_answered(session, member.id, now)
    jobs.enqueue(session, "triage", f"triage:{message.id}", now, message_id=message.id)
    return message, "queued"


def mark_check_ins_answered(session: Session, member_id: int, now: datetime) -> None:
    """Any reply ends a silence."""
    session.execute(
        update(Event)
        .where(
            Event.member_id == member_id,
            Event.kind == "check_in",
            Event.done_at.is_(None),
            Event.due_at <= now,
        )
        .values(done_at=now)
    )
    stalls.recover_resolved(session, now, "system", member_id)


def opt_out(session: Session, member: Member, message: Message, source: str, now: datetime) -> None:
    member.opted_in = False
    message.label, message.label_source = "opt_out", source
    audit.log(session, now, "member", "member.opted_out", member.id, ("message", message.id))
    give_to_person(session, message, "Asked to stop. Messages are now blocked for this member.", now)


def run_triage(job: Job, now: datetime, brain: Brain) -> None:
    message_id = job.payload["message_id"]
    with new_session() as session:
        message = session.get_one(Message, message_id)
        if message.status != "received":
            return
        text = message.body

    result = assess(text, brain)  # may call the LLM, so no transaction is open

    with new_session() as session:
        message = session.get_one(Message, message_id, with_for_update=True)
        if message.status != "received":
            return
        actor = f"ai:{brain.name}" if brain.is_ai else "system"
        if result.failure:
            give_to_person(session, message, f"{result.failure} Read this one yourself.", now)
        elif result.urgent:
            escalate(session, message, result.source, now)
        else:
            message.label, message.label_source, message.status = result.label, result.source, "triaged"
            audit.log(
                session,
                now,
                actor,
                "message.labelled",
                message.member_id,
                ("message", message.id),
                label=result.label,
            )
            if result.label == "opt_out":
                opt_out(session, session.get_one(Member, message.member_id), message, result.source, now)
            elif result.label == "medical_question":
                give_to_person(session, message, "Asks for medical advice, which is never automated.", now)
            else:
                jobs.enqueue(
                    session, "suggest", f"suggest:message:{message.id}", now, message_id=message.id,
                    max_attempts=get_rules().max_attempts,
                )  # fmt: skip
        session.commit()


def triage_exhausted(session: Session, job: Job, now: datetime) -> None:
    message = session.get_one(Message, job.payload["message_id"], with_for_update=True)
    if message.status == "received":
        give_to_person(session, message, "The automatic check did not finish. Read it yourself.", now)
