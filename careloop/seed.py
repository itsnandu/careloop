"""50 made-up members. The same seed and date always give the same data.

Every planted stall has a reason hinted at in the member's messages. The reasons are written to
data/answer_key.json and never to the database, so the agent cannot read them.
"""

import json
import random
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path

from argon2 import PasswordHasher
from sqlalchemy import text
from sqlalchemy.orm import Session

from careloop.config import ROOT, Rules, Settings
from careloop.models import STAGES, Base, Event, Member, Message, User

DEFAULT_SEED = 42
ANSWER_KEY = ROOT / "data" / "answer_key.json"

FIRST = [
    "Aarav",
    "Aditi",
    "Akash",
    "Amrita",
    "Anil",
    "Anjali",
    "Arjun",
    "Bhavna",
    "Chetan",
    "Deepa",
    "Devika",
    "Farhan",
    "Gauri",
    "Harish",
    "Heena",
    "Imran",
    "Isha",
    "Jatin",
    "Kavita",
    "Kiran",
    "Lakshmi",
    "Manish",
    "Meera",
    "Mohan",
    "Naina",
    "Nikhil",
    "Nisha",
    "Omkar",
    "Pallavi",
    "Pooja",
    "Prakash",
    "Rahul",
    "Reena",
    "Rohan",
    "Sameer",
    "Sangeeta",
    "Sanjay",
    "Shreya",
    "Simran",
    "Sunil",
    "Swati",
    "Tanvi",
    "Tarun",
    "Uma",
    "Varun",
    "Vidya",
    "Vikram",
    "Yash",
    "Zara",
    "Zubin",
]
LAST = [
    "Agarwal",
    "Bose",
    "Chopra",
    "Das",
    "Desai",
    "Fernandes",
    "Gill",
    "Iyer",
    "Jain",
    "Joshi",
    "Kapoor",
    "Khan",
    "Kulkarni",
    "Menon",
    "Mehta",
    "Nair",
    "Patel",
    "Pillai",
    "Rao",
    "Reddy",
    "Saxena",
    "Shah",
    "Sharma",
    "Singh",
    "Verma",
]

# (text, label the message got when it arrived)
HINTS = {
    "travelling": [
        ("I'm out of town for my cousin's wedding, back in two weeks or so", "scheduling"),
        ("Main gaon ja raha hoon kuch din ke liye, network kam rahega", "scheduling"),
        ("काम से बाहर हूँ इस महीने, लौटकर बात करता हूँ", "scheduling"),
        ("On a work trip to Pune, not carrying much with me", "scheduling"),
    ],
    "schedule_conflict": [
        ("The 11 am slot clashes with my shift now, mornings are impossible", "scheduling"),
        ("Office timing change ho gaya hai, subah nahi ho payega", "scheduling"),
        ("My shift changed to mornings so I can't do that time any more", "scheduling"),
        ("बच्चों के स्कूल का समय है सुबह, उस वक्त नहीं हो पाता", "scheduling"),
    ],
    "cost_concern": [
        ("It's getting expensive for me, is there a smaller plan?", "cost"),
        ("Thoda mehenga pad raha hai is mahine, salary late hai", "cost"),
        ("खर्चा बहुत हो रहा है, थोड़ा सोचकर बताता हूँ", "cost"),
        ("Money is tight this month, let me see", "cost"),
    ],
    "delivery_problem": [
        ("The last box reached me ten days late and the seal was torn", "refill_order"),
        ("Pichhli baar courier wala galat address pe de gaya tha", "refill_order"),
        ("Courier never calls before coming, I missed the parcel twice", "refill_order"),
    ],
    "unsure_how": [
        ("I don't know which lab to go to, nobody told me", "blood_test"),
        ("Test kahan karwana hai, samajh nahi aaya", "blood_test"),
        ("Do I need to book it myself or do you do it?", "blood_test"),
    ],
    "forgot": [
        ("Oh I completely forgot last time as well, sorry!", "general"),
        ("Dimaag se nikal gaya tha, yaad dila diya karo please", "general"),
        ("मैं भूल जाती हूँ, याद दिला दिया कीजिए", "general"),
    ],
    "lost_motivation": [
        ("Honestly I don't see much difference, not sure it's worth continuing", "general"),
        ("Mann nahi kar raha ab, result dikh nahi raha", "general"),
        ("Feeling like giving up on this, weight hasn't moved in weeks", "general"),
    ],
}
SMALL_TALK = [
    "Thanks, all good here",
    "Haan ji, sab theek hai",
    "ठीक है, धन्यवाद",
    "Walked 6,000 steps today!",
    "Logged my meals for the week",
    "Got the parcel, thank you",
]
STALL_REASONS = {
    "missed_check_in": [
        "travelling", "schedule_conflict", "lost_motivation", "unknown",
        "travelling", "schedule_conflict", "lost_motivation", "forgot",
    ],
    "late_refill": [
        "cost_concern", "delivery_problem", "travelling", "unknown", "cost_concern", "delivery_problem", "forgot",
    ],
    "unbooked_test": [
        "unsure_how", "schedule_conflict", "cost_concern", "unknown", "unsure_how", "forgot", "travelling",
    ],
}  # fmt: skip
NEAR_MISSES = ["check_in_9_days", "runs_out_in_6_days", "ordered_in_time", "test_6_days", "test_booked"] * 2


