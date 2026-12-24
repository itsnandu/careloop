"""Suggest a follow-up for a stall or a message. Reads only; staff decide."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from careloop import audit
from careloop.ai import AIInvalidOutput, AIUnavailable, Brain, Case, Suggestion, Tool
from careloop.config import Rules, get_rules
from careloop.db import new_session
from careloop.models import LIVE_STALL, UNDECIDED, Event, Job, Member, Message, Proposal, Stall
from careloop.sending import has_open_urgent
from careloop.stalls import STALL_NAMES
from careloop.templates import TEMPLATES, allowed_for, language_for, render
from careloop.triage import ask_twice

MAX_REASON = 600


def read_only_session() -> Session:
    """Postgres itself rejects any write made through this session."""
    session = new_session()
    session.connection(execution_options={"postgresql_readonly": True})
    return session


def make_tools(member_id: int, now: datetime, rules: Rules, seen: set[str]) -> list[Tool]:
    """Three tools bound to one member. They take no arguments, so no prompt can widen them."""

    def days_ago(moment: datetime | None) -> int | None:
        return (rules.today(now) - rules.today(moment)).days if moment else None

    def ref(kind: str, id_: int) -> str:
        seen.add(f"{kind}:{id_}")
        return f"{kind}:{id_}"

    def profile() -> dict:
        with read_only_session() as session:
            member = session.get_one(Member, member_id)
            return {
                "ref": ref("member", member.id),
                "first_name": member.name.split()[0],
                "stage": member.stage,
                "opted_in_to_messages": member.opted_in,
                "last_message_days_ago": days_ago(member.last_inbound_at),
            }

    def events() -> list[dict]:
        with read_only_session() as session:
            rows = session.scalars(
                select(Event).where(Event.member_id == member_id).order_by(Event.due_at.desc()).limit(25)
            )
            return [
                {
                    "ref": ref("event", e.id),
                    "kind": e.kind,
                    "title": e.title,
                    "due_days_ago": days_ago(e.due_at),
                    "booked_days_ago": days_ago(e.booked_at),
                    "done_days_ago": days_ago(e.done_at),
                }
                for e in rows
            ]

    def messages() -> list[dict]:
        with read_only_session() as session:
            rows = session.scalars(
                select(Message)
                .where(Message.member_id == member_id)
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(20)
            ).all()
            return [
                {
                    "ref": ref("message", m.id),
                    "from": "member" if m.direction == "in" else "staff",
                    "days_ago": days_ago(m.created_at),
                    "text": m.body,
                }
                for m in reversed(rows)
            ]

    return [
        Tool("get_member_profile", "The member's first name, programme stage and message consent.", profile),
        Tool(
            "get_recent_events",
            "The last 25 check-ins, medicine orders, blood tests and consults, newest first. "
            "For a check-in, due is when it was sent and done is when the member replied. "
            "For an order, due is when the medicine runs out and done is when the next supply was ordered. "
            "Negative days_ago values are in the future; null means it has not happened.",
            events,
        ),
        Tool("get_recent_messages", "The last 20 messages to and from the member, oldest first.", messages),
    ]


def case_for_stall(stall: Stall, now: datetime, rules: Rules) -> Case:
    seen: set[str] = set()
    names = allowed_for(stall.type)
    return Case(
        situation=stall.type,
        summary=f"Case: {STALL_NAMES[stall.type]}. The member has stalled and staff want to follow up.",
        trigger_ref=f"event:{stall.event_id}",
        templates={n: TEMPLATES[n].use_when for n in names},
        tools=make_tools(stall.member_id, now, rules, seen),
        seen_refs=seen,
    )


def case_for_message(message: Message, now: datetime, rules: Rules) -> Case:
    seen: set[str] = set()
    situation = message.label if message.label and allowed_for(message.label) else "general"
    return Case(
        situation=situation,
        summary=f"Case: the member sent a message sorted as {situation}. Suggest a reply to it.",
        trigger_ref=f"message:{message.id}",
        templates={n: TEMPLATES[n].use_when for n in allowed_for(situation)},
        tools=make_tools(message.member_id, now, rules, seen),
        seen_refs=seen,
    )


def suggest(case: Case, brain: Brain) -> Suggestion:
    """Ask once, check the answer against the records actually read, and retry once if it is wrong."""

    def attempt() -> Suggestion:
        case.seen_refs.clear()
        result = brain.suggest(case)
        if result.template_name not in case.templates:
            raise AIInvalidOutput("picked a template that is not allowed here")
        if not result.evidence:
            raise AIInvalidOutput("gave no evidence")
        if invented := [e.ref for e in result.evidence if e.ref not in case.seen_refs]:
            raise AIInvalidOutput(f"cited records it never read: {', '.join(invented)[:80]}")
        if not result.reason.strip() or len(result.reason) > MAX_REASON:
            raise AIInvalidOutput("reason is empty or too long")
        return result

    return ask_twice(attempt)


def _load_case(session: Session, job: Job, now: datetime, rules: Rules):
    """Return (member, stall, message, case), or None if the case no longer needs a suggestion."""
    if stall_id := job.payload.get("stall_id"):
        stall = session.get_one(Stall, stall_id, with_for_update=True)
        undecided = select(Proposal.id).where(Proposal.stall_id == stall.id, Proposal.status.in_(UNDECIDED))
        if stall.status not in LIVE_STALL or session.scalar(undecided.limit(1)):
            return None
        member, message, case = (
            session.get_one(Member, stall.member_id),
            None,
            case_for_stall(stall, now, rules),
        )
    else:
        message = session.get_one(Message, job.payload["message_id"], with_for_update=True)
        exists = select(Proposal.id).where(Proposal.trigger_message_id == message.id)
        if message.handled_at or session.scalar(exists):
            return None
        member, stall, case = (
            session.get_one(Member, message.member_id),
            None,
            case_for_message(message, now, rules),
        )
    if has_open_urgent(session, member.id):
        return None  # a person is dealing with this member; the daily check will come back to it
    return member, stall, message, case


def save_proposal(
    session: Session,
    job: Job,
    now: datetime,
    brain: Brain,
    suggestion: Suggestion | None,
    why_not: str | None,
) -> Proposal | None:
    rules = get_rules()
    loaded = _load_case(session, job, now, rules)
    if loaded is None:
        return None
    member, stall, message, _ = loaded
    proposal = Proposal(
        member_id=member.id,
        stall_id=stall.id if stall else None,
        trigger_message_id=message.id if message else None,
        source="ai" if brain.is_ai else "offline",
        model=brain.name,
        status="pending" if suggestion else "needs_person",
        note=why_not,
        created_at=now,
    )
    if suggestion:
        proposal.reason_code = suggestion.reason_code
        proposal.reason = suggestion.reason.strip()
        proposal.evidence = [e.model_dump() for e in suggestion.evidence]
        proposal.template_name = suggestion.template_name
        proposal.language = language_for(session, member.id)
        proposal.draft = render(suggestion.template_name, member, rules, now, proposal.language)
    session.add(proposal)
    session.flush()
    audit.log(
        session, now, f"ai:{brain.name}" if brain.is_ai else "system",
        "proposal.suggested" if suggestion else "proposal.needs_person",
        member.id, ("proposal", proposal.id),
        reason=proposal.reason_code, template=proposal.template_name, why=why_not,
    )  # fmt: skip
    return proposal


def run_suggest(job: Job, now: datetime, brain: Brain) -> None:
    with new_session() as session:
        loaded = _load_case(session, job, now, get_rules())
        if loaded is None:
            return
        member, _, _, case = loaded
        opted_in = member.opted_in
        session.rollback()  # release the row locks before calling the LLM

    suggestion, why_not = None, None
    if not opted_in:
        why_not = "Has not agreed to receive messages. Phone them, then close this."
    else:
        try:
            suggestion = suggest(case, brain)
        except AIInvalidOutput as error:
            why_not = f"No suggestion: the AI gave an unusable answer twice ({error})."
        except AIUnavailable:
            raise  # the worker retries with growing gaps, then calls suggest_exhausted

    with new_session() as session:
        save_proposal(session, job, now, brain, suggestion, why_not)
        session.commit()


def suggest_exhausted(session: Session, job: Job, now: datetime, brain: Brain) -> None:
    save_proposal(session, job, now, brain, None, f"No suggestion: {job.last_error}")
