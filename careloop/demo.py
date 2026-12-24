"""What makes the public demo worth opening: past cases that are already closed, and a nightly fresh start.

The past cases are invented, so the dashboard has something to show. They sit in their own labelled section, are
never added to the live numbers or the Quality page, and are not used by `python -m careloop eval`.
"""

import logging
import random
from datetime import datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from careloop import audit, seed, worker
from careloop.config import Rules, get_rules, get_settings
from careloop.db import new_session
from careloop.models import AuditLog, Event, Member, Message, Proposal, Stall, User
from careloop.templates import language_for, render

log = logging.getLogger("careloop.demo")
HISTORY = "example history"  # stored as the proposal's model, so no screen credits these to an AI
HISTORY_ADDED = "example_history.added"
RESET_LOCK = 7_205_001  # any fixed number; stops two processes resetting at once

CASES = {"missed_check_in": 12, "late_refill": 9, "unbooked_test": 8}
CLOSED_EVERY = {"missed_check_in": 3, "late_refill": 5, "unbooked_test": 4}  # every nth case did not recover
TEMPLATES_USED = {
    "missed_check_in": ("check_in_nudge", "check_in_new_time", "check_in_after_travel"),
    "late_refill": ("refill_reminder", "refill_delivery_help", "payment_options"),
    "unbooked_test": ("test_booking_slots", "test_how_to_book"),
}
REPLIES = {
    "missed_check_in": {
        "en": "Sorry, it has been a busy few days. Tomorrow works for me",
        "hi": "माफ़ कीजिए, काम बहुत ज़्यादा था। कल बात करते हैं",
        "hinglish": "Sorry ji, kaam bahut zyada tha. Kal baat karte hain",
    },
    "late_refill": {
        "en": "Yes, please send the next one",
        "hi": "हाँ, अगला भेज दीजिए",
        "hinglish": "Haan ji, agla bhej dijiye",
    },
    "unbooked_test": {
        "en": "The first time you gave works for me",
        "hi": "पहला वाला समय ठीक रहेगा",
        "hinglish": "Pehla wala time theek hai mere liye",
    },
}
CLOSED_NOTES = {
    "missed_check_in": "Phoned them. Taking a break from check-ins this month",
    "late_refill": "Phoned them. The order was already on its way",
    "unbooked_test": "Phoned them. They had booked a lab themselves",
}


