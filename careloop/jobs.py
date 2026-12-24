"""A small job queue in Postgres: unique keys stop duplicates, SKIP LOCKED stops double claims."""

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from careloop.config import get_rules
from careloop.models import Job


def enqueue(
    session: Session,
    kind: str,
    unique_key: str,
    now: datetime,
    status: str = "queued",
    max_attempts: int | None = None,
    **payload,
) -> int | None:
    """Return the new job id, or None if a job with this key already exists."""
    return session.scalar(
        insert(Job)
        .values(
            kind=kind,
            unique_key=unique_key,
            payload=payload,
            status=status,
            max_attempts=max_attempts or get_rules().max_attempts,
            run_at=now,
            created_at=now,
        )
        .on_conflict_do_nothing(index_elements=["unique_key"])
        .returning(Job.id)
    )


def claim(session: Session, now: datetime, job_id: int | None = None) -> Job | None:
    """Take the next due job (or one named job) and mark it running. The caller commits."""
    query = select(Job).where(Job.status == "queued")
    query = query.where(Job.id == job_id) if job_id else query.where(Job.run_at <= now)
    job = session.scalar(query.order_by(Job.run_at, Job.id).limit(1).with_for_update(skip_locked=True))
    if job:
        job.status = "running"
        job.attempts += 1
        job.locked_at = now
    return job


def finish(job: Job, now: datetime, status: str = "done", error: str | None = None) -> None:
    job.status = status
    job.last_error = error
    job.locked_at = None
    job.finished_at = now


def schedule_retry(job: Job, now: datetime, error: str) -> None:
    job.status = "queued"
    job.last_error = error
    job.locked_at = None
    job.run_at = now + timedelta(seconds=get_rules().retry_delay_seconds(job.attempts))
