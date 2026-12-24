"""Staff pages. Reading is a GET; every change is a POST with a CSRF token."""

import uuid
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from statistics import median
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from careloop import audit, decisions, demo, evaluate, worker
from careloop.auth import (
    Admin,
    Db,
    Staff,
    check_csrf,
    check_password,
    too_many_failures,
)
from careloop.breakit import FAULTS
from careloop.config import get_rules, get_settings
from careloop.db import utcnow
from careloop.decisions import NotAllowed
from careloop.models import (
    LIVE_STALL,
    STALL_TYPES,
    AuditLog,
    Event,
    Job,
    Member,
    Message,
    Proposal,
    Stall,
    User,
)
from careloop.sending import SendBlocked, check_can_send, window_open
from careloop.templates import LANGUAGE_NAMES, TEMPLATES, render
from careloop.triage import receive
from careloop.web.queue import SECTIONS, build_queue, first_url, stalled_events, visible_to
from careloop.web.render import render_page
from careloop.web.strip import KIND_NAMES, build_strips, is_done
from careloop.web.tour import SYMPTOM_EXAMPLE, advance, current, start, stop
from careloop.web.webhooks import link_code

router = APIRouter()
Csrf = Depends(check_csrf)
SIMULATED_PER_DAY = 200  # each one can cost an LLM call, and the demo login is public


# Login ----------------------------------------------------------------------------------------------


@router.get("/login")
def login_page(request: Request):
    return render_page(request, "login.html", None)


@router.post("/login", dependencies=[Csrf])
def login(request: Request, session: Db, username: Annotated[str, Form()], password: Annotated[str, Form()]):
    key = f"{request.client.host if request.client else ''}:{username.strip().lower()}"
    if too_many_failures(key):
        return render_page(
            request, "login.html", None, 429, error="Too many tries. Wait five minutes and try again."
        )
    user = check_password(session, username, password, key)
    if user is None:
        return render_page(request, "login.html", None, 401, error="That username and password do not match.")
    request.session.clear()
    request.session["user_id"] = user.id
    if user.is_demo:
        start(request)
    audit.log(session, utcnow(), audit.staff(user), "user.logged_in", entity=("user", user.id))
    session.commit()
    return RedirectResponse("/tour/go" if user.is_demo else "/", 303)


@router.post("/logout", dependencies=[Csrf])
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", 303)


# Tour -----------------------------------------------------------------------------------------------


@router.post("/tour/{action}", dependencies=[Csrf])
def tour(request: Request, user: Staff, action: str):
    """Start, skip one step, or stop."""
    step = current(request)
    if action == "start":
        start(request)
    elif action == "stop":
        stop(request)
    elif action == "skip" and step:
        advance(request, step.name)
    if action == "start" or (action == "skip" and current(request)):
        return RedirectResponse("/tour/go", 303)
    return RedirectResponse("/", 303)


@router.get("/tour/go")
def tour_go(request: Request, session: Db, user: Staff):
    """Open the right page for the current step."""
    step, now = current(request), utcnow()
    url = step.url if step else "/"
    if step and step.name == "approve":
        ready = [item.url for item in build_queue(session, user, now)["review"]]
        url = ready[0] if ready else "/"
    elif step and step.name == "answer":
        url = next((item.url for item in build_queue(session, user, now)["urgent"]), "/")
    elif step and step.name == "symptom":
        busy = select(Stall.member_id).where(Stall.status.in_(LIVE_STALL))
        calm = select(Member.id).where(Member.channel == "simulator", Member.opted_in, Member.id.not_in(busy))
        member_id = session.scalar(calm.order_by(Member.id).limit(1))
        url = f"/members/{member_id}" if member_id else "/members"
    return RedirectResponse(url, 303)


# Queue ----------------------------------------------------------------------------------------------


