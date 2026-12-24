"""A short tour for first-time visitors. Each step is done by really doing it, not by pressing Next."""

from dataclasses import dataclass

from fastapi import Request

SYMPTOM_EXAMPLE = "Kal se chakkar aa rahe hain"


@dataclass(frozen=True)
class Step:
    name: str
    title: str
    text: str
    url: str = "/"
    link: str = "Show me"


STEPS = (
    Step(
        "approve",
        "Approve a follow-up",
        "This member has gone quiet. Check the reason and the evidence, then approve the message. "
        "Nothing is sent until a person does.",
    ),
    Step(
        "symptom",
        "Report a symptom",
        f"Write as a member: \u201c{SYMPTOM_EXAMPLE}\u201d, which means they have felt dizzy since yesterday. "
        "Then press Send as member.",
    ),
    Step(
        "answer",
        "Answer it yourself",
        "The symptom went to the top of the queue, and no AI replied. Write back, or mark it handled.",
    ),
    Step(
        "outage",
        "Take the messaging service down",
        "Press the first Break it button. The app retries with growing gaps, then asks staff for help.",
        "/break-it",
    ),
    Step(
        "numbers",
        "See what it gets wrong",
        "The Quality page shows the test results, with every mistake listed.",
        "/quality",
    ),
)
FINISHED = len(STEPS)


def start(request: Request) -> None:
    request.session["tour"] = 0


def stop(request: Request) -> None:
    request.session.pop("tour", None)


def current(request: Request) -> Step | None:
    at = request.session.get("tour")
    return STEPS[at] if at is not None and at < FINISHED else None


def advance(request: Request, name: str) -> None:
    """Move on, if `name` is the step the visitor is on."""
    if (step := current(request)) and step.name == name:
        request.session["tour"] += 1


def state(request: Request) -> dict | None:
    """What the tour bar shows, or None when no tour is running. The closing note shows once."""
    at = request.session.get("tour")
    if at is None:
        return None
    if at >= FINISHED:
        stop(request)
        return {"finished": True}
    return {"step": STEPS[at], "number": at + 1, "of": FINISHED}
