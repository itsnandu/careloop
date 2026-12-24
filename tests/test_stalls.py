from datetime import timedelta

import pytest

from careloop import seed, stalls, worker
from careloop.models import AuditLog, Job, Stall
from tests.conftest import NOON

DAY = timedelta(days=1)


def found(session):
    return sorted((s.member_id, s.type) for s in session.query(Stall))


@pytest.mark.parametrize(
    "moment", [NOON, NOON - timedelta(hours=11, minutes=59), NOON + timedelta(hours=11, minutes=20)]
)
def test_finds_every_planted_stall_and_no_others(session, rules, moment):
    key = seed.load(session, rules, moment)
    stalls.detect(session, rules, moment)
    assert found(session) == sorted((k["member_id"], k["type"]) for k in key)


def test_running_twice_creates_no_duplicates(session, rules):
    seed.load(session, rules, NOON)
    first = worker.daily_check(session, NOON)
    again = worker.daily_check(session, NOON)
    assert first["found"] == 22 and first["suggestions_queued"] == 22
    assert again == {"found": 0, "recovered": 0, "suggestions_queued": 0}
    assert len(found(session)) == 22


@pytest.mark.parametrize(
    ("kind", "days_from_today", "stalled"),
    [
        ("check_in", -10, True), ("check_in", -9, False),
        ("order", 5, True), ("order", 6, False), ("order", -3, True),
        ("test", -7, True), ("test", -6, False),
    ],
)  # fmt: skip
def test_day_limits(session, rules, add_member, add_event, kind, days_from_today, stalled):
    add_event(add_member(), kind, NOON + days_from_today * DAY)
    assert bool(stalls.detect(session, rules, NOON)) is stalled


def test_a_newer_reply_ends_the_silence(session, rules, add_member, add_event):
    member = add_member()
    add_event(member, "check_in", NOON - 17 * DAY)
    add_event(member, "check_in", NOON - 10 * DAY, done_at=NOON - 9 * DAY)
    add_event(member, "check_in", NOON - 3 * DAY)
    assert not stalls.detect(session, rules, NOON)


def test_weekly_silence_is_one_stall_not_one_per_week(session, rules, add_member, add_event):
    member = add_member()
    for week in range(1, 6):
        add_event(member, "check_in", NOON - week * 7 * DAY)
    assert len(stalls.detect(session, rules, NOON)) == 1
    assert not stalls.detect(session, rules, NOON + 7 * DAY)


def test_booked_test_and_placed_order_are_not_stalls(session, rules, add_member, add_event):
    member = add_member()
    add_event(member, "test", NOON - 20 * DAY, booked_at=NOON - 2 * DAY)
    add_event(member, "order", NOON + DAY, done_at=NOON - DAY)
    assert not stalls.detect(session, rules, NOON)


def test_recovers_when_the_event_is_done(session, rules, add_member, add_event):
    event = add_event(add_member(), "order", NOON + DAY)
    [stall] = stalls.detect(session, rules, NOON)
    event.done_at = NOON + DAY
    assert worker.daily_check(session, NOON + DAY)["recovered"] == 1
    session.refresh(stall)
    assert stall.status == "recovered" and stall.recovered_at == NOON + DAY


def test_dismissed_stall_does_not_come_back(session, rules, add_member, add_event):
    add_event(add_member(), "test", NOON - 9 * DAY)
    [stall] = stalls.detect(session, rules, NOON)
    stalls.close(session, stall, "dismissed", NOON, "system")
    session.flush()
    assert not stalls.detect(session, rules, NOON + DAY)


def test_daily_job_runs_once_a_day_and_only_after_the_set_time(session):
    early = NOON.replace(hour=2, minute=0)  # 07:30 in India
    worker.schedule_daily_check(early)
    assert session.query(Job).count() == 0
    for hour in (3, 4, 5):  # 08:30, 09:30, 10:30
        worker.schedule_daily_check(NOON.replace(hour=hour, minute=0))
    assert session.query(Job).count() == 1
    worker.schedule_daily_check(NOON + DAY)
    assert session.query(Job).count() == 2
    worker.drain(NOON + DAY)
    assert session.query(AuditLog).filter_by(action="daily_check.finished").count() == 2