def load_detail(session: Session, user: User, kind: str, item_id: int) -> dict | None:
    """What the right-hand pane shows. None if the item is gone or not visible to this user."""
    now, rules = utcnow(), get_rules()
    if kind == "proposal":
        item = session.scalar(
            select(Proposal)
            .options(
                joinedload(Proposal.member), joinedload(Proposal.stall), joinedload(Proposal.trigger_message)
            )
            .where(Proposal.id == item_id)
        )
    elif kind == "message":
        item = session.scalar(
            select(Message).options(joinedload(Message.member)).where(Message.id == item_id)
        )
    else:
        item = session.scalar(select(Job).where(Job.id == item_id, Job.kind == "ops_task"))
    if item is None:
        return None
    member = session.get_one(Member, item.payload["member_id"]) if kind == "task" else item.member
    if user.is_demo and member.channel != "simulator":
        return None
    detail = {
        "kind": kind,
        "item": item,
        "member": member,
        "window_open": window_open(member, now),
        "strip": build_strips(session, [member.id], stalled_events(session, [member.id]), rules, now)[
            member.id
        ],
    }
    if kind == "proposal":
        detail["options"] = decisions.templates_for(item, session)
        detail["evidence"] = describe_evidence(session, member.id, item.evidence)
        if item.draft and item.language != "en":  # so staff who do not read Hindi know what they approve
            detail["in_english"] = render(item.template_name, member, rules, now)
        try:
            check_can_send(session, member, item.template_name or "any", now)
        except SendBlocked as blocked:
            detail["blocked"] = str(blocked)
    if kind == "message" and item.direction == "in":
        try:
            check_can_send(session, member, None, now, is_reply=True)
        except SendBlocked as blocked:
            detail["blocked"] = str(blocked)
    return detail


def describe_evidence(session: Session, member_id: int, evidence: list[dict]) -> list[dict]:
    """Show the record itself next to the note, so staff can check the claim at a glance."""
    described = []
    for entry in evidence:
        kind, _, id_ = entry["ref"].partition(":")
        record, at = "", None
        if kind == "message" and (m := session.get(Message, int(id_))) and m.member_id == member_id:
            record, at = f"“{m.body}”", m.created_at
        elif kind == "event" and (e := session.get(Event, int(id_))) and e.member_id == member_id:
            record, at = f"{e.title} ({'done' if is_done(e) else 'not done'})", e.due_at
        elif kind == "member":
            record = "Member profile"
        described.append({"record": record, "at": at, "note": entry["note"]})
    return described


def queue_page(
    request: Request,
    session: Session,
    user: User,
    selected: str | None = None,
    detail: dict | None = None,
    error: str | None = None,
    flash: str | None = None,
    status: int = 200,
    form: dict | None = None,
) -> HTMLResponse:
    now = utcnow()
    queue = build_queue(session, user, now)
    if detail is None and (selected := first_url(queue)):
        _, _, kind, item_id = selected.split("/")
        detail = load_detail(session, user, kind, int(item_id))
    ids = list({item.member.id for items in queue.values() for item in items})
    context = {
        "queue": queue,
        "sections": SECTIONS,
        "count": sum(map(len, queue.values())),
        "strips": build_strips(session, ids, stalled_events(session, ids), get_rules(), now),
        "selected": selected,
        "detail": detail,
        "error": error,
        "form": form or {},
    }
    if flash:
        context["flash"] = flash
    partial = request.headers.get("HX-Request") and not request.headers.get("HX-History-Restore-Request")
    return render_page(
        request, "_workspace.html" if partial else "queue.html", user, status, partial=partial, **context
    )


@router.get("/")
def queue(request: Request, session: Db, user: Staff):
    return queue_page(request, session, user)


@router.get("/queue/{kind}/{item_id}")
def queue_item(request: Request, session: Db, user: Staff, kind: str, item_id: int):
    detail = load_detail(session, user, kind, item_id) if kind in ("proposal", "message", "task") else None
    if detail is None:
        raise HTTPException(404, "That item is not in the queue any more.")
    return queue_page(request, session, user, f"/queue/{kind}/{item_id}", detail)


