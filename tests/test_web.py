import json
import re

import pytest
from sqlalchemy.exc import DBAPIError

from careloop import worker
from careloop.config import Settings
from careloop.db import utcnow
from careloop.models import AuditLog, Job, Member, Message, Proposal, Stall
from careloop.web.webhooks import link_code, sign

PAGES = ["/", "/members", "/members/1", "/dashboard", "/quality", "/break-it"]


def post_signed(client, payload, signature=None):
    body = json.dumps(payload).encode()
    return client.post(
        "/webhooks/simulator", content=body, headers={"X-CareLoop-Signature": signature or sign(body)}
    )


def test_pages_need_a_login(browser, seeded):
    guest = browser(None)
    for page in [*PAGES, "/admin"]:
        answer = guest.get(page, follow_redirects=False)
        assert answer.status_code == 303 and answer.headers["location"] == "/login", page
    assert guest.get("/", headers={"HX-Request": "true"}).headers["HX-Redirect"] == "/login"


def test_every_page_opens(browser, seeded):
    client = browser("admin")
    for page in [
        *PAGES,
        "/admin",
        "/members?stalled=true&q=a",
        "/members?q=zzzz",
        "/admin?action=stall.detected",
    ]:
        answer = client.get(page)
        assert answer.status_code == 200, page
        assert "default-src 'self'" in answer.headers["Content-Security-Policy"]


def test_wrong_password_and_lockout(browser):
    guest = browser(None)
    wrong = {"username": "staff", "password": "nope"}
    assert guest.submit("/login", wrong).status_code == 401
    for _ in range(7):
        guest.submit("/login", wrong)
    assert guest.submit("/login", {"username": "staff", "password": "careloop-dev"}).status_code == 429


def test_roles(browser, session, seeded):
    client = browser("staff")
    assert client.get("/admin").status_code == 403
    assert client.submit("/admin/reset", {"confirm": "reset"}).status_code == 403
    assert client.submit("/admin/daily-check").status_code == 403


def test_posts_need_a_csrf_token(browser, session, seeded):
    client = browser("staff")
    proposal = session.query(Proposal).filter_by(status="pending").first()
    assert client.post(f"/proposals/{proposal.id}/approve").status_code == 403
    session.refresh(proposal)
    assert proposal.status == "pending"


def test_hand_written_proposal_from_start_to_finish(browser, session, seeded):
    client = browser("staff")
    member = (
        session.query(Member)
        .filter(Member.opted_in, Member.id.not_in(session.query(Stall.member_id)))
        .first()
    )
    client.submit(
        f"/members/{member.id}/proposal", {"template_name": "check_in_nudge", "reason": "Sounded low"}
    )
    proposal = session.query(Proposal).filter_by(source="staff").one()
    assert "Sounded low" in client.get(f"/queue/proposal/{proposal.id}").text
    assert "Approved" in client.submit(f"/proposals/{proposal.id}/approve").text
    worker.drain()
    session.refresh(proposal)
    message = session.query(Message).filter_by(proposal_id=proposal.id).one()
    assert proposal.status == "approved" and message.status == "sent" and message.approved_by_id


def test_late_refill_creates_a_task_and_recovers(browser, session, seeded):
    client = browser("staff")
    proposal = (
        session.query(Proposal)
        .join(Stall)
        .filter(Stall.type == "late_refill", Proposal.status == "pending")
        .first()
    )
    client.submit(f"/proposals/{proposal.id}/approve")
    task = session.query(Job).filter_by(kind="ops_task", status="manual").one()
    assert "Place the next medicine order" in client.get(f"/queue/task/{task.id}").text
    client.submit(f"/tasks/{task.id}/done")
    session.expire_all()
    assert session.get(Stall, proposal.stall_id).status == "recovered"
    assert session.get(Job, task.id).status == "done"


def test_approving_twice_sends_once(browser, session, seeded):
    client = browser("staff")
    proposal = session.query(Proposal).filter_by(status="pending").first()
    assert client.submit(f"/proposals/{proposal.id}/approve").status_code == 200
    second = client.submit(f"/proposals/{proposal.id}/approve")
    assert second.status_code == 409 and "already dealt with" in second.text
    assert session.query(Message).filter_by(proposal_id=proposal.id).count() == 1


