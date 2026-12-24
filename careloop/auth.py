"""Session login with two roles, CSRF tokens and a small brake on password guessing."""

import hmac
import secrets
import time
from collections import defaultdict, deque
from typing import Annotated

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error
from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from careloop.db import new_session
from careloop.models import User

_hasher = PasswordHasher()
_unused_hash = _hasher.hash(secrets.token_hex(16))
_failures: dict[str, deque[float]] = defaultdict(deque)
MAX_FAILURES, FAILURE_WINDOW = 8, 300


class LoginRequired(Exception):
    pass


def get_db():
    with new_session() as session:
        yield session


Db = Annotated[Session, Depends(get_db)]


def too_many_failures(key: str) -> bool:
    attempts = _failures[key]
    while attempts and attempts[0] < time.monotonic() - FAILURE_WINDOW:
        attempts.popleft()
    return len(attempts) >= MAX_FAILURES


def check_password(session: Session, username: str, password: str, key: str) -> User | None:
    user = session.scalar(select(User).where(User.username == username.strip().lower(), User.is_active))
    try:
        # Always hash something, so a missing user takes as long as a wrong password.
        _hasher.verify(user.password_hash if user else _unused_hash, password)
    except Argon2Error:
        user = None
    if user is None:
        _failures[key].append(time.monotonic())
    else:
        _failures.pop(key, None)
    return user


def csrf_token(request: Request) -> str:
    return request.session.setdefault("csrf", secrets.token_urlsafe(24))


async def check_csrf(request: Request) -> None:
    form = await request.form()
    sent, expected = str(form.get("csrf", "")), request.session.get("csrf", "")
    if not expected or not hmac.compare_digest(sent.encode(), expected.encode()):
        raise HTTPException(403, "This page is out of date. Reload it and try again.")


def current_user(request: Request, session: Db) -> User:
    user = session.get(User, request.session.get("user_id") or 0)
    if user is None or not user.is_active:
        raise LoginRequired
    return user


def admin_user(user: Annotated[User, Depends(current_user)]) -> User:
    if user.role != "admin":
        raise HTTPException(403, "Only an admin can open this page.")
    return user


Staff = Annotated[User, Depends(current_user)]
Admin = Annotated[User, Depends(admin_user)]