def act(
    request: Request,
    session: Session,
    user: User,
    url: str,
    done: str,
    action: Callable[[], object],
    form: dict | None = None,
    step: str | None = None,
):
    """Run one staff decision, then show the next item, or the same item with the reason it failed."""
    try:
        action()
        session.commit()
        if step:
            advance(request, step)
    except (NotAllowed, SendBlocked) as problem:
        if isinstance(problem, decisions.DraftRefreshed):
            session.commit()
        else:
            session.rollback()
        _, _, kind, item_id = url.split("/")
        detail = load_detail(session, user, kind, int(item_id))
        return queue_page(
            request, session, user, url if detail else None, detail, str(problem), status=409, form=form
        )
    if request.headers.get("HX-Request"):
        response = queue_page(request, session, user, flash=done)
        response.headers["HX-Push-Url"] = "/"
        return response
    request.session["flash"] = done
    return RedirectResponse("/", 303)


@router.post("/proposals/{proposal_id}/approve", dependencies=[Csrf])
def approve(request: Request, session: Db, user: Staff, proposal_id: int):
    return act(
        request, session, user, f"/queue/proposal/{proposal_id}", "Approved. The message is on its way.",
        lambda: decisions.approve(session, user, proposal_id, utcnow()), step="approve",
    )  # fmt: skip


@router.post("/proposals/{proposal_id}/edit", dependencies=[Csrf])
def edit(
    request: Request,
    session: Db,
    user: Staff,
    proposal_id: int,
    template_name: Annotated[str, Form()],
    body: Annotated[str, Form()] = "",
    language: Annotated[str, Form()] = "en",
):
    body = body.replace("\r\n", "\n")
    return act(
        request, session, user, f"/queue/proposal/{proposal_id}", "Sent with your changes.",
        lambda: decisions.edit(session, user, proposal_id, template_name, body, utcnow()),
        form={"template_name": template_name, "language": language, "body": body}, step="approve",
    )  # fmt: skip


@router.post("/proposals/{proposal_id}/reject", dependencies=[Csrf])
def reject(request: Request, session: Db, user: Staff, proposal_id: int, note: Annotated[str, Form()] = ""):
    return act(
        request, session, user, f"/queue/proposal/{proposal_id}", "Rejected. Nothing was sent.",
        lambda: decisions.reject(session, user, proposal_id, note, utcnow()),
    )  # fmt: skip


@router.get("/proposals/{proposal_id}/draft")
def draft(
    request: Request, session: Db, user: Staff, proposal_id: int, template_name: str, language: str = "en"
):
    """The text of another template or language, for the edit form."""
    detail = load_detail(session, user, "proposal", proposal_id)
    if detail is None or template_name not in TEMPLATES or language not in LANGUAGE_NAMES:
        raise HTTPException(404, "No such draft.")
    text = render(template_name, detail["member"], get_rules(), utcnow(), language)
    return render_page(request, "_draft_box.html", user, body=text)


@router.post("/messages/{message_id}/reply", dependencies=[Csrf])
def reply(request: Request, session: Db, user: Staff, message_id: int, body: Annotated[str, Form()] = ""):
    return act(
        request, session, user, f"/queue/message/{message_id}", "Reply sent.",
        lambda: decisions.reply(session, user, message_id, body, utcnow()),
        form={"body": body}, step="answer",
    )  # fmt: skip


@router.post("/messages/{message_id}/handled", dependencies=[Csrf])
def handled(request: Request, session: Db, user: Staff, message_id: int):
    return act(
        request, session, user, f"/queue/message/{message_id}", "Marked as handled.",
        lambda: decisions.mark_handled(session, user, message_id, utcnow()), step="answer",
    )  # fmt: skip


@router.post("/messages/{message_id}/send-again", dependencies=[Csrf])
def send_again(request: Request, session: Db, user: Staff, message_id: int):
    return act(
        request, session, user, f"/queue/message/{message_id}", "Sending it again.",
        lambda: decisions.send_again(session, user, message_id, utcnow()),
    )  # fmt: skip


@router.post("/messages/{message_id}/settle", dependencies=[Csrf])
def settle(request: Request, session: Db, user: Staff, message_id: int, arrived: Annotated[bool, Form()]):
    return act(
        request, session, user, f"/queue/message/{message_id}",
        "Marked as delivered." if arrived else "Left unsent.",
        lambda: decisions.settle_delivery(session, user, message_id, arrived, utcnow()),
    )  # fmt: skip


