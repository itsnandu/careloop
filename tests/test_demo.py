import re
from collections import Counter
from datetime import timedelta

import pytest

from careloop import demo, seed, stalls, worker
from careloop.config import get_rules, get_settings
from careloop.db import utcnow
from careloop.models import LANGUAGES, AuditLog, Event, Job, Member, Message, Proposal, Stall
from careloop.offline import OfflineBrain
from careloop.templates import TEMPLATES, language_for, language_of, offered_slots, render
from tests.conftest import NOON

DAY = timedelta(days=1)


@pytest.fixture
def filled(session):
    demo.fill(session, NOON)
    session.commit()


@pytest.fixture
def resets(monkeypatch):
    monkeypatch.setattr(get_settings(), "demo_reset", True)


# Example history ------------------------------------------------------------------------------------


@pytest.mark.parametrize("days", [0, 1, 2, 3, 4, 5, 6, 45])
def test_history_leaves_the_planted_stalls_alone(session, rules, days):
    now = NOON + days * DAY
    key = demo.fill(session, now)
    until = demo.history_until(session)
    live = session.query(Stall).filter(Stall.detected_at >= until)
    past = session.query(Stall).filter(Stall.detected_at < until)
    assert sorted((s.member_id, s.type) for s in live) == sorted((k["member_id"], k["type"]) for k in key)
    assert Counter(s.type for s in past) == demo.CASES
    assert {s.status for s in past} == {"recovered", "dismissed"}
    assert not stalls.detect(session, rules, now), "history must not create new stalls"


def test_history_is_consistent(session, rules, filled):
    until = demo.history_until(session)
    for stall in session.query(Stall).filter(Stall.detected_at < until):
        proposal = session.query(Proposal).filter_by(stall_id=stall.id).one()
        assert stall.detected_at < proposal.decided_at < NOON
        sent = session.query(Message).filter_by(proposal_id=proposal.id).all()
        if stall.status == "recovered":
            assert proposal.decided_at < stall.recovered_at < NOON and len(sent) == 1
        else:
            assert stall.recovered_at is None and not sent and proposal.note
        # Each case would really have been found that morning, going by its event.
        due = rules.today(stall.event.due_at)
        found = rules.today(stall.detected_at)
        limit = {"missed_check_in": 10, "late_refill": -5, "unbooked_test": 7}[stall.type]
        assert (found - due).days == limit
        settled = stall.event.booked_at if stall.type == "unbooked_test" else stall.event.done_at
        if stall.status == "recovered":
            assert settled == stall.recovered_at
    assert not session.query(Message).filter(Message.created_at > NOON).count()
    assert not session.query(Event).filter(Event.done_at > NOON).count()


def test_history_is_the_same_every_time(session):
    def snapshot():
        demo.start_over(session, NOON, "system")
        session.commit()
        return [
            (s.member_id, s.type, s.status, s.recovered_at) for s in session.query(Stall).order_by(Stall.id)
        ]

    assert snapshot() == snapshot()


def test_dashboard_keeps_history_apart_and_quality_ignores_it(browser, session):
    demo.fill(session, utcnow())
    session.commit()
    client = browser("staff")
    page = re.sub(r"<[^>]+>|\s+", " ", client.get("/dashboard").text)
    page = re.sub(r"\s+", " ", page)
    live, past = page.split("Example history")
    assert "22 of 22 stalls found" in live and "Members recovered 0" in live and "Messages sent 0" in live
    assert "29 past cases are invented" in past and "They are not results" in past
    assert "No decisions yet" in client.get("/quality").text


def test_dashboard_without_history(browser, session, seeded):
    page = browser("staff").get("/dashboard").text
    assert "Example history" not in page and "stalls found" in page


# Nightly reset --------------------------------------------------------------------------------------


def test_demo_starts_over_once_a_night(session, filled, resets):
    session.get(Member, 1).name = "Changed"
    session.commit()
    assert not demo.reset_if_due(NOON)
    before = (NOON + DAY).replace(hour=21, minute=0) - DAY  # 02:30 in India the next morning
    assert not demo.reset_if_due(before)
    assert demo.reset_if_due(before + timedelta(minutes=31))
    assert not demo.reset_if_due(before + timedelta(minutes=32))
    session.expire_all()
    assert session.get(Member, 1).name != "Changed"
    assert session.query(Proposal).filter_by(status="pending").count() == 0
    worker.drain(before + timedelta(minutes=33), OfflineBrain())
    assert session.query(Proposal).filter_by(status="pending").count() > 15


def test_reset_is_off_by_default(session, filled):
    assert not demo.reset_if_due(NOON + 3 * DAY)


def test_reset_waits_while_a_real_chat_is_connected(session, filled, resets):
    session.get(Member, 5).channel = "telegram"
    session.commit()
    assert not demo.reset_if_due(NOON + DAY)
    session.expire_all()
    assert session.get(Member, 5).channel == "telegram"


def test_logins_survive_a_reset(browser, session, filled, resets):
    client = browser("demo")
    session.rollback()
    assert demo.reset_if_due(utcnow() + 400 * DAY)
    page = client.get("/").text
    assert "Log out" in page and "starts over every night at 03:00" in page


# Tour -----------------------------------------------------------------------------------------------


def step(page) -> str | None:
    found = re.search(r"Step (\d) of 5", page.text)
    return found and found.group(1)


