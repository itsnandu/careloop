from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import httpx
import pytest

from careloop import decisions, jobs, sending, worker
from careloop.breakit import FAULTS
from careloop.channels import ChannelRejected, ChannelUnavailable, DeliveryUnknown, SimulatedCrash, Telegram
from careloop.db import new_session
from careloop.models import AuditLog, Job, Message
from careloop.sending import SendBlocked, queue_message
from careloop.templates import offered_slots
from tests.conftest import NOON

HOUR = timedelta(hours=1)


def delivered(session):
    return session.query(AuditLog).filter_by(action="simulator.delivered").count()


def queue(session, member, staff, now=NOON, template="check_in_nudge", **options):
    message = queue_message(session, member, "Hello", staff, now, template, **options)
    session.commit()
    return message


def test_sends_once(session, add_member, staff):
    message = queue(session, add_member(), staff)
    worker.drain(NOON)
    session.refresh(message)
    assert message.status == "sent" and message.external_id and delivered(session) == 1
    assert worker.drain(NOON + HOUR) == 0


@pytest.mark.parametrize(("hours", "allowed"), [(23.9, True), (24, False), (None, False)])
def test_free_text_needs_the_24_hour_window(session, add_member, staff, hours, allowed):
    member = add_member(last_inbound_at=NOON - hours * HOUR if hours else None)
    if allowed:
        queue(session, member, staff, template=None)
    else:
        with pytest.raises(SendBlocked, match="24 hours"):
            queue(session, member, staff, template=None)
    queue(session, member, staff)  # an approved template is always fine


def test_no_consent_means_no_message(session, add_member, staff):
    with pytest.raises(SendBlocked, match="not agreed"):
        queue(session, add_member(opted_in=False, last_inbound_at=NOON), staff)


def test_window_is_checked_again_at_send_time(session, add_member, staff):
    member = add_member(last_inbound_at=NOON - 23 * HOUR)
    message = queue(session, member, staff, template=None)
    worker.drain(NOON + 2 * HOUR)
    session.refresh(message)
    assert message.status == "failed" and "24 hours" in message.error and delivered(session) == 0


def test_opting_out_stops_a_queued_message(session, add_member, staff):
    member = add_member()
    message = queue(session, member, staff)
    member.opted_in = False
    session.commit()
    worker.drain(NOON)
    session.refresh(message)
    assert message.status == "failed" and delivered(session) == 0


def test_outage_retries_with_growing_gaps_then_fails(session, add_member, staff):
    message = queue(session, add_member(), staff, fault="service_down")
    now, gaps = NOON, []
    while (job := worker.run_one(now)).status == "queued":
        gaps.append((job.run_at - now).total_seconds())
        assert worker.run_one(job.run_at - timedelta(seconds=1)) is None
        now = job.run_at
    assert gaps == [30, 120, 480, 1920]
    session.refresh(message)
    assert job.status == "failed" and message.status == "failed" and "Gave up after 5" in message.error


def crash(session, member, staff):
    message = queue(session, member, staff, fault="crash_after_send")
    with pytest.raises(SimulatedCrash):
        worker.run_one(NOON)
    session.refresh(message)
    assert message.status == "sending"
    return message


def test_crash_after_send_is_unknown_and_never_resent(session, add_member, staff):
    message = crash(session, add_member(), staff)
    assert worker.recover_crashed(NOON + timedelta(seconds=60)) == 0  # may still be running
    assert worker.recover_crashed(NOON + timedelta(seconds=121)) == 1
    worker.drain(NOON + 24 * HOUR)
    session.refresh(message)
    assert message.status == "unknown" and delivered(session) == 1


def test_staff_can_send_an_unknown_message_again(session, add_member, staff):
    message = crash(session, add_member(), staff)
    worker.recover_crashed(NOON + timedelta(seconds=121))
    decisions.send_again(session, staff, message.id, NOON + HOUR)
    session.commit()
    worker.drain(NOON + HOUR)
    session.refresh(message)
    assert message.status == "sent" and delivered(session) == 2


def test_crash_before_sending_is_safe_to_retry(session, add_member, staff):
    message = queue(session, add_member(), staff)
    with new_session() as other:
        jobs.claim(other, NOON)  # the process dies right after this commit
        other.commit()
    worker.recover_crashed(NOON + timedelta(seconds=121))
    worker.drain(NOON + HOUR)
    session.refresh(message)
    assert message.status == "sent" and delivered(session) == 1


def test_two_workers_never_take_the_same_job(session, add_member, staff):
    member = add_member()
    for _ in range(12):
        queue(session, member, staff)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: worker.drain(NOON), range(4)))
    assert delivered(session) == 12
    assert {m.status for m in session.query(Message)} == {"sent"}


def test_symptom_holds_other_messages(session, add_member, staff):
    member = add_member(last_inbound_at=NOON)
    waiting = queue(session, member, staff)
    urgent = Message(
        member_id=member.id, direction="in", body="dizzy", status="triaged", is_urgent=True, created_at=NOON
    )
    session.add(urgent)
    session.commit()
    worker.drain(NOON)
    session.refresh(waiting)
    assert waiting.status == "failed" and "symptom" in waiting.error
    reply = decisions.reply(session, staff, urgent.id, "Calling you now", NOON)
    session.commit()
    worker.drain(NOON)
    session.refresh(reply)
    assert reply.status == "sent"


def test_only_one_module_can_reach_a_channel():
    """The AI modules never import sending or channels code that delivers."""
    import inspect

    from careloop import agent, ai, offline

    for module in (agent, ai, offline):
        source = inspect.getsource(module)
        assert "queue_message" not in source and "channels" not in source and "run_send" not in source


def telegram(handler):
    return Telegram("123:token", httpx.MockTransport(handler))


def raising(error):
    def handler(request):
        raise error("boom", request=request)

    return handler


@pytest.mark.parametrize(
    ("handler", "expected"),
    [
        (raising(httpx.ConnectError), ChannelUnavailable),
        (raising(httpx.ReadTimeout), DeliveryUnknown),
        (lambda r: httpx.Response(429), ChannelUnavailable),
        (lambda r: httpx.Response(500), DeliveryUnknown),
        (lambda r: httpx.Response(403), ChannelRejected),
    ],
)
def test_telegram_errors_say_whether_a_retry_is_safe(handler, expected):
    with pytest.raises(expected) as caught:
        telegram(handler).send("42", "hi", 1)
    assert "token" not in str(caught.value)


def test_telegram_success_returns_the_message_id():
    ok = telegram(lambda r: httpx.Response(200, json={"ok": True, "result": {"message_id": 7}}))
    assert ok.send("42", "hi", 1) == "42:7"


def test_unknown_delivery_is_not_retried(session, add_member, staff, monkeypatch):
    class Flaky:
        def send(self, *args, **kwargs):
            raise DeliveryUnknown("dropped")

    monkeypatch.setattr(sending, "get_channel", lambda name: Flaky())
    message = queue(session, add_member(), staff)
    worker.drain(NOON)
    session.refresh(message)
    assert message.status == "unknown" and session.query(Job).one().status == "done"


def test_slots_skip_sunday(rules):
    saturday = NOON + timedelta(days=3)
    assert offered_slots(rules, saturday) == "Mon 28 Dec at 10:00 am or Tue 29 Dec at 4:30 pm"


@pytest.mark.parametrize("name", FAULTS)
def test_break_it(session, add_member, staff, name):
    add_member()
    report = FAULTS[name].run(staff)
    assert report.passed, report.steps