@router.post("/tasks/{job_id}/done", dependencies=[Csrf])
def task_done(request: Request, session: Db, user: Staff, job_id: int):
    def finish():
        job = session.get(Job, job_id)
        if job is None or job.kind != "ops_task" or job.status != "manual":
            raise NotAllowed("That task is already done.")
        decisions.complete_event(session, user, job.payload["event_id"], utcnow())

    return act(
        request, session, user, f"/queue/task/{job_id}", "Order placed. The member has recovered.", finish
    )


# Members --------------------------------------------------------------------------------------------


@router.get("/members")
def members(request: Request, session: Db, user: Staff, q: str = "", stalled: bool = False):
    now = utcnow()
    query = select(Member).where(visible_to(user)).order_by(Member.name)
    if q.strip():
        query = query.where(Member.name.icontains(q.strip(), autoescape=True))
    if stalled:
        query = query.where(Member.id.in_(select(Stall.member_id).where(Stall.status.in_(LIVE_STALL))))
    people = session.scalars(query).all()
    ids = [m.id for m in people]
    live: dict[int, list[Stall]] = {}
    for stall in session.scalars(select(Stall).where(Stall.member_id.in_(ids), Stall.status.in_(LIVE_STALL))):
        live.setdefault(stall.member_id, []).append(stall)
    return render_page(
        request, "members.html", user, people=people, stalls=live, q=q, stalled=stalled,
        strips=build_strips(session, ids, stalled_events(session, ids), get_rules(), now),
    )  # fmt: skip


def visible_member(session: Session, user: User, member_id: int) -> Member:
    member = session.scalar(select(Member).where(Member.id == member_id, visible_to(user)))
    if member is None:
        raise HTTPException(404, "There is no such member.")
    return member


def timeline(session: Session, member: Member, now) -> list[dict]:
    """Everything that happened to one member, newest first."""
    entries: list[dict] = []
    for m in session.scalars(select(Message).where(Message.member_id == member.id)):
        entries.append({"at": m.created_at, "type": "message", "message": m})
    for e in session.scalars(select(Event).where(Event.member_id == member.id, Event.due_at <= now)):
        entries.append({"at": e.due_at, "type": "event", "event": e, "done": is_done(e)})
    for s in session.scalars(select(Stall).where(Stall.member_id == member.id)):
        entries.append(
            {"at": s.detected_at, "type": "stall", "text": f"Stalled: {STALL_NAMES_LOWER[s.type]}"}
        )
        if s.recovered_at:
            entries.append(
                {"at": s.recovered_at, "type": "recovered", "text": f"Recovered: {STALL_NAMES_LOWER[s.type]}"}
            )
    for p, username in session.execute(
        select(Proposal, User.username)
        .outerjoin(User, Proposal.decided_by_id == User.id)
        .where(Proposal.member_id == member.id, Proposal.decided_at.is_not(None))
    ):
        text = (
            f"Suggestion {p.status}"
            + (f" by {username}" if username else "")
            + (f": {p.note}" if p.note else "")
        )
        entries.append({"at": p.decided_at, "type": "decision", "text": text})
    return sorted(entries, key=lambda entry: entry["at"], reverse=True)


STALL_NAMES_LOWER = {
    "missed_check_in": "missed check-in",
    "late_refill": "late refill",
    "unbooked_test": "unbooked blood test",
}


@router.get("/members/{member_id}")
def member_page(request: Request, session: Db, user: Staff, member_id: int):
    now = utcnow()
    member = visible_member(session, user, member_id)
    settings = get_settings()
    ready = settings.telegram_bot_username and settings.telegram_bot_token and member.channel == "simulator"
    upcoming = session.scalars(
        select(Event).where(Event.member_id == member.id, Event.due_at > now).order_by(Event.due_at)
    ).all()
    open_events = session.scalars(
        select(Event)
        .where(
            Event.member_id == member.id,
            Event.kind.in_(("order", "test")),
            Event.done_at.is_(None),
            Event.booked_at.is_(None),
        )
        .order_by(Event.due_at)
    ).all()
    return render_page(
        request, "member.html", user, member=member, timeline=timeline(session, member, now), upcoming=upcoming,
        open_events=open_events, kinds=KIND_NAMES, window_open=window_open(member, now),
        live=session.scalars(select(Stall).where(Stall.member_id == member.id, Stall.status.in_(LIVE_STALL))).all(),
        strip=build_strips(session, [member.id], stalled_events(session, [member.id]), get_rules(), now)[member.id],
        telegram_link=f"https://t.me/{settings.telegram_bot_username}?start={link_code(member.id)}"
        if ready and user.role == "admin" else None,
        example=SYMPTOM_EXAMPLE if (step := current(request)) and step.name == "symptom" else "",
    )  # fmt: skip