@dataclass
class Plan:
    """What goes wrong (or nearly does) for one member. Offsets are days before today."""

    stalls: dict[str, str] = field(default_factory=dict)  # stall type -> reason
    near_miss: str | None = None


def make_plans(rng: random.Random, member_ids: list[int]) -> dict[int, Plan]:
    plans = {member_id: Plan() for member_id in member_ids}
    order = rng.sample(member_ids, len(member_ids))
    for stall_type, reasons in STALL_REASONS.items():
        for reason in reasons:
            # Two of the travelling members have stalled in two ways for the same reason.
            double = next(
                (
                    p
                    for p in plans.values()
                    if reason == "travelling"
                    and stall_type != "missed_check_in"
                    and list(p.stalls.values()) == [reason]
                ),
                None,
            )
            (double or plans[order.pop()]).stalls[stall_type] = reason
    for near_miss in NEAR_MISSES:
        plans[order.pop()].near_miss = near_miss
    return plans


def build(seed: int, today: date, now: datetime, rules: Rules) -> tuple[list[Base], list[dict]]:
    """Return the rows to insert and the answer key. Nothing here touches the database."""
    rng = random.Random(seed)
    names = [f"{first} {rng.choice(LAST)}" for first in rng.sample(FIRST, 50)]
    plans = make_plans(rng, list(range(1, 51)))
    not_opted_in = rng.sample(range(1, 51), 2)
    rows: list[Base] = []
    key: list[dict] = []

    def at(days_ago: float, hour: int = 10, minute: int = 0) -> datetime:
        return datetime.combine(today - timedelta(days=days_ago), time(hour, minute), rules.timezone)

    for member_id, plan in plans.items():
        events: list[Event] = []
        messages: list[Message] = []

        def event(kind, title, due, booked=None, done=None, member_id=member_id, events=events):
            events.append(
                Event(member_id=member_id, kind=kind, title=title, due_at=due, booked_at=booked, done_at=done)
            )

        def said(text_, label, when, member_id=member_id, messages=messages):
            if when < now:
                messages.append(
                    Message(
                        member_id=member_id, direction="in", channel="simulator", body=text_, label=label,
                        label_source="seed", status="triaged", created_at=when, handled_at=when,
                    )
                )  # fmt: skip

        # Weekly check-ins for eight weeks. `silent_since` is the age of the first unanswered one.
        weekday = rng.randrange(7)
        silent_since = None
        if "missed_check_in" in plan.stalls:
            silent_since = weekday + (7 if weekday >= 3 else 14)
        elif plan.near_miss == "check_in_9_days":
            weekday, silent_since = 2, 9
        for week in range(8, -1, -1):
            age = weekday + 7 * week
            sent = at(age, 9)
            # Draw before skipping, so the time of day never shifts the random sequence.
            replied = at(age - rng.randrange(2), rng.randrange(11, 20), rng.randrange(60))
            if sent >= now:
                continue
            unanswered = (silent_since is not None and age <= silent_since) or replied >= now
            event("check_in", "Weekly check-in", sent, done=None if unanswered else replied)

        # Monthly supply. `runs_out` is days from today.
        runs_out, ordered = rng.randrange(9, 26), None
        if "late_refill" in plan.stalls:
            runs_out = rng.randrange(-2, 6)
        elif plan.near_miss == "runs_out_in_6_days":
            runs_out = 6
        elif plan.near_miss == "ordered_in_time":
            runs_out, ordered = 2, at(3, 15)
        event("order", "Monthly supply", at(30 - runs_out, 20), done=at(37 - runs_out, 14))
        event("order", "Monthly supply", at(-runs_out, 20), done=ordered)

        # Quarterly blood test.
        event("test", "Quarterly blood test", at(100, 8), booked=at(104, 12), done=at(98, 18))
        if "unbooked_test" in plan.stalls:
            event("test", "Quarterly blood test", at(rng.randrange(7, 15), 8))
        elif plan.near_miss == "test_6_days":
            event("test", "Quarterly blood test", at(6, 8))
        elif plan.near_miss == "test_booked":
            event("test", "Quarterly blood test", at(12, 8), booked=at(9, 12))
        else:
            event("test", "Quarterly blood test", at(-rng.randrange(5, 40), 8))

        event("consult", "Consult with care team", at(rng.randrange(20, 50), 17), done=at(19, 18))

        # Messages. Hints come before a silence starts, because any reply would end it.
        for _ in range(rng.randrange(1, 4)):
            said(
                rng.choice(SMALL_TALK),
                "general",
                at(rng.randrange(22, 55), rng.randrange(9, 21), rng.randrange(60)),
            )
        for reason in dict.fromkeys(plan.stalls.values()):
            hint_age = (silent_since + 1) if silent_since is not None else rng.randrange(2, 7)
            if reason != "unknown":
                text_, label = rng.choice(HINTS[reason])
                said(text_, label, at(hint_age, rng.randrange(12, 20), rng.randrange(60)))
            if rng.random() < 0.3:  # an old, settled problem that should not be mistaken for the reason
                old = rng.choice([r for r in HINTS if r != reason])
                text_, label = rng.choice(HINTS[old])
                said(text_, label, at(48, 13))
                said("That's sorted now, thanks", "general", at(46, 13))
        if not plan.stalls and rng.random() < 0.4:
            said(rng.choice(SMALL_TALK), "general", at(rng.randrange(0, 4), 8, rng.randrange(60)))

        messages.sort(key=lambda m: m.created_at)
        rows.append(
            Member(
                id=member_id,
                name=names[member_id - 1],
                stage=rng.choices(STAGES, (2, 5, 3))[0],
                channel="simulator",
                channel_user_id=f"sim-{member_id:04d}",
                opted_in=member_id not in not_opted_in,
                last_inbound_at=messages[-1].created_at if messages else None,
                created_at=at(120),
            )
        )
        rows += sorted(events, key=lambda e: e.due_at)
        rows += messages
        key += [{"member_id": member_id, "type": t, "reason": r} for t, r in plan.stalls.items()]

    return rows, sorted(key, key=lambda k: (k["member_id"], k["type"]))


