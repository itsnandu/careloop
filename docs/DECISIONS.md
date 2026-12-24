# Decision log

Each entry gives the choice, the alternative and the reason.

**Rules find stalls, not AI.** The alternative was a model that scores drop-out risk. Dates are exact, so a rule is cheaper, testable and easy to explain to staff.

**The AI returns a template name, not text.** The alternative was letting it write the message for staff to check. A tired reviewer approves plausible text. A fixed list limits the worst case to the wrong approved sentence.

**The agent must cite records it read.** The alternative was trusting its reason. A made-up reference is easy to detect in code, so an unsupported suggestion never reaches staff.

**Tools take no arguments.** The alternative was a `member_id` parameter. Binding the member in code means no message can talk the agent into reading someone else's history.

**Either symptom check can escalate.** The alternative was letting the AI overrule keyword false alarms. A needless reply costs a minute. A missed symptom could cost far more.

**If the AI fails on a new message, a person gets it at once.** The alternative was retrying later. The message might mention a symptom, so it should not wait. Stall suggestions do retry, because nothing about them is urgent.

**A symptom holds other messages.** The alternative was treating queues separately. A cheerful refill reminder after "I feel dizzy" would be a bad experience and could bury the report.

**A jobs table in Postgres, not a queue service.** The alternative was Redis with Celery. A message and its send job are saved in one transaction, so neither can exist without the other, and there is one less thing to run.

**"Sending" is saved before the call to the messaging service.** The alternative was saving only the result. If the app dies mid-send, the trace shows it may have gone out. No provider promises exactly-once delivery, so staff decide whether to resend.

**A lost connection after sending counts as "unknown", not "failed".** The alternative was retrying every error. Only errors that prove nothing was delivered are retried.

**Out-of-date appointment times stop an approval.** The alternative was quietly swapping in new ones. Staff should never send text they have not seen.

**Reject closes the stall.** The alternative was leaving it open for another suggestion. "Wrong message, still needs contact" is what Edit is for.

**The demo login cannot see real chats.** The plan asked for a login that only touches sample data. Hiding Telegram testers' messages as well protects the people who help test.

**A keyword baseline runs when no AI is configured.** The alternative was refusing to start without a key. It lets anyone try the project, and gives an AI something to beat. The screens always say when no AI is connected.

**Code picks the message language, not the AI.** The alternative was adding language to what the AI returns. Writing back in the language the member last used is a rule, so it costs nothing and is easy to test. Staff can still change it.

**Example history has its own section on the dashboard.** The alternatives were a page of zeros, or mixing invented cases into the live numbers. An invented recovery rate that looks real would be worse than an empty page.

**The nightly reset pauses while a real chat is connected.** The alternative was always resetting. That would delete a tester's messages and disconnect their phone.
