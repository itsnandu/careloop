"""The three stall rules. Plain SQL and dates: no AI decides who has stalled."""

from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, aliased

from careloop import audit
from careloop.config import Rules
from careloop.models import LIVE_STALL, UNDECIDED, Event, Proposal, Stall

STALL_NAMES = {
    "missed_check_in": "Missed check-in",
    "late_refill": "Late refill",
    "unbooked_test": "Unbooked blood test",
}


def end_of_day(rules: Rules, now: datetime, days_from_today: int) -> datetime:
    """First instant after the local day that is `days_from_today` away."""
    return rules.start_of(rules.today(now) + timedelta(days=days_from_today + 1))


def missed_check_ins(rules: Rules, now: datetime):
    """The first unanswered check-in since the member last replied, if it is old enough."""
    answered = aliased(Event)
    last_answered = (
        select(func.max(answered.due_at))
        .where(
            answered.member_id == Event.member_id,
            answered.kind == "check_in",
            answered.done_at.is_not(None),
        )
        .correlate(Event)
        .scalar_subquery()
    )
    unanswered = (
        select(
            Event.id,
            Event.member_id,
            Event.due_at,
            func.row_number().over(partition_by=Event.member_id, order_by=Event.due_at).label("nth"),
        )
        .where(
            Event.kind == "check_in",
            Event.done_at.is_(None),
            Event.due_at > func.coalesce(last_answered, datetime(1970, 1, 1, tzinfo=rules.timezone)),
        )
        .subquery()
    )
    return select(unanswered.c.id, unanswered.c.member_id).where(
        unanswered.c.nth == 1, unanswered.c.due_at < end_of_day(rules, now, -rules.checkin_no_reply_days)
    )


def late_refills(rules: Rules, now: datetime):
    return select(Event.id, Event.member_id).where(
        Event.kind == "order",
        Event.done_at.is_(None),
        Event.due_at < end_of_day(rules, now, rules.refill_runout_within_days),
    )


def unbooked_tests(rules: Rules, now: datetime):
    return select(Event.id, Event.member_id).where(
        Event.kind == "test",
        Event.booked_at.is_(None),
        Event.done_at.is_(None),
        Event.due_at < end_of_day(rules, now, -rules.test_unbooked_after_days),
    )


RULES = {
    "missed_check_in": missed_check_ins,
    "late_refill": late_refills,
    "unbooked_test": unbooked_tests,
}


def detect(session: Session, rules: Rules, now: datetime) -> list[Stall]:
    """Insert stalls that are not already known. Unique indexes make a second run a no-op."""
    created = []
    for stall_type, rule in RULES.items():
        for event_id, member_id in session.execute(rule(rules, now)).all():
            stall = session.scalar(
                insert(Stall)
                .values(member_id=member_id, event_id=event_id, type=stall_type, detected_at=now)
                .on_conflict_do_nothing()
                .returning(Stall)
            )
            if stall:
                audit.log(
                    session, now, "system", "stall.detected", member_id, ("stall", stall.id), type=stall_type
                )
                created.append(stall)
    return created


def close(session: Session, stall: Stall, status: str, now: datetime, actor: str) -> None:
    """Close a stall as recovered or dismissed and withdraw any suggestion still waiting."""
    if stall.status not in LIVE_STALL:
        return
    stall.status = status
    if status == "recovered":
        stall.recovered_at = now
    session.execute(
        update(Proposal)
        .where(Proposal.stall_id == stall.id, Proposal.status.in_(UNDECIDED))
        .values(status="withdrawn", decided_at=now)
    )
    audit.log(session, now, actor, f"stall.{status}", stall.member_id, ("stall", stall.id), type=stall.type)


def recover_resolved(session: Session, now: datetime, actor: str, member_id: int | None = None) -> int:
    """Close live stalls whose event has since been answered, ordered or booked."""
    query = (
        select(Stall)
        .join(Event)
        .where(
            Stall.status.in_(LIVE_STALL),
            (Event.done_at.is_not(None)) | ((Event.kind == "test") & Event.booked_at.is_not(None)),
        )
        .with_for_update(of=Stall)
        .execution_options(populate_existing=True)
    )
    if member_id:
        query = query.where(Stall.member_id == member_id)
    resolved = session.scalars(query).all()
    for stall in resolved:
        close(session, stall, "recovered", now, actor)
    return len(resolved)
