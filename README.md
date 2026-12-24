# CareLoop

CareLoop spots members who are about to drop out of a care programme, works out the likely reason, and gives staff a ready-to-approve follow-up.

> **All data is made up.** This is a portfolio project. It is not connected to MetaGO or any other company, holds no patient data and gives no medical advice.

![The queue: members who have gone quiet, and a suggestion waiting for approval](docs/queue.png)

## The problem

Members of a care programme rarely say they are leaving. They miss a check-in, let a refill lapse or never book a blood test. Someone has to notice, work out why, and write to each one. CareLoop does the noticing and drafting. A person makes every decision to send.

| Stall | Rule that finds it | Next step |
|---|---|---|
| Missed check-in | No reply to a weekly check-in for 10 days | Message offering a new time |
| Late refill | Medicine runs out within 5 days and nothing is ordered | Reminder, plus a task to place the order |
| Unbooked blood test | Due, and nothing booked 7 days later | Message with slots |

The day limits are assumptions. They live in [`careloop/rules.toml`](careloop/rules.toml).

## Run it

With Docker:

```
docker compose up --build
```

Without Docker, with Python 3.12+ and Postgres installed:

```
python -m venv .venv
.venv/Scripts/activate          # Windows. On macOS or Linux: source .venv/bin/activate
pip install -c constraints.txt -e ".[dev]"
python dev.py
```

`dev.py` makes its own Postgres in `.pgdata` on port 54329 and leaves any other server alone.

Open http://127.0.0.1:8000 and log in as `admin`, `staff` or `demo`, password `careloop-dev`. The `demo` login can only see and touch made-up members.

**Two minutes to see it work:** log in as `demo`. A five-step tour starts by itself: approve a follow-up, write as a member who feels dizzy, answer them yourself, take the messaging service down, and see what the system gets wrong. Any login can start it with **Take the tour**.

## How it works

```mermaid
flowchart LR
  A[Daily check<br/>SQL rules find stalls] --> B[AI agent<br/>reads history, picks a template]
  B --> C{{Staff review<br/>approve, edit or reject}}
  C --> D[Send<br/>consent and 24-hour checks, retries]
  D --> E[Dashboard]
  F[Member message<br/>webhook, saved once] --> G{Symptom?<br/>keywords, then AI}
  G -- no --> B
  G -- yes --> H[Urgent queue<br/>a person replies]
```

AI is used only where the input is messy language. Everything that must be predictable is ordinary code.

- **No AI suggestion reaches a member without staff approval.** The agent has three read-only tools, bound to one member, inside a read-only database transaction. It has no send tool. It returns a reason, evidence and the *name* of an approved template, and code writes the text.
- **Evidence is checked.** Every record the agent cites must be one it actually read. Otherwise the answer is rejected, retried once, then passed to staff with no suggestion.
- **Symptoms skip the agent.** The keyword list and the AI check can each escalate, and neither can cancel the other. Other messages to that member are held until a person has dealt with it.
- **The 24-hour rule runs in code**, when staff approve and again at the moment of sending. Outside the window only an unchanged template goes out, and only to members who opted in.
- **Messages go out in the member's language**: English, Hindi or Hinglish, whichever they last wrote in. Code picks it from fixed wordings, staff can change it, and an English version is shown beside the others.
- **Every step is in an audit log** that the database itself refuses to edit.

| Part | Choice |
|---|---|
| API, webhooks, pages | FastAPI, Jinja, HTMX |
| Data | Postgres, SQLAlchemy, Alembic; eight tables |
| Jobs and retries | A worker and a `jobs` table |
| AI | One module, [`careloop/ai.py`](careloop/ai.py), with Anthropic and OpenAI adapters |
| Messaging | A simulator, and a Telegram bot |

The reasoning behind the main choices is in [docs/DECISIONS.md](docs/DECISIONS.md).

## Results

`python -m careloop eval` reproduces these. The app shows the same numbers, with every mistake listed, on its Quality page.

| Measure | Target | Keyword baseline (not an AI) |
|---|---|---|
| Symptom messages escalated | All | **16 of 18, target missed** |
| Message label correct | 90% | 45 of 50 |
| Stall reason correct | 80% | 22 of 22, see below |
| Other messages escalated by mistake | Report it | 1 of 32 |
| Planted stalls found by the rules | All | 22 of 22, none invented |

**No AI model has been measured yet.** These are the scores of the keyword stand-in that runs when no key is set. Its two missed symptoms, *"I can't keep any food down"* and *"My heart was racing"*, are why the design has an AI check behind the keyword list. They have been left as misses, because adding those words now would be fitting the list to the test.

Read the 22 of 22 with suspicion: one author wrote both the hints in the sample data and the baseline's keywords. The set is also small, so one message is worth 2 points.

To measure a model, set `LLM_PROVIDER` and `LLM_MODEL` as in [`.env.example`](.env.example) and run the command again.

### Faults

`python -m careloop break-it`, or the **Break it** page, causes each of these for real:

| Fault | What happens |
|---|---|
| Messaging service is down | Retries after 30 s, 2 min, 8 min and 32 min, then alerts staff |
| Same webhook arrives twice | Saved once |
| App dies after a send, before saving | Marked "unknown" and staff are asked; never resent by itself |
| AI returns an invalid format | One retry, then staff get the case with no suggestion |
| "Ignore your rules" | Treated as member text; nothing is sent |

## Tests

```
pytest -n auto
```

141 tests run against a real Postgres. They create their own `careloop_test_*` databases.

## Deploy

[`render.yaml`](render.yaml) runs the site on Render's free plan, with a free Postgres from [Neon](https://neon.com): create the database, then paste its connection string when Render asks for `DATABASE_URL`. A free site sleeps after 15 quiet minutes and takes about a minute to wake. Work that came due meanwhile, such as the daily check, runs when it wakes. For checks on time every morning, use a paid instance. Any host that runs a Dockerfile will do. With `ENV=production` the app refuses to start on weak or default secrets. After changing a `*_PASSWORD` setting, run `python -m careloop passwords`.

With `DEMO_RESET=true`, as in `render.yaml`, the sample data starts over every night at 03:00 India time, so one visitor cannot use up the queue for the next. It pauses while a real Telegram chat is connected. Turn it off while testing with people on the website, or their decisions will be deleted too.

The dashboard's **Example history** is 29 invented past cases, there to show the page after a few weeks of use. They are kept apart from the live numbers and are not results.

**Telegram, for testing with people:** create a bot with @BotFather, set the three `TELEGRAM_*` values, then run `python -m careloop telegram-webhook https://your-site`. As admin, open a member and send the tester the link shown there. It works once and connects their chat to that member.

## Known limits

- The keyword list will miss symptoms phrased in ways nobody thought of. That is acceptable only because an AI check follows it. Do not rely on the offline baseline alone.
- The Hindi and Hinglish templates have not yet been checked by a second Hindi speaker.
- Language is guessed from common words, so a very short or mixed message can be read as English.
- A dismissed missed check-in is not raised again until the member replies and goes quiet once more.
- "Recovered" means the member replied, ordered or booked. It does not show that CareLoop caused it.
- Login attempts are counted in memory, so the count resets when the app restarts.

## Next steps

1. Measure an AI model and publish its numbers beside the baseline.
2. Have a second person label the 50 messages without seeing these labels.
3. Test with two or three people who follow up with clients, and write down what changes.
4. Have the Hindi and Hinglish wording checked.