def add_history(session: Session, rules: Rules, now: datetime, stalled: set[int]) -> int:
    """Turn some old, settled events of members who are fine today into past cases. Returns how many."""
    rng = random.Random(seed.DEFAULT_SEED)
    today = rules.today(now)
    staff = session.scalar(select(User).where(User.username == "staff"))
    free = session.scalars(
        select(Member)
        .where(Member.channel == "simulator", Member.opted_in, Member.id.not_in(stalled))
        .order_by(Member.id)
    ).all()

    def at(days_ago: int, hour: int, minute: int = 0) -> datetime:
        return datetime.combine(today - timedelta(days=days_ago), time(hour, minute), rules.timezone)

    def age(moment: datetime) -> int:
        return (today - rules.today(moment)).days

    def events(member: Member, kind: str) -> list[Event]:
        return session.scalars(
            select(Event).where(Event.member_id == member.id, Event.kind == kind).order_by(Event.due_at)
        ).all()

    def quiet(member: Member, start: datetime, end: datetime) -> bool:
        wrote = select(Message.id).where(
            Message.member_id == member.id, Message.direction == "in", Message.created_at.between(start, end)
        )
        return session.scalar(wrote.limit(1)) is None

    def add_case(
        member: Member, event: Event, kind: str, found_age: int, days: int, recovered: bool
    ) -> datetime:
        """The case itself: found in the morning, decided the same day, closed `days` later."""
        found = at(found_age, 8, 1)
        decided = at(found_age, rng.randrange(9, 17), rng.randrange(60))
        closed = at(found_age - days, rng.randrange(17, 21), rng.randrange(60)) if recovered else decided
        stall = Stall(
            member_id=member.id, event_id=event.id, type=kind, detected_at=found,
            status="recovered" if recovered else "dismissed", recovered_at=closed if recovered else None,
        )  # fmt: skip
        session.add(stall)
        session.flush()
        template, language = rng.choice(TEMPLATES_USED[kind]), language_for(session, member.id)
        draft = render(template, member, rules, decided, language)
        proposal = Proposal(
            member_id=member.id, stall_id=stall.id, source="staff", model=HISTORY, reason="A made-up past case.",
            template_name=template, language=language, draft=draft, status="approved" if recovered else "rejected",
            final_text=draft if recovered else None, note=None if recovered else CLOSED_NOTES[kind],
            decided_by_id=staff.id, decided_at=decided, created_at=found,
        )  # fmt: skip
        session.add(proposal)
        session.flush()
        if recovered:
            session.add(
                Message(
                    member_id=member.id, direction="out", channel="simulator", body=draft, status="sent",
                    template_name=template, proposal_id=proposal.id, approved_by_id=staff.id,
                    created_at=decided, sent_at=decided,
                )
            )  # fmt: skip
            session.add(
                Message(
                    member_id=member.id, direction="in", channel="simulator", body=REPLIES[kind][language],
                    status="triaged", label="general", label_source="seed", created_at=closed, handled_at=closed,
                )
            )  # fmt: skip
            member.last_inbound_at = max(filter(None, (member.last_inbound_at, closed)))
        session.flush()
        return closed

    def missed_check_in(member: Member, recovered: bool) -> bool:
        sent = [e for e in events(member, "check_in") if 28 <= age(e.due_at) <= 62]
        rng.shuffle(sent)
        for event in sent:
            first = age(event.due_at)
            # Found ten days after the check-in that went unanswered, and over before the check-in after next.
            days = rng.randrange(0, 4)
            if not quiet(member, event.due_at, at(first - 14, 9)):
                continue
            closed = add_case(member, event, "missed_check_in", first - 10, days, recovered)
            for silent in events(member, "check_in"):
                if first - 7 <= age(silent.due_at) <= first:
                    silent.done_at = closed if recovered else None
            return True
        return False

    def late_refill(member: Member, recovered: bool) -> bool:
        event = next((e for e in events(member, "order") if e.due_at < now and age(e.due_at) >= 5), None)
        if event is None:
            return False
        found = age(event.due_at) + rules.refill_runout_within_days
        event.done_at = add_case(member, event, "late_refill", found, rng.randrange(0, 5), recovered)
        return True

    def unbooked_test(member: Member, recovered: bool) -> bool:
        past, following = events(member, "test")[0], events(member, "test")[-1]
        if following.due_at < now:
            return False
        due = 90 + age(following.due_at)  # tests are quarterly
        found = due - rules.test_unbooked_after_days
        past.due_at = at(due, 8)
        past.booked_at = add_case(member, past, "unbooked_test", found, rng.randrange(0, 6), recovered)
        past.done_at = past.booked_at + timedelta(days=2)
        return True

    makers = {"missed_check_in": missed_check_in, "late_refill": late_refill, "unbooked_test": unbooked_test}
    total = 0
    for kind, wanted in CASES.items():
        made = 0
        for member in rng.sample(free, len(free)):
            if made == wanted:
                break
            made += makers[kind](member, recovered=(made + 1) % CLOSED_EVERY[kind] != 0)
        total += made
    # Live cases are the ones found from this moment on. The audit log gets this one honest line, not a fake trail.
    audit.log(session, now, "system", HISTORY_ADDED, cases=total)
    return total


def history_until(session: Session) -> datetime | None:
    """Stalls found before this moment are example history. None if there is none."""
    return session.scalar(select(func.max(AuditLog.at)).where(AuditLog.action == HISTORY_ADDED))


def fill(session: Session, now: datetime, seed_value: int = seed.DEFAULT_SEED) -> list[dict]:
    """Sample members, past cases and a first daily check, into empty tables that already hold the logins."""
    key = seed.load(session, get_rules(), now, seed_value)
    add_history(session, get_rules(), now, {k["member_id"] for k in key})
    worker.daily_check(session, now)
    return key


def start_over(session: Session, now: datetime, actor: str) -> None:
    """Delete everything except the logins and create the sample data again. The caller commits."""
    seed.clear(session, keep_users=True)
    audit.log(session, now, actor, "sample_data.reset")
    fill(session, now)


def real_chats(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(Member).where(Member.channel != "simulator"))


def reset_if_due(now: datetime) -> bool:
    """Once a night, if DEMO_RESET is on. Never while a real person's chat is connected."""
    rules = get_rules()
    if not get_settings().demo_reset or rules.local(now).time() < rules.demo_reset_time:
        return False
    with new_session() as session:
        due_since = datetime.combine(rules.today(now), rules.demo_reset_time, rules.timezone)
        last = history_until(session)
        if (last and last >= due_since) or real_chats(session):
            return False
        if not session.scalar(select(func.pg_try_advisory_xact_lock(RESET_LOCK))):
            return False
        start_over(session, now, "system")
        session.commit()
    log.info("the demo started over")
    return True
