"""Every step writes here. Actor is "system", "member", "simulator", "ai:<model>" or "staff:<username>"."""

from datetime import datetime

from sqlalchemy.orm import Session

from careloop.models import AuditLog, User


def staff(user: User) -> str:
    return f"staff:{user.username}"


def log(
    session: Session,
    now: datetime,
    actor: str,
    action: str,
    member_id: int | None = None,
    entity: tuple[str, int] | None = None,
    **detail,
) -> None:
    session.add(
        AuditLog(
            at=now,
            actor=actor,
            action=action,
            member_id=member_id,
            entity=entity[0] if entity else None,
            entity_id=entity[1] if entity else None,
            detail=detail,
        )
    )