def test_edit_outside_the_window_is_refused_and_keeps_the_text(browser, session, seeded):
    client = browser("staff")
    proposal = session.query(Proposal).filter_by(status="pending").first()
    session.get(Member, proposal.member_id).last_inbound_at = None
    session.commit()
    answer = client.submit(
        f"/proposals/{proposal.id}/edit", {"template_name": proposal.template_name, "body": "My own words"}
    )
    assert answer.status_code == 409 and "approved template" in answer.text and "My own words" in answer.text
    session.refresh(proposal)
    assert proposal.status == "pending"


def test_switching_template_works_outside_the_window(browser, session, seeded):
    client = browser("staff")
    proposal = (
        session.query(Proposal).join(Stall)
        .filter(Stall.type == "late_refill", Proposal.status == "pending", Proposal.template_name != "refill_reminder")
        .first()
    )  # fmt: skip
    session.get(Member, proposal.member_id).last_inbound_at = None
    session.commit()
    box = client.get(f"/proposals/{proposal.id}/draft?template_name=refill_reminder").text
    text = re.search(r">(.*)</textarea>", box, re.S).group(1).replace("&#39;", "'")
    client.submit(f"/proposals/{proposal.id}/edit", {"template_name": "refill_reminder", "body": text})
    session.refresh(proposal)
    message = session.query(Message).filter_by(proposal_id=proposal.id).one()
    assert proposal.status == "edited" and message.template_name == "refill_reminder"


def test_stale_slots_are_refreshed_before_sending(browser, session, seeded):
    client = browser("staff")
    proposal = session.query(Proposal).filter(Proposal.template_name == "test_booking_slots").first()
    proposal.draft = "Hi, we have Mon 1 Jan at 10:00 am."
    session.commit()
    answer = client.submit(f"/proposals/{proposal.id}/approve")
    assert answer.status_code == 409 and "new ones" in answer.text
    session.refresh(proposal)
    assert proposal.status == "pending" and "1 Jan" not in proposal.draft
    assert client.submit(f"/proposals/{proposal.id}/approve").status_code == 200


def test_reject_sends_nothing_and_closes_the_stall(browser, session, seeded):
    client = browser("staff")
    proposal = session.query(Proposal).filter_by(status="pending").first()
    client.submit(f"/proposals/{proposal.id}/reject", {"note": "Phoned them"})
    session.expire_all()
    assert session.get(Proposal, proposal.id).status == "rejected"
    assert session.get(Stall, proposal.stall_id).status == "dismissed"
    assert session.query(Message).filter_by(direction="out").count() == 0


def test_symptom_reaches_the_urgent_queue_with_no_ai_reply(browser, session, seeded):
    client = browser("staff")
    proposal = session.query(Proposal).filter_by(status="pending").first()
    member = session.get(Member, proposal.member_id)
    text = "kal raat se <b>chakkar</b> aa rahe hain"
    answer = post_signed(client, {"message_id": "x1", "sender": member.channel_user_id, "text": text})
    assert answer.json() == {"outcome": "urgent"}
    worker.drain()
    page = client.get("/").text
    assert "Symptom reported" in page and "&lt;b&gt;chakkar" in page and "<b>chakkar" not in page
    session.expire_all()
    assert session.get(Proposal, proposal.id).status == "withdrawn"
    assert session.query(Message).filter_by(direction="out").count() == 0
    message = session.query(Message).filter_by(external_id="x1").one()
    client.submit(f"/messages/{message.id}/reply", {"body": "Calling you in five minutes."})
    worker.drain()
    reply = session.query(Message).filter_by(reply_to_id=message.id).one()
    assert reply.status == "sent" and reply.approved_by_id


def test_webhook_rejects_bad_requests(browser, session, seeded):
    guest = browser(None)
    message = {"message_id": "a", "sender": "sim-0001", "text": "hi"}
    assert post_signed(guest, message, "wrong").status_code == 401
    assert post_signed(guest, {"text": "hi"}).status_code == 422
    assert post_signed(guest, message | {"text": "x" * 70_000}).status_code == 413
    assert [post_signed(guest, message).json()["outcome"] for _ in range(2)] == ["queued", "duplicate"]