def back_to_member(
    request: Request, session: Session, member_id: int, done: str, action: Callable[[], object]
):
    try:
        action()
        session.commit()
        request.session["flash"] = done
    except (NotAllowed, SendBlocked) as problem:
        session.rollback()
        request.session["flash"] = str(problem)
    return RedirectResponse(f"/members/{member_id}", 303)


@router.post("/members/{member_id}/proposal", dependencies=[Csrf])
def write_proposal(
    request: Request,
    session: Db,
    user: Staff,
    member_id: int,
    template_name: Annotated[str, Form()],
    reason: Annotated[str, Form()] = "",
):
    return back_to_member(
        request, session, member_id, "Added to the queue for approval.",
        lambda: decisions.write_proposal(session, user, member_id, template_name, reason, utcnow()),
    )  # fmt: skip


@router.post("/members/{member_id}/events/{event_id}/done", dependencies=[Csrf])
def event_done(request: Request, session: Db, user: Staff, member_id: int, event_id: int):
    return back_to_member(
        request, session, member_id, "Saved.",
        lambda: decisions.complete_event(session, user, event_id, utcnow()),
    )  # fmt: skip


OUTCOMES = {
    "urgent": "Symptom found by the keyword list. It is at the top of the queue and no AI will reply.",
    "queued": "Message received. It is being checked now.",
    "opted_out": "The member opted out. Messages to them are now blocked.",
}


@router.post("/members/{member_id}/simulate", dependencies=[Csrf])
def simulate(request: Request, session: Db, user: Staff, member_id: int, body: Annotated[str, Form()] = ""):
    """Pretend the member sent a message. Same path as the webhook."""
    now, member = utcnow(), visible_member(session, user, member_id)
    body = body.strip()
    today = select(func.count()).where(
        Message.external_id.like("ui-%"), Message.created_at > now - timedelta(days=1)
    )
    if member.channel != "simulator" or not body or len(body) > 1000:
        flash = "Write a message of up to 1,000 characters."
    elif session.scalar(today) >= SIMULATED_PER_DAY:
        flash = "The daily limit for made-up messages has been reached. Try again tomorrow."
    else:
        _, outcome = receive(
            session, "simulator", f"ui-{uuid.uuid4()}", member.channel_user_id, body, now, now
        )
        session.commit()
        flash = OUTCOMES[outcome]
        if outcome == "urgent":
            advance(request, "symptom")
    request.session["flash"] = flash
    return RedirectResponse(f"/members/{member_id}", 303)


# Dashboard, quality, break it, admin ----------------------------------------------------------------


def stall_figures(session: Session, *where) -> dict:
    """Counts by type and status, and how long recovery took."""
    by_type = {t: Counter() for t in STALL_TYPES}
    days = []
    for stall in session.scalars(select(Stall).where(*where)):
        by_type[stall.type][stall.status] += 1
        if stall.status == "recovered":
            days.append((stall.recovered_at - stall.detected_at).total_seconds() / 86400)
    return {
        "by_type": by_type,
        "totals": sum(by_type.values(), Counter()),
        "median_days": median(days) if days else None,
    }


def by_week(session: Session, until: datetime) -> list[dict]:
    """Past cases per week, oldest first."""
    rules, weeks = get_rules(), {}
    for found, status in session.execute(
        select(Stall.detected_at, Stall.status).where(Stall.detected_at < until)
    ):
        ago = (rules.today(until) - rules.today(found)).days // 7
        weeks.setdefault(ago, Counter())[status] += 1
    return [
        {
            "starts": until - timedelta(days=7 * ago + 6),
            "recovered": weeks.get(ago, {}).get("recovered", 0),
            "other": weeks.get(ago, {}).get("dismissed", 0),
        }
        for ago in range(max(weeks, default=-1), min(weeks, default=0) - 1, -1)
    ]


