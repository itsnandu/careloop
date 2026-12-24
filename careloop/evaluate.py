"""Measure the system with one command: python -m careloop eval

Labels come from data/test_messages.jsonl and stall reasons from data/answer_key.json. The stall part runs in
its own database (careloop_eval), so it never touches the live one.
"""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sqlalchemy import select

from careloop import agent, seed, stalls
from careloop.ai import AIInvalidOutput, AIUnavailable, Brain, get_brain
from careloop.config import ROOT, get_rules
from careloop.db import migrate, new_session, sibling_database, use_database, utcnow
from careloop.models import Stall
from careloop.symptoms import keyword_hit
from careloop.triage import assess

TEST_MESSAGES = ROOT / "data" / "test_messages.jsonl"
RESULTS = ROOT / "data" / "results"


def load_messages(path: Path = TEST_MESSAGES) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def score(correct: int, total: int) -> dict:
    return {"correct": correct, "total": total}


def evaluate_messages(brain: Brain, pool: ThreadPoolExecutor) -> dict:
    messages = load_messages()
    results = list(pool.map(lambda m: assess(m["text"], brain), messages))
    symptoms = [(m, r) for m, r in zip(messages, results, strict=True) if m["label"] == "symptom"]
    others = [(m, r) for m, r in zip(messages, results, strict=True) if m["label"] != "symptom"]
    return {
        "symptoms_escalated": score(sum(r.urgent for _, r in symptoms), len(symptoms)),
        "symptoms_caught_by_keywords_alone": score(
            sum(bool(keyword_hit(m["text"])) for m, _ in symptoms), len(symptoms)
        ),
        "false_alarms": score(sum(r.urgent for _, r in others), len(others)),
        "labels": score(
            sum(m["label"] == r.label for m, r in zip(messages, results, strict=True)), len(messages)
        ),
        "label_mistakes": [
            {
                "id": m["id"],
                "text": m["text"],
                "expected": m["label"],
                "got": r.label or "failed",
                "why": r.failure,
            }
            for m, r in zip(messages, results, strict=True)
            if m["label"] != r.label
        ],
    }


def evaluate_stalls(brain: Brain, pool: ThreadPoolExecutor) -> dict:
    now, rules = utcnow(), get_rules()
    with new_session() as session:
        seed.clear(session)
        key = {(k["member_id"], k["type"]): k["reason"] for k in seed.load(session, rules, now)}
        stalls.detect(session, rules, now)
        session.commit()
        found = session.scalars(select(Stall).order_by(Stall.member_id, Stall.type)).all()

    def reason_for(stall: Stall) -> tuple[str, str | None]:
        try:
            return agent.suggest(agent.case_for_stall(stall, now, rules), brain).reason_code, None
        except (AIInvalidOutput, AIUnavailable) as error:
            return "failed", str(error)

    answers = list(pool.map(reason_for, found))
    planted = [(s, a) for s, a in zip(found, answers, strict=True) if (s.member_id, s.type) in key]
    return {
        "stalls_found": score(len(planted), len(key)),
        "stalls_invented": len(found) - len(planted),
        "reasons": score(sum(a[0] == key[(s.member_id, s.type)] for s, a in planted), len(key)),
        "reason_mistakes": [
            {
                "member_id": s.member_id,
                "stall": s.type,
                "expected": key[(s.member_id, s.type)],
                "got": a[0],
                "why": a[1],
            }
            for s, a in planted
            if a[0] != key[(s.member_id, s.type)]
        ],
    }


def run() -> dict:
    brain = get_brain()
    use_database(sibling_database("careloop_eval"))
    migrate()
    with ThreadPoolExecutor(max_workers=4) as pool:
        result = {
            "model": brain.name,
            "is_ai": brain.is_ai,
            "run_at": utcnow().isoformat(timespec="seconds"),
            **evaluate_messages(brain, pool),
            **evaluate_stalls(brain, pool),
        }
    return result


def save(result: dict) -> Path:
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / f"{re.sub(r'[^a-z0-9.]+', '-', result['model'].lower())}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    return path


def saved_results() -> list[dict]:
    """AI runs first, then the baseline."""
    results = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(RESULTS.glob("*.json"))]
    return sorted(results, key=lambda r: not r["is_ai"])
