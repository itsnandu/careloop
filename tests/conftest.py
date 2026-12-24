import os
import re
from datetime import UTC, datetime

os.environ["ENV"] = "test"
os.environ["LLM_PROVIDER"] = "offline"
for name in ("LLM_MODEL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_USERNAME"):
    os.environ[name] = ""
os.environ["TELEGRAM_WEBHOOK_SECRET"] = "telegram-test-secret"

import pytest  # noqa: E402
from sqlalchemy import text  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from careloop import auth, seed, stalls, worker  # noqa: E402
from careloop.ai import Classification  # noqa: E402
from careloop.config import get_rules, get_settings  # noqa: E402
from careloop.db import migrate, new_session, sibling_database, use_database, utcnow  # noqa: E402
from careloop.models import Event, Member, User  # noqa: E402
from careloop.offline import OfflineBrain  # noqa: E402

# Midday on a Wednesday in India.
NOON = datetime(2026, 12, 23, 6, 30, tzinfo=UTC)


@pytest.fixture(scope="session", autouse=True)
def database():
    process = os.environ.get("PYTEST_XDIST_WORKER", "main")
    use_database(sibling_database(f"careloop_test_{process}"))
    migrate()
    with new_session() as session:
        # Throwaway data, so do not wait for the disk on every commit.
        session.execute(text(f"ALTER DATABASE careloop_test_{process} SET synchronous_commit = off"))
        session.commit()
    use_database(sibling_database(f"careloop_test_{process}"))


@pytest.fixture(autouse=True)
def clean(database):
    auth._failures.clear()
    with new_session() as session:
        seed.clear(session)
        session.add_all(seed.make_users(get_settings()))
        session.commit()


@pytest.fixture
def session():
    with new_session() as session:
        yield session


@pytest.fixture
def rules():
    return get_rules()


@pytest.fixture
def staff(session):
    return session.query(User).filter_by(username="staff").one()


@pytest.fixture
def add_member(session):
    def add(
        name="Asha Rao", channel="simulator", opted_in=True, last_inbound_at=None, user_id=None
    ) -> Member:
        member = Member(name=name, stage="active", channel=channel, opted_in=opted_in,
                        channel_user_id=user_id or f"{channel}-{name}", last_inbound_at=last_inbound_at)  # fmt: skip
        session.add(member)
        session.commit()
        return member

    return add


@pytest.fixture
def add_event(session):
    def add(member, kind, due_at, booked_at=None, done_at=None) -> Event:
        event = Event(
            member_id=member.id, kind=kind, title=kind, due_at=due_at, booked_at=booked_at, done_at=done_at
        )
        session.add(event)
        session.commit()
        return event

    return add


@pytest.fixture
def seeded(session, rules):
    """The full sample data, checked, with every suggestion ready."""
    key = seed.load(session, rules, utcnow())
    stalls.detect(session, rules, utcnow())
    worker.queue_suggestions(session, utcnow())
    session.commit()
    worker.drain(brain=OfflineBrain())
    session.expire_all()
    return key


class FakeBrain:
    """Returns what the test tells it to. An exception in the list is raised."""

    name = "fake"
    is_ai = True

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = 0

    def _next(self):
        self.calls += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def classify(self, text):
        return self._next()

    def suggest(self, case):
        for tool in case.tools:
            tool.run()
        answer = self._next()
        return answer(case) if callable(answer) else answer


@pytest.fixture
def fake_brain():
    return FakeBrain


def label(name: str, symptom: bool = False) -> Classification:
    return Classification(label=name, mentions_symptom=symptom)


class Browser(TestClient):
    """A logged-in browser that fills in the CSRF token like a real form."""

    def token(self) -> str:
        page = self.get("/login").text
        return re.search(r'name="csrf" value="([^"]+)"', page).group(1)

    def submit(self, url: str, data: dict | None = None, **options):
        return self.post(url, data={"csrf": self.token(), **(data or {})}, **options)


@pytest.fixture
def browser():
    from careloop.web.app import create_app

    app = create_app()

    def login(username: str | None = "staff") -> Browser:
        client = Browser(app)
        if username:
            page = client.submit("/login", {"username": username, "password": "careloop-dev"})
            assert page.status_code == 200 and "Log out" in page.text
        return client

    return login
