import hashlib

import pytest

from careloop import worker
from careloop.ai import AIInvalidOutput, AIUnavailable
from careloop.config import ROOT
from careloop.db import new_session
from careloop.models import Event, Job, Member, Message, Proposal
from careloop.offline import OfflineBrain
from careloop.symptoms import keyword_hit
from careloop.triage import assess, receive
from tests.conftest import NOON, label


def arrive(member, text, external_id="m1", now=NOON):
    with new_session() as session:
        _, outcome = receive(session, member.channel, external_id, member.channel_user_id, text, now, now)
        session.commit()
        return outcome


def only_message(session):
    session.expire_all()
    return session.query(Message).filter_by(direction="in").one()


@pytest.mark.parametrize(
    "text",
    ["I have a HEADACHE", "chest pain", "मुझे बुखार है", "kal se chakkar aa rahe hain", "can’t breathe",
     "loose  motions since morning", "di\u200bzzy", "Pet mein dard"],
)  # fmt: skip
def test_keywords_catch(text):
    assert keyword_hit(text)


@pytest.mark.parametrize(
    "text", ["Thanks, painted the house today", "See you Saturday", "मौसम अच्छा है", "champion!"]
)
def test_keywords_match_whole_words(text):
    assert keyword_hit(text) is None


def test_keyword_escalates_without_asking_the_ai(session, add_member, fake_brain):
    assert arrive(add_member(), "feeling dizzy") == "urgent"
    brain = fake_brain(label("general"))
    worker.drain(NOON, brain)
    message = only_message(session)
    assert brain.calls == 0
    assert message.is_urgent and message.label == "symptom" and message.label_source == "keyword"
    assert session.query(Proposal).count() == 0


@pytest.mark.parametrize("answer", [label("general", symptom=True), label("symptom", symptom=False)])
def test_ai_can_escalate_what_keywords_miss(session, add_member, fake_brain, answer):
    assert arrive(add_member(), "I cannot keep food down") == "queued"
    worker.drain(NOON, fake_brain(answer))
    assert only_message(session).is_urgent
    assert session.query(Proposal).count() == 0


def test_neither_check_can_cancel_the_other(fake_brain):
    assert assess("I feel dizzy", fake_brain(label("general"))).urgent
    assert assess("something odd", fake_brain(label("symptom", symptom=True))).urgent


def test_same_webhook_twice_is_saved_once(session, add_member):
    member = add_member()
    assert [arrive(member, "hello"), arrive(member, "hello")] == ["queued", "duplicate"]
    assert session.query(Message).count() == 1
    assert session.query(Job).count() == 1


@pytest.mark.parametrize("error", [AIInvalidOutput("bad"), AIUnavailable("down")])
def test_ai_failure_goes_to_a_person(session, add_member, fake_brain, error):
    arrive(add_member(), "can we talk")
    brain = fake_brain(error)
    worker.drain(NOON, brain)
    message = only_message(session)
    assert message.needs_person and not message.is_urgent
    assert brain.calls == (2 if isinstance(error, AIInvalidOutput) else 1)
    assert session.query(Proposal).count() == 0


def test_one_bad_answer_is_retried(session, add_member, fake_brain):
    arrive(add_member(), "please call later")
    worker.run_one(NOON, brain=fake_brain(AIInvalidOutput("bad"), label("scheduling")))
    assert only_message(session).label == "scheduling"


def test_medical_questions_get_a_person_and_no_suggestion(session, add_member, fake_brain):
    arrive(add_member(), "should I take two tablets")
    worker.drain(NOON, fake_brain(label("medical_question")))
    assert only_message(session).needs_person
    assert session.query(Proposal).count() == 0


def test_photo_goes_to_a_person(session, add_member):
    assert arrive(add_member(), None) == "needs_person"
    assert only_message(session).needs_person


@pytest.mark.parametrize("text", ["STOP", "stop.", "बंद करो"])
def test_stop_blocks_messages_at_once(session, add_member, text):
    member = add_member()
    assert arrive(member, text) == "opted_out"
    session.refresh(member)
    assert member.opted_in is False


def test_any_reply_answers_waiting_check_ins(session, add_member, add_event, rules):
    member = add_member()
    event = add_event(member, "check_in", NOON.replace(day=5))
    worker.daily_check(session, NOON)
    session.commit()
    arrive(member, "Hi, back now")
    session.expire_all()
    assert session.get(Event, event.id).done_at == NOON
    assert session.execute(__import__("sqlalchemy").text("SELECT status FROM stalls")).scalar() == "recovered"


def test_late_delivery_does_not_stretch_the_window(session, add_member):
    member = add_member()
    written = NOON.replace(day=20)
    with new_session() as other:
        receive(other, "simulator", "late", member.channel_user_id, "hello", written, NOON)
        other.commit()
    session.refresh(member)
    assert member.last_inbound_at == written


def test_unknown_sender_is_not_saved(session):
    ghost = Member(name="x", channel="simulator", channel_user_id="nobody")
    assert arrive(ghost, "hello") == "unknown_sender"
    assert session.query(Message).count() == 0


def test_test_messages_are_frozen_and_varied():
    from careloop.evaluate import load_messages

    raw = (ROOT / "data" / "test_messages.jsonl").read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha256(raw).hexdigest() == (ROOT / "data" / "test_messages.sha256").read_text().split()[0]
    messages = load_messages()
    assert len(messages) == 50
    assert sum(m["label"] == "symptom" for m in messages) >= 15
    assert {m["lang"] for m in messages} == {"en", "hi", "hinglish"}


def test_offline_baseline_answers_in_the_agreed_format():
    assert OfflineBrain().classify("Where is my parcel?").label == "refill_order"