@router.get("/dashboard")
def dashboard(request: Request, session: Db, user: Staff):
    until = demo.history_until(session)
    live_stalls = [Stall.detected_at >= until] if until else []
    live_messages = [Message.created_at >= until] if until else []
    outbound = Counter(
        dict(
            session.execute(
                select(Message.status, func.count())
                .where(Message.direction == "out", *live_messages)
                .group_by(Message.status)
            ).all()
        )
    )
    problems = session.scalars(
        select(Job)
        .where((Job.status == "failed") | ((Job.status == "queued") & (Job.attempts > 0)))
        .order_by(Job.id.desc())
        .limit(25)
    ).all()
    counts = Counter(dict(session.execute(select(Job.status, func.count()).group_by(Job.status)).all()))
    last_check = session.scalar(
        select(func.max(AuditLog.at)).where(AuditLog.action == "daily_check.finished")
    )
    return render_page(
        request, "dashboard.html", user, live=stall_figures(session, *live_stalls), outbound=outbound,
        jobs=counts, problems=problems, last_check=last_check, since=until,
        past=stall_figures(session, Stall.detected_at < until) if until else None,
        weeks=by_week(session, until) if until else [],
    )  # fmt: skip


@router.get("/quality")
def quality(request: Request, session: Db, user: Staff):
    decided = Counter(
        dict(
            session.execute(
                select(Proposal.status, func.count())
                .where(Proposal.source != "staff", Proposal.status.in_(("approved", "edited", "rejected")))
                .group_by(Proposal.status)
            ).all()
        )
    )
    advance(request, "numbers")
    return render_page(request, "quality.html", user, results=evaluate.saved_results(), decided=decided)


@router.get("/break-it")
def break_it(request: Request, user: Staff):
    return render_page(request, "break_it.html", user, faults=FAULTS)


@router.post("/break-it/{name}", dependencies=[Csrf])
def run_fault(request: Request, user: Staff, name: str):
    if name not in FAULTS:
        raise HTTPException(404, "There is no such fault.")
    try:
        report, error = FAULTS[name].run(user), None
    except LookupError as problem:
        report, error = None, str(problem)
    if report:
        advance(request, "outage")
    if request.headers.get("HX-Request"):
        return render_page(request, "_fault_report.html", user, report=report, error=error, partial=True)
    return render_page(request, "break_it.html", user, faults=FAULTS, ran=name, report=report, error=error)


@router.get("/admin")
def admin_page(request: Request, session: Db, user: Admin, action: str = ""):
    query = select(AuditLog).order_by(AuditLog.id.desc()).limit(200)
    if action:
        query = query.where(AuditLog.action == action)
    return render_page(
        request, "admin.html", user, entries=session.scalars(query).all(), action=action,
        actions=session.scalars(select(AuditLog.action).distinct().order_by(AuditLog.action)).all(),
        users=session.scalars(select(User).order_by(User.id)).all(), real_chats=demo.real_chats(session),
    )  # fmt: skip


@router.post("/admin/daily-check", dependencies=[Csrf])
def run_check(request: Request, session: Db, user: Admin):
    result = worker.daily_check(session, utcnow())
    audit.log(session, utcnow(), audit.staff(user), "daily_check.started_by_hand")
    session.commit()
    request.session["flash"] = (
        f"Check finished: {result['found']} new, {result['recovered']} recovered, "
        f"{result['suggestions_queued']} suggestions on the way."
    )
    return RedirectResponse("/admin", 303)


@router.post("/admin/reset", dependencies=[Csrf])
def reset(request: Request, session: Db, user: Admin, confirm: Annotated[str, Form()] = ""):
    if confirm.strip().lower() != "reset":
        request.session["flash"] = "Nothing was changed. Type reset to confirm."
        return RedirectResponse("/admin", 303)
    demo.start_over(session, utcnow(), audit.staff(user))
    session.commit()
    request.session["flash"] = "Sample data is back to its starting point."
    return RedirectResponse("/admin", 303)