def test_tour_from_start_to_finish(browser, session, seeded):
    client = browser("demo")
    page = client.get("/tour/go")
    assert step(page) == "1" and "Approve and send" in page.text
    # Looking at a later page does not count as doing the current step.
    assert step(client.get("/quality")) == "1"
    proposal_id = int(str(page.url).rsplit("/", 1)[1])
    csrf = client.token()
    swapped = client.post(
        f"/proposals/{proposal_id}/approve", data={"csrf": csrf}, headers={"HX-Request": "true"}
    )
    assert step(swapped) == "2" and 'hx-swap-oob="true"' in swapped.text

    page = client.get("/tour/go")
    assert "/members/" in str(page.url) and "Kal se chakkar aa rahe hain</textarea>" in page.text
    page = client.submit(str(page.url.path) + "/simulate", {"body": "Kal se chakkar aa rahe hain"})
    assert step(page) == "3"

    page = client.get("/tour/go")
    assert "Symptom reported" in page.text
    message_id = str(page.url).rsplit("/", 1)[1]
    page = client.submit(f"/messages/{message_id}/reply", {"body": "Calling you now."})
    assert step(page) == "4"

    page = client.submit("/break-it/service-down", headers={"HX-Request": "true"})
    assert step(page) == "5"
    assert "That is the whole loop" in client.get("/tour/go").text
    assert "That is the whole loop" not in client.get("/").text


def test_tour_can_be_skipped_stopped_and_started(browser, seeded):
    client = browser("staff")
    assert step(client.get("/")) is None
    assert step(client.submit("/tour/start")) == "1"
    assert step(client.submit("/tour/skip")) == "2"
    assert step(client.submit("/tour/stop")) is None
    assert client.post("/tour/start").status_code == 403


# Languages ------------------------------------------------------------------------------------------


def test_every_template_says_the_same_things_in_every_language(rules):
    member = Member(name="Asha Rao")
    for name, template in TEMPLATES.items():
        assert set(template.text) == set(LANGUAGES), name
        for language, wording in template.text.items():
            assert ("{slots}" in wording) == ("{slots}" in template.text["en"]), (name, language)
            text = render(name, member, rules, NOON, language)
            assert "Asha" in text and "{" not in text
            assert language_of(text) == language, (name, language)


def test_slots_in_each_language(rules):
    thursday = {
        "en": "Thu 24 Dec at 10:00 am or Fri 25 Dec at 4:30 pm",
        "hi": "गुरु 24 दिसंबर सुबह 10:00 बजे या शुक्र 25 दिसंबर शाम 4:30 बजे",
        "hinglish": "Thu 24 Dec subah 10:00 baje ya Fri 25 Dec shaam 4:30 baje",
    }
    assert {code: offered_slots(rules, NOON, code) for code in LANGUAGES} == thursday


def test_language_follows_the_last_clear_message(session, add_member):
    member = add_member()
    assert language_for(session, member.id) == "en"
    for minutes, body, expected in [
        (0, "Money is tight this month, let me see", "en"),
        (1, "Test kahan karwana hai, samajh nahi aaya", "hinglish"),
        (2, "ok", "hinglish"),
        (3, "ठीक है, धन्यवाद", "hi"),
        (4, "👍", "hi"),
    ]:
        session.add(
            Message(member_id=member.id, direction="in", body=body, status="triaged",
                    created_at=NOON + timedelta(minutes=minutes))
        )  # fmt: skip
        session.commit()
        assert language_for(session, member.id) == expected, body


def test_suggestions_use_the_members_language(session, seeded):
    used = Counter(p.language for p in session.query(Proposal).filter_by(status="pending"))
    assert set(used) == set(LANGUAGES)
    for proposal in session.query(Proposal).filter_by(status="pending"):
        assert proposal.language == language_for(session, proposal.member_id) == language_of(proposal.draft)


def test_staff_can_switch_language_outside_the_window(browser, session, seeded):
    client = browser("staff")
    proposal = session.query(Proposal).filter_by(status="pending", language="hi").first()
    session.get(Member, proposal.member_id).last_inbound_at = None
    session.commit()
    page = client.get(f"/queue/proposal/{proposal.id}").text
    assert "In English:" in page and 'lang="hi"' in page
    url = f"/proposals/{proposal.id}/draft?template_name={proposal.template_name}&language="
    text = re.search(r">(.*)</textarea>", client.get(url + "hinglish").text, re.S).group(1)
    assert language_of(text) == "hinglish" and client.get(url + "fr").status_code == 404
    form = {"template_name": proposal.template_name, "language": "hinglish", "body": text}
    assert client.submit(f"/proposals/{proposal.id}/edit", form).status_code == 200
    message = session.query(Message).filter_by(proposal_id=proposal.id).one()
    assert message.template_name == proposal.template_name and message.body == text


def test_seed_command_makes_a_demo_that_is_ready(session, monkeypatch, capsys):
    from careloop.__main__ import seed_command

    monkeypatch.setattr(seed, "write_answer_key", lambda *args: None)
    session.rollback()
    seed_command(seed.DEFAULT_SEED, if_empty=False)
    assert session.query(Job).filter_by(kind="suggest").count() == 22
    assert session.query(AuditLog).filter_by(action=demo.HISTORY_ADDED).count() == 1
    assert get_rules().demo_reset_time < get_rules().daily_check_time
