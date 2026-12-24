"""Ways to reach a member. Each failure says whether it is safe to try again."""

import logging
from typing import Protocol

import httpx

from careloop import audit
from careloop.config import get_settings
from careloop.db import new_session, utcnow

# httpx logs full URLs, and the Telegram token is part of the URL.
logging.getLogger("httpx").setLevel(logging.WARNING)


class ChannelUnavailable(Exception):
    """Definitely not delivered. Safe to retry."""


class ChannelRejected(Exception):
    """Definitely not delivered, and trying again will not help."""


class DeliveryUnknown(Exception):
    """May or may not have been delivered. Never resend automatically."""


class SimulatedCrash(BaseException):
    """Stands in for the process dying. Not an Exception, so no handler can tidy up after it."""


class Channel(Protocol):
    def send(self, to: str, text: str, message_id: int, fault: str | None = None) -> str:
        """Deliver and return the provider's message id."""


class Simulator:
    """A pretend messaging service. Its delivery log is a separate commit, as a real provider's would be."""

    def send(self, to: str, text: str, message_id: int, fault: str | None = None) -> str:
        if fault == "service_down":
            raise ChannelUnavailable("messaging service is down")
        with new_session() as session:
            audit.log(
                session, utcnow(), "simulator", "simulator.delivered", entity=("message", message_id), to=to
            )
            session.commit()
        if fault == "crash_after_send":
            raise SimulatedCrash("process died after the send, before saving")
        return f"sim-out-{message_id}"


class Telegram:
    def __init__(self, token: str, transport: httpx.BaseTransport | None = None):
        self.client = httpx.Client(
            base_url=f"https://api.telegram.org/bot{token}/", timeout=15, transport=transport
        )

    def send(self, to: str, text: str, message_id: int, fault: str | None = None) -> str:
        try:
            response = self.client.post("sendMessage", json={"chat_id": to, "text": text})
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as error:
            raise ChannelUnavailable("could not reach Telegram") from error
        except httpx.HTTPError as error:
            raise DeliveryUnknown("the connection dropped before Telegram answered") from error
        if response.status_code in (429, 503):
            raise ChannelUnavailable(f"Telegram answered {response.status_code}")
        if response.status_code >= 500:
            raise DeliveryUnknown(f"Telegram answered {response.status_code}")
        if response.status_code >= 400:
            raise ChannelRejected(f"Telegram refused the message ({response.status_code})")
        return f"{to}:{response.json()['result']['message_id']}"


def get_channel(name: str) -> Channel:
    if name == "simulator":
        return Simulator()
    if name == "telegram" and (token := get_settings().telegram_bot_token):
        return Telegram(token)
    raise ChannelRejected(f"channel {name!r} is not configured")
