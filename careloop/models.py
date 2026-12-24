"""The eight tables."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

STAGES = ("onboarding", "active", "maintenance")
EVENT_KINDS = ("check_in", "order", "test", "consult")
STALL_TYPES = ("missed_check_in", "late_refill", "unbooked_test")
LIVE_STALL = ("open", "contacted")
STALL_STATUSES = (*LIVE_STALL, "recovered", "dismissed")
MESSAGE_STATUSES = ("received", "triaged", "queued", "sending", "sent", "failed", "unknown")
UNDECIDED = ("pending", "needs_person")
PROPOSAL_STATUSES = (*UNDECIDED, "approved", "edited", "rejected", "withdrawn")
JOB_STATUSES = ("queued", "running", "done", "failed", "manual")
ROLES = ("staff", "admin")
LANGUAGES = ("en", "hi", "hinglish")  # hinglish is Hindi in Latin script


def one_of(column: str, values: tuple[str, ...]) -> CheckConstraint:
    allowed = ", ".join(f"'{v}'" for v in values)
    return CheckConstraint(f"{column} IN ({allowed})", name=column)


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {
        datetime: DateTime(timezone=True),
        str: Text,
        dict[str, Any]: JSONB,
        list[dict[str, Any]]: JSONB,
    }


class Member(Base):
    __tablename__ = "members"
    __table_args__ = (UniqueConstraint("channel", "channel_user_id"), one_of("stage", STAGES))

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    stage: Mapped[str]
    channel: Mapped[str] = mapped_column(server_default="simulator")
    channel_user_id: Mapped[str]
    opted_in: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    last_inbound_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Event(Base):
    """What due_at / done_at mean per kind:

    check_in  sent / replied        order    medicine runs out / next supply ordered
    test      due / result in       consult  scheduled / held
    booked_at is only used by tests.
    """

    __tablename__ = "events"
    __table_args__ = (Index(None, "member_id", "kind", "due_at"), one_of("kind", EVENT_KINDS))

    id: Mapped[int] = mapped_column(primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))
    kind: Mapped[str]
    title: Mapped[str]
    due_at: Mapped[datetime]
    booked_at: Mapped[datetime | None]
    done_at: Mapped[datetime | None]

    member: Mapped[Member] = relationship()


class Stall(Base):
    __tablename__ = "stalls"
    __table_args__ = (
        UniqueConstraint("event_id", "type"),
        Index(
            "uq_stalls_one_live_per_type",
            "member_id",
            "type",
            unique=True,
            postgresql_where=text("status IN ('open', 'contacted')"),
        ),
        one_of("type", STALL_TYPES),
        one_of("status", STALL_STATUSES),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))
    type: Mapped[str]
    status: Mapped[str] = mapped_column(server_default="open")
    detected_at: Mapped[datetime]
    recovered_at: Mapped[datetime | None]

    member: Mapped[Member] = relationship()
    event: Mapped[Event] = relationship()


class User(Base):
    __tablename__ = "users"
    __table_args__ = (one_of("role", ROLES),)

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(unique=True)
    password_hash: Mapped[str]
    role: Mapped[str]
    # Demo logins can only act on simulator members, never on a real chat.
    is_demo: Mapped[bool] = mapped_column(server_default=text("false"))
    is_active: Mapped[bool] = mapped_column(server_default=text("true"))


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("channel", "external_id"),  # the same webhook twice is saved once
        Index(None, "member_id", "created_at"),
        one_of("direction", ("in", "out")),
        one_of("status", MESSAGE_STATUSES),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))
    direction: Mapped[str]
    channel: Mapped[str] = mapped_column(server_default="simulator")
    external_id: Mapped[str | None]
    body: Mapped[str]
    status: Mapped[str]
    created_at: Mapped[datetime]

    # inbound
    label: Mapped[str | None]
    label_source: Mapped[str | None]
    is_urgent: Mapped[bool] = mapped_column(server_default=text("false"))
    needs_person: Mapped[bool] = mapped_column(server_default=text("false"))
    person_reason: Mapped[str | None]
    handled_at: Mapped[datetime | None]
    handled_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))

    # outbound
    template_name: Mapped[str | None]
    proposal_id: Mapped[int | None] = mapped_column(ForeignKey("proposals.id"))
    reply_to_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id"))
    approved_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    sent_at: Mapped[datetime | None]
    error: Mapped[str | None]

    member: Mapped[Member] = relationship()


class Proposal(Base):
    __tablename__ = "proposals"
    __table_args__ = (
        Index(
            "uq_proposals_one_undecided_per_stall",
            "stall_id",
            unique=True,
            postgresql_where=text("status IN ('pending', 'needs_person')"),
        ),
        Index(
            "uq_proposals_one_per_message",
            "trigger_message_id",
            unique=True,
            postgresql_where=text("trigger_message_id IS NOT NULL"),
        ),
        one_of("source", ("ai", "offline", "staff")),
        one_of("status", PROPOSAL_STATUSES),
        one_of("language", LANGUAGES),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))
    stall_id: Mapped[int | None] = mapped_column(ForeignKey("stalls.id"))
    trigger_message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id", use_alter=True))
    source: Mapped[str]
    model: Mapped[str | None]
    reason_code: Mapped[str | None]
    reason: Mapped[str | None]
    evidence: Mapped[list[dict[str, Any]]] = mapped_column(server_default=text("'[]'::jsonb"))
    template_name: Mapped[str | None]
    language: Mapped[str] = mapped_column(server_default="en")
    draft: Mapped[str | None]
    status: Mapped[str] = mapped_column(server_default="pending")
    final_text: Mapped[str | None]
    note: Mapped[str | None]
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None]
    created_at: Mapped[datetime]

    member: Mapped[Member] = relationship()
    stall: Mapped[Stall | None] = relationship()
    trigger_message: Mapped[Message | None] = relationship(foreign_keys=[trigger_message_id])


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (Index(None, "status", "run_at"), one_of("status", JOB_STATUSES))

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str]
    unique_key: Mapped[str] = mapped_column(unique=True)
    payload: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    status: Mapped[str] = mapped_column(server_default="queued")
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    max_attempts: Mapped[int]
    run_at: Mapped[datetime]
    locked_at: Mapped[datetime | None]
    last_error: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]


class AuditLog(Base):
    """Append-only: a trigger in the first migration rejects UPDATE and DELETE."""

    __tablename__ = "audit_log"
    __table_args__ = (Index(None, "member_id", "at"), Index(None, "action"))

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    at: Mapped[datetime]
    actor: Mapped[str]  # "system", "member", "ai:<model>", "staff:<username>", "simulator"
    action: Mapped[str]
    member_id: Mapped[int | None]
    entity: Mapped[str | None]
    entity_id: Mapped[int | None]
    detail: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
