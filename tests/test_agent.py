import json

import pytest
from sqlalchemy.exc import DBAPIError

from careloop import agent, worker
from careloop.ai import (
    AIInvalidOutput,
    AIUnavailable,
    Case,
    Evidence,
    LLMBrain,
    Suggestion,
    Tool,
)
from careloop.models import Job, Member, Message, Proposal, Stall
from careloop.templates import TEMPLATES
from tests.conftest import NOON


@pytest.fixture
def stalled(session, add_member, add_event):
    member = add_member()
    session.add(Message(member_id=member.id, direction="in", body="Money is tight", status="triaged",
                        created_at=NOON.replace(day=20)))  # fmt: skip
    event = add_event(member, "order", NOON)
    worker.daily_check(session, NOON)
    session.commit()
    return member, event


def good(event, template="payment_options"):
    return Suggestion(reason_code="cost_concern", reason="They said money is tight.",
                      evidence=[Evidence(ref=f"event:{event.id}", note="Not ordered")], template_name=template)  # fmt: skip


def test_proposal_has_reason_evidence_and_template(session, stalled, fake_brain):
    _, event = stalled
    worker.drain(NOON, fake_brain(good(event)))
    proposal = session.query(Proposal).one()
    assert (proposal.status, proposal.source, proposal.reason_code) == ("pending", "ai", "cost_concern")
    assert proposal.evidence == [{"ref": f"event:{event.id}", "note": "Not ordered"}]
    assert proposal.template_name in TEMPLATES and "Asha" in proposal.draft
    assert session.query(Message).filter_by(direction="out").count() == 0


@pytest.mark.parametrize(
    "change",
    [
        {"template_name": "test_booking_slots"},  # exists, but not for this kind of stall
        {"evidence": []},
        {"evidence": [Evidence(ref="message:99999", note="made up")]},
        {"reason": " "},
        {"reason": "x" * 700},
    ],
)
def test_bad_suggestion_is_retried_once_then_given_to_staff(session, stalled, fake_brain, change):
    _, event = stalled
    brain = fake_brain(good(event).model_copy(update=change))
    worker.drain(NOON, brain)
    proposal = session.query(Proposal).one()
    assert brain.calls == 2
    assert proposal.status == "needs_person" and proposal.draft is None and proposal.note


def test_second_answer_is_used_when_the_first_is_bad(session, stalled, fake_brain):
    _, event = stalled
    worker.drain(NOON, fake_brain(AIInvalidOutput("bad"), good(event)))
    assert session.query(Proposal).one().status == "pending"


def test_ai_outage_is_retried_later_then_given_to_staff(session, stalled, fake_brain):
    brain = fake_brain(AIUnavailable("down"))
    job = worker.run_one(NOON, brain=brain)
    assert job.status == "queued" and job.run_at > NOON
    assert worker.run_one(NOON, brain=brain) is None  # not due yet
    while job.status == "queued":
        job = worker.run_one(job.run_at, brain=brain)
    assert job.status == "failed" and job.attempts == 5
    assert session.query(Proposal).one().status == "needs_person"


def test_tools_only_see_one_member_and_cannot_write(session, stalled, add_member, rules):
    member, _ = stalled
    other = add_member("Other Person")
    session.add(Message(member_id=other.id, direction="in", body="secret", status="triaged", created_at=NOON))
    session.commit()
    seen = set()
    tools = agent.make_tools(member.id, NOON, rules, seen)
    assert [t.name for t in tools] == ["get_member_profile", "get_recent_events", "get_recent_messages"]
    dump = json.dumps([t.run() for t in tools])
    assert "secret" not in dump and "Other" not in dump
    assert f"member:{member.id}" in seen
    with agent.read_only_session() as read_only, pytest.raises(DBAPIError, match="read-only"):
        read_only.get(Member, member.id).name = "changed"
        read_only.flush()


def test_no_suggestion_while_a_symptom_is_open(session, stalled, fake_brain):
    member, event = stalled
    session.add(
        Message(
            member_id=member.id,
            direction="in",
            body="dizzy",
            status="triaged",
            is_urgent=True,
            created_at=NOON,
        )
    )
    session.commit()
    worker.drain(NOON, fake_brain(good(event)))
    assert session.query(Proposal).count() == 0
    assert session.query(Stall).one().status == "open"


def test_member_who_did_not_opt_in_is_left_to_staff(session, add_member, add_event, fake_brain):
    event = add_event(add_member(opted_in=False), "order", NOON)
    worker.daily_check(session, NOON)
    session.commit()
    brain = fake_brain(good(event))
    worker.drain(NOON, brain)
    assert brain.calls == 0
    assert session.query(Proposal).one().status == "needs_person"


