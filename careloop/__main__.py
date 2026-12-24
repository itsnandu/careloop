"""Command line: python -m careloop <command>"""

import argparse
import contextlib
import logging
import sys
import threading

from sqlalchemy import func, select

from careloop.config import get_settings
from careloop.db import migrate, new_session, utcnow
from careloop.models import Member, User


def seed_command(seed_value: int, if_empty: bool) -> None:
    from careloop import demo, seed

    with new_session() as session:
        if if_empty and session.scalar(select(func.count()).select_from(Member)):
            print("Members already exist, so nothing was changed.")
            return
        seed.clear(session)
        session.add_all(seed.make_users(get_settings()))
        session.flush()
        key = demo.fill(session, utcnow(), seed_value)
        session.commit()
    if not if_empty:
        seed.write_answer_key(key, seed_value)
    print(f"Created 50 made-up members with {len(key)} planted stalls.")


def passwords_command() -> None:
    """Apply changed *_PASSWORD settings to logins that already exist."""
    from careloop import seed

    with new_session() as session:
        for fresh in seed.make_users(get_settings()):
            user = session.scalar(select(User).where(User.username == fresh.username))
            if user:
                user.password_hash = fresh.password_hash
        session.commit()
    print("Passwords updated.")


def eval_command() -> int:
    from careloop import evaluate

    result = evaluate.run()
    path = evaluate.save(result)
    print(f"Model: {result['model']}" + ("" if result["is_ai"] else "  (keyword baseline, not an AI)"))
    for name in ("symptoms_escalated", "false_alarms", "labels", "stalls_found", "reasons"):
        correct, total = result[name]["correct"], result[name]["total"]
        print(f"  {name.replace('_', ' '):<20} {correct}/{total}  ({correct / total:.0%})")
    print(f"Saved to {path}")
    return 0


def breakit_command() -> int:
    from careloop.breakit import FAULTS

    with new_session() as session:
        user = session.scalar(select(User).where(User.username == "staff"))
    if user is None:
        print("Run `python -m careloop seed` first.")
        return 1
    failures = 0
    for fault in FAULTS.values():
        report = fault.run(user)
        failures += not report.passed
        print(f"\n[{'pass' if report.passed else 'FAIL'}] {fault.title}")
        for step in report.steps:
            print(f"   {step}")
    return 1 if failures else 0


def telegram_command(base_url: str) -> int:
    import httpx

    settings = get_settings()
    if not (settings.telegram_bot_token and settings.telegram_webhook_secret):
        print("Set TELEGRAM_BOT_TOKEN and TELEGRAM_WEBHOOK_SECRET first.")
        return 1
    response = httpx.post(
        f"https://api.telegram.org/bot{settings.telegram_bot_token}/setWebhook",
        json={
            "url": f"{base_url.rstrip('/')}/webhooks/telegram",
            "secret_token": settings.telegram_webhook_secret,
            "allowed_updates": ["message"],
        },
        timeout=15,
    )
    print(response.json().get("description"))
    return 0 if response.is_success else 1


def main() -> int:
    parser = argparse.ArgumentParser(prog="careloop")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="create or update the tables")
    seed_parser = commands.add_parser("seed", help="replace ALL data with 50 made-up members")
    seed_parser.add_argument("--seed", type=int, default=42)
    seed_parser.add_argument(
        "--yes", action="store_true", help="needed in production, because it deletes data"
    )
    seed_parser.add_argument("--if-empty", action="store_true", help="do nothing if members already exist")
    commands.add_parser("passwords", help="apply changed *_PASSWORD settings")
    commands.add_parser("worker", help="run jobs and the daily check")
    commands.add_parser("check", help="run the daily check now")
    commands.add_parser("eval", help="measure quality and save the results")
    commands.add_parser("break-it", help="trigger the five faults")
    telegram = commands.add_parser("telegram-webhook", help="point the Telegram bot at this site")
    telegram.add_argument("base_url")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    if args.command == "migrate":
        migrate()
    elif args.command == "seed":
        if get_settings().env == "production" and not (args.if_empty or args.yes):
            print("This deletes everything in the production database. Add --yes if you mean it.")
            return 1
        seed_command(args.seed, args.if_empty)
    elif args.command == "passwords":
        passwords_command()
    elif args.command == "worker":
        from careloop.worker import run_forever

        with contextlib.suppress(KeyboardInterrupt):
            run_forever(threading.Event())
    elif args.command == "check":
        from careloop.worker import daily_check

        with new_session() as session:
            print(daily_check(session, utcnow()))
            session.commit()
    elif args.command == "eval":
        return eval_command()
    elif args.command == "break-it":
        return breakit_command()
    elif args.command == "telegram-webhook":
        return telegram_command(args.base_url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
