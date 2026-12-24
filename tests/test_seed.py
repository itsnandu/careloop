from datetime import timedelta

from careloop import seed
from careloop.models import Event, Member, Message
from tests.conftest import NOON


def plain(rows):
    return [(type(r).__name__, {k: v for k, v in vars(r).items() if k != "_sa_instance_state"}) for r in rows]


def test_same_seed_gives_the_same_data(rules):
    first, key = seed.build(42, rules.today(NOON), NOON, rules)
    second, key_again = seed.build(42, rules.today(NOON), NOON, rules)
    assert plain(first) == plain(second)
    assert key == key_again
    assert plain(seed.build(43, rules.today(NOON), NOON, rules)[0]) != plain(first)


def test_committed_answer_key_matches_the_seed_on_any_day(rules):
    committed = seed.read_answer_key()
    for moment in (
        NOON,
        NOON + timedelta(days=3, hours=9),
        NOON - timedelta(hours=11),
        NOON + timedelta(days=200),
    ):
        assert seed.build(seed.DEFAULT_SEED, rules.today(moment), moment, rules)[1] == committed


def test_fifty_members_and_ids_match_the_plan(session, rules):
    key = seed.load(session, rules, NOON)
    session.commit()
    assert session.query(Member).count() == 50
    assert len(key) == 22
    assert {k["type"] for k in key} == {"missed_check_in", "late_refill", "unbooked_test"}
    # The answer key is never in the database, so the agent cannot read it.
    assert not session.query(Message).filter(Message.body.ilike("%schedule_conflict%")).count()
    # New members do not collide with the fixed ids.
    session.add(Member(name="New", stage="active", channel_user_id="new"))
    session.commit()


def test_nothing_happens_in_the_future(session, rules):
    seed.load(session, rules, NOON)
    session.commit()
    assert not session.query(Message).filter(Message.created_at > NOON).count()
    assert not session.query(Event).filter(Event.done_at > NOON).count()