def test_demo_login_never_sees_real_chats(browser, session, seeded):
    real = session.get(Member, 1)
    real.channel, real.channel_user_id, real.opted_in = "telegram", "555", True
    message = Message(member_id=1, channel="telegram", direction="in", body="private words", status="triaged",
                      is_urgent=True, created_at=utcnow())  # fmt: skip
    session.add(message)
    session.commit()
    demo, staff = browser("demo"), browser("staff")
    assert "private words" in staff.get("/").text
    assert "private words" not in demo.get("/").text
    assert demo.get("/members/1").status_code == 404
    assert demo.get(f"/queue/message/{message.id}").status_code == 404
    demo.submit(f"/messages/{message.id}/reply", {"body": "hello"})
    demo.submit("/members/1/proposal", {"template_name": "thanks_noted", "reason": "x"})
    assert session.query(Message).filter_by(direction="out").count() == 0
    assert session.query(Proposal).filter_by(source="staff").count() == 0


def telegram(client, text=None, chat=900, message_id=1, secret="telegram-test-secret", **extra):
    message = {
        "message_id": message_id,
        "date": int(utcnow().timestamp()),
        "chat": {"id": chat, "type": "private"},
        **extra,
    }
    if text:
        message["text"] = text
    return client.post(
        "/webhooks/telegram", json={"update_id": 1, "message": message},
        headers={"X-Telegram-Bot-Api-Secret-Token": secret},
    )  # fmt: skip


def test_telegram_link_then_message(browser, session, seeded):
    guest = browser(None)
    assert telegram(guest, "hi", secret="wrong").status_code == 401
    assert telegram(guest, "hi").json()["outcome"] == "unknown_sender"
    assert telegram(guest, "/start 5-000000000000000000000000").json()["outcome"] == "bad_link"
    assert telegram(guest, f"/start {link_code(5)}").json()["outcome"] == "linked"
    assert telegram(guest, f"/start {link_code(5)}", chat=901).json()["outcome"] == "bad_link"
    assert telegram(guest, f"/start {link_code(6)}").json()["outcome"] == "already_linked"
    assert telegram(guest, "I feel dizzy", message_id=2).json()["outcome"] == "urgent"
    assert telegram(guest, "I feel dizzy", message_id=2).json()["outcome"] == "duplicate"
    assert telegram(guest, message_id=3, photo=[{}], caption="look").json()["outcome"] == "needs_person"
    session.expire_all()
    assert session.get(Member, 5).channel == "telegram"
    assert len(link_code(50)) <= 64


def test_reset_needs_confirmation_and_keeps_logins(browser, session, seeded):
    client = browser("admin")
    session.get(Member, 1).name = "Changed"
    session.commit()
    client.submit("/admin/reset", {"confirm": "no"})
    session.expire_all()
    assert session.get(Member, 1).name == "Changed"
    session.rollback()  # an open read would hold up the reset
    client.submit("/admin/reset", {"confirm": "reset"})
    session.expire_all()
    assert session.get(Member, 1).name != "Changed"
    assert session.query(Stall).filter_by(status="open").count() == 22
    assert client.get("/").status_code == 200


def test_audit_log_cannot_be_changed(session, seeded):
    with pytest.raises(DBAPIError, match="append-only"):
        session.query(AuditLog).delete()
    session.rollback()
    with pytest.raises(DBAPIError, match="append-only"):
        session.query(AuditLog).update({"actor": "nobody"})


def test_break_it_page(browser, seeded):
    page = browser("demo").submit("/break-it/duplicate-webhook")
    assert "It behaved as expected" in page.text and "Copies saved: 1" in page.text


def test_production_refuses_default_secrets(monkeypatch):
    with pytest.raises(ValueError, match="session_secret"):
        Settings(env="production", _env_file=None)
    Settings(
        env="production", _env_file=None, session_secret="s" * 40, simulator_webhook_secret="w" * 40,
        admin_password="a-long-password", staff_password="b-long-password", demo_password="c-long-password",
    )  # fmt: skip


def test_health(browser):
    assert browser(None).get("/healthz").text == "ok"


def test_database_urls_from_hosts_are_accepted():
    neon = "postgresql://u:p@ep-calm-sun-123-pooler.ap-southeast-1.aws.neon.tech/db?sslmode=require"
    assert Settings(_env_file=None, database_url=f" {neon}\n").database_url == (
        "postgresql+psycopg://u:p@ep-calm-sun-123.ap-southeast-1.aws.neon.tech/db?sslmode=require"
    )
    other = "postgres://u:p@my-pooler.example.com/db"
    assert Settings(_env_file=None, database_url=other).database_url == (
        "postgresql+psycopg://u:p@my-pooler.example.com/db"
    )