def make_users(settings: Settings) -> list[User]:
    hasher = (
        PasswordHasher()
        if settings.env != "test"
        else PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    )
    return [
        User(username="admin", password_hash=hasher.hash(settings.admin_password), role="admin"),
        User(username="staff", password_hash=hasher.hash(settings.staff_password), role="staff"),
        User(username="demo", password_hash=hasher.hash(settings.demo_password), role="staff", is_demo=True),
    ]


def clear(session: Session, keep_users: bool = False) -> None:
    tables = [t for t in Base.metadata.tables if not (keep_users and t == "users")]
    session.execute(text(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE"))


def load(session: Session, rules: Rules, now: datetime, seed: int = DEFAULT_SEED) -> list[dict]:
    """Insert the made-up members into an empty database and return the answer key."""
    rows, key = build(seed, rules.today(now), now, rules)
    session.add_all([r for r in rows if isinstance(r, Member)])
    session.flush()
    for row in rows:  # one at a time, so ids follow the plan and not the unit of work's ordering
        if not isinstance(row, Member):
            session.add(row)
    session.flush()
    session.execute(text("SELECT setval(pg_get_serial_sequence('members', 'id'), 50)"))
    return key


def write_answer_key(key: list[dict], seed: int, path: Path = ANSWER_KEY) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        json.dumps({"seed": seed, "stalls": key}, indent=1) + "\n", encoding="utf-8", newline="\n"
    )


def read_answer_key(path: Path = ANSWER_KEY) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["stalls"]
