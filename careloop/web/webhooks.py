"""Where member messages arrive. Both routes check a secret, then hand over to triage.receive."""

import hashlib
import hmac
import json
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import AwareDatetime, BaseModel, Field, ValidationError
from sqlalchemy import select

from careloop import audit
from careloop.config import get_settings
from careloop.db import new_session, utcnow
from careloop.models import Member
from careloop.triage import receive

router = APIRouter(prefix="/webhooks")
MAX_BYTES = 64_000


class SimulatorMessage(BaseModel):
    message_id: str = Field(min_length=1, max_length=200)
    sender: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=4000)
    sent_at: AwareDatetime | None = None


def sign(body: bytes) -> str:
    return hmac.new(get_settings().simulator_webhook_secret.encode(), body, hashlib.sha256).hexdigest()


async def read_body(request: Request) -> bytes:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BYTES:
            raise HTTPException(413, "too large")
    return body


def save(channel: str, external_id: str, sender: str, text: str | None, sent_at: datetime) -> str:
    with new_session() as session:
        _, outcome = receive(session, channel, external_id, sender, text, sent_at, utcnow())
        session.commit()
        return outcome


@router.post("/simulator")
async def simulator(request: Request):
    body = await read_body(request)
    if not hmac.compare_digest(request.headers.get("X-CareLoop-Signature", "").encode(), sign(body).encode()):
        raise HTTPException(401, "bad signature")
    try:
        message = SimulatorMessage.model_validate_json(body)
    except ValidationError as error:
        raise HTTPException(422, "expected message_id, sender and text") from error
    outcome = await run_in_threadpool(
        save, "simulator", message.message_id, message.sender, message.text, message.sent_at or utcnow()
    )
    return {"outcome": outcome}


# Telegram -------------------------------------------------------------------------------------------


def link_code(member_id: int) -> str:
    """A code a tester opens as t.me/<bot>?start=<code>. Signed, so nobody can claim another member."""
    secret = get_settings().session_secret.encode()
    signature = hmac.new(secret, f"telegram:{member_id}".encode(), hashlib.sha256).hexdigest()[:24]
    return f"{member_id}-{signature}"


def link_member(code: str, chat_id: str) -> str:
    member_id = code.partition("-")[0]
    if not member_id.isdecimal() or not hmac.compare_digest(
        code.encode(), link_code(int(member_id)).encode()
    ):
        return "bad_link"
    with new_session() as session:
        member = session.get(Member, int(member_id), with_for_update=True)
        taken = session.scalar(
            select(Member.id).where(Member.channel == "telegram", Member.channel_user_id == chat_id)
        )
        if member is None or taken:
            return "already_linked" if taken else "bad_link"
        if member.channel == "telegram":
            return "bad_link"  # one link per member: a leaked link cannot take over a tester's chat
        now = utcnow()
        member.channel, member.channel_user_id = "telegram", chat_id
        member.opted_in, member.last_inbound_at = True, now  # pressing Start is the opt-in
        audit.log(session, now, "member", "member.linked_telegram", member.id)
        session.commit()
        return "linked"


@router.post("/telegram")
async def telegram(request: Request):
    secret = get_settings().telegram_webhook_secret
    sent = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secret or not hmac.compare_digest(sent.encode(), secret.encode()):
        raise HTTPException(401, "bad secret")
    try:
        message = json.loads(await read_body(request)).get("message")
        if not message or message["chat"]["type"] != "private":
            return {"outcome": "ignored"}
        chat_id, text = str(message["chat"]["id"]), message.get("text") or message.get("caption")
        external_id = f"{chat_id}:{message['message_id']}"
        sent_at = datetime.fromtimestamp(message["date"], UTC)
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise HTTPException(422, "not a Telegram update") from error

    if text and text.startswith("/start"):
        return {"outcome": await run_in_threadpool(link_member, text.removeprefix("/start").strip(), chat_id)}
    if message.get("caption"):
        text = None  # the caption alone does not tell us what is in the photo
    return {"outcome": await run_in_threadpool(save, "telegram", external_id, chat_id, text, sent_at)}