def test_running_the_same_job_twice_makes_one_proposal(session, stalled, fake_brain):
    _, event = stalled
    job = session.query(Job).filter_by(kind="suggest").one()
    for _ in range(2):
        agent.run_suggest(job, NOON, fake_brain(good(event)))
    assert session.query(Proposal).count() == 1


# The real provider adapters, with the network replaced -----------------------------------------------


class Canned:
    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def __call__(self, **request):
        self.requests.append(json.loads(json.dumps(request, default=lambda o: o.model_dump(mode="json"))))
        return self.replies.pop(0)


def tiny_case():
    return Case("late_refill", "Case", "event:1", {"refill_reminder": "when"}, [Tool("get_recent_events", "Events", lambda: [{"ref": "event:1"}])])  # fmt: skip


ANSWER = json.dumps({"reason_code": "unknown", "reason": "Nothing.", "evidence": [{"ref": "event:1", "note": "n"}], "template_name": "refill_reminder"})  # fmt: skip


def anthropic_reply(stop_reason, *content):
    from anthropic.types.beta import BetaMessage

    return BetaMessage.model_validate(
        {"id": "m", "type": "message", "role": "assistant", "model": "x", "stop_reason": stop_reason,
         "stop_sequence": None, "content": list(content), "usage": {"input_tokens": 1, "output_tokens": 1}}
    )  # fmt: skip


# The SDK takes seconds to import, so one process runs all of these.
@pytest.mark.xdist_group("sdks")
def test_anthropic_adapter_runs_tools_then_returns_json(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    from careloop.ai import AnthropicClient

    client = AnthropicClient("claude-opus-5-6")
    canned = Canned(
        anthropic_reply(
            "tool_use", {"type": "tool_use", "id": "t1", "name": "get_recent_events", "input": {}}
        ),
        anthropic_reply("end_turn", {"type": "text", "text": ANSWER}),
    )
    monkeypatch.setattr(client.client.beta.messages, "create", canned)
    assert LLMBrain("x", client).suggest(tiny_case()).template_name == "refill_reminder"
    result = canned.requests[1]["messages"][-1]["content"][0]
    assert (
        result["type"] == "tool_result" and result["tool_use_id"] == "t1" and "event:1" in result["content"]
    )
    assert "refill_reminder" in json.dumps(canned.requests[0]["output_config"])


@pytest.mark.xdist_group("sdks")
@pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
def test_anthropic_adapter_rejects_unfinished_answers(monkeypatch, stop):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    from careloop.ai import AnthropicClient

    client = AnthropicClient("claude-opus-5-6")
    monkeypatch.setattr(
        client.client.beta.messages, "create", Canned(anthropic_reply(stop, {"type": "text", "text": ANSWER}))
    )
    with pytest.raises(AIInvalidOutput):
        LLMBrain("x", client).classify("hi")


def openai_reply(finish_reason, **message):
    from openai.types.chat import ChatCompletion

    return ChatCompletion.model_validate(
        {"id": "c", "object": "chat.completion", "created": 0, "model": "x",
         "choices": [{"index": 0, "finish_reason": finish_reason, "logprobs": None,
                      "message": {"role": "assistant", "content": None, "refusal": None, **message}}]}
    )  # fmt: skip


@pytest.mark.xdist_group("sdks")
def test_openai_adapter_runs_tools_then_returns_json(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    from careloop.ai import OpenAIClient

    client = OpenAIClient("some-model")
    call = {"id": "t1", "type": "function", "function": {"name": "get_recent_events", "arguments": "{}"}}
    canned = Canned(openai_reply("tool_calls", tool_calls=[call]), openai_reply("stop", content=ANSWER))
    monkeypatch.setattr(client.client.chat.completions, "create", canned)
    assert LLMBrain("x", client).suggest(tiny_case()).reason_code == "unknown"
    last = canned.requests[1]["messages"][-1]
    assert last["role"] == "tool" and last["tool_call_id"] == "t1" and "event:1" in last["content"]


def test_wrong_json_is_invalid_output():
    class Client:
        def run(self, *args):
            return '{"label": "weather", "mentions_symptom": false}'

    with pytest.raises(AIInvalidOutput):
        LLMBrain("x", Client()).classify("hi")


def test_baseline_always_picks_an_allowed_template():
    from careloop.offline import TEMPLATE_FOR
    from careloop.templates import allowed_for

    for (situation, _), template in TEMPLATE_FOR.items():
        assert template in allowed_for(situation), (situation, template)
