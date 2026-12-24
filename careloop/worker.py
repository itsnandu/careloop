"""Runs jobs from the jobs table, and starts the daily check once a day."""

import logging
import threading
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from careloop import agent, audit, jobs, sending, stalls, triage
from careloop.ai import Brain, get_brain
from careloop.config import get_rules
from careloop.db import new_session, utcnow
from careloop.models import UNDECIDED, Job, Message, Proposal, Stall

log = logging.getLogger("careloop.worker")


def queue_suggestions(session: Session, now: datetime) -> int:
    """One suggestion job per open stall that has nothing waiting for staff."""
    waiting = select(Proposal.stall_id).where(Proposal.status.in_(UNDECIDED), Proposal.stall_id.is_not(None))
    open_stalls = session.scalars(select(Stall.id).where(Stall.status == "open", Stall.id.not_in(waiting)))
    today = get_rules().today(now)
    return sum(
        jobs.enqueue(session, "suggest", f"suggest:stall:{stall_id}:{today}", now, stall_id=stall_id)
        is not None
        for stall_id in open_stalls.all()
    )


def daily_check(session: Session, now: datetime) -> dict[str, int]:
    recovered = stalls.recover_resolved(session, now, "system")
    found = len(stalls.detect(session, get_rules(), now))
    queued = queue_suggestions(session, now)
    result = {"found": found, "recovered": recovered, "suggestions_queued": queued}
    audit.log(session, now, "system", "daily_check.finished", **result)
    return result


def run_daily_check(job: Job, now: datetime, brain: Brain) -> None:
    with new_session() as session:
        daily_check(session, now)
        session.commit()


HANDLERS = {
    "daily_check": run_daily_check,
    "triage": triage.run_triage,
    "suggest": agent.run_suggest,
    "send": lambda job, now, brain: sending.run_send(job, now),
}
WHEN_EXHAUSTED = {
    "triage": lambda session, job, now, brain: triage.triage_exhausted(session, job, now),
    "suggest": agent.suggest_exhausted,
    "send": lambda session, job, now, brain: sending.send_exhausted(session, job, now),
}


def give_up(session: Session, job: Job, now: datetime, error: str, brain: Brain) -> None:
    jobs.finish(job, now, "failed", error)
    if handler := WHEN_EXHAUSTED.get(job.kind):
        handler(session, job, now, brain)
    audit.log(session, now, "system", "job.failed", entity=("job", job.id), kind=job.kind, error=error)


def run_one(now: datetime | None = None, job_id: int | None = None, brain: Brain | None = None) -> Job | None:
    """Claim and run one job. Returns it, or None if nothing was due."""
    started = now or utcnow()
    with new_session() as session:
        job = jobs.claim(session, started, job_id)
        session.commit()
    if job is None:
        return None
    brain = brain or get_brain()

    error = None
    try:
        HANDLERS[job.kind](job, started, brain)
    except Exception as caught:
        error = f"{type(caught).__name__}: {caught}"[:300]
        log.warning("job %s (%s) attempt %s failed: %s", job.id, job.kind, job.attempts, error)

    ended = now or utcnow()
    with new_session() as session:
        job = session.get_one(Job, job.id, with_for_update=True)
        if error is None:
            jobs.finish(job, ended)
        elif job.attempts >= job.max_attempts:
            give_up(session, job, ended, error, brain)
        else:
            jobs.schedule_retry(job, ended, error)
        session.commit()
    return job


def recover_crashed(now: datetime, brain: Brain | None = None) -> int:
    """Jobs still "running" long after they started belong to a process that died."""
    rules = get_rules()
    with new_session() as session:
        stuck = session.scalars(
            select(Job).where(Job.status == "running").with_for_update(skip_locked=True)
        ).all()
        recovered = 0
        for job in stuck:
            lease = rules.send_lease_seconds if job.kind == "send" else rules.job_lease_seconds
            if job.locked_at and now - job.locked_at < timedelta(seconds=lease):
                continue
            recovered += 1
            if job.kind == "send" or job.attempts >= job.max_attempts:
                # A send may already have reached the member, so it is never repeated automatically.
                if (
                    job.kind == "send"
                    and session.get_one(Message, job.payload["message_id"]).status == "queued"
                ):
                    jobs.schedule_retry(job, now, "the app stopped before sending")
                else:
                    give_up(session, job, now, "the app stopped while running this", brain or get_brain())
            else:
                jobs.schedule_retry(job, now, "the app stopped while running this")
        session.commit()
    return recovered


def schedule_daily_check(now: datetime) -> None:
    rules = get_rules()
    local = rules.local(now)
    if local.time() >= rules.daily_check_time:
        with new_session() as session:
            jobs.enqueue(session, "daily_check", f"daily_check:{local.date()}", now)
            session.commit()


def drain(now: datetime | None = None, brain: Brain | None = None, limit: int = 1000) -> int:
    """Run every job that is due now. Used by tests, the seed command and demos."""
    done = 0
    while done < limit and run_one(now, brain=brain):
        done += 1
    return done


def run_forever(stop: threading.Event, idle_seconds: float = 2.0) -> None:
    from careloop.demo import reset_if_due  # it needs daily_check from this module

    log.info("worker started with %s", get_brain().name)
    while not stop.is_set():
        try:
            now = utcnow()
            reset_if_due(now)
            schedule_daily_check(now)
            recover_crashed(now)
            if run_one() is None:
                stop.wait(idle_seconds)
        except Exception:
            log.exception("worker loop error")
            stop.wait(10)
