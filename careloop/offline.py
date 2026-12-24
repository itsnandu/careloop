"""A keyword baseline that stands in when no LLM is configured. It is not an AI, and the screens say so.

It keeps the app usable without a key, and gives the quality page something for an LLM to beat.
"""

import re

from careloop.ai import Case, Classification, Evidence, Suggestion
from careloop.symptoms import keyword_hit, normalise

# Checked in order; the first match wins. Written from general vocabulary.
LABEL_WORDS = [
    ("opt_out", "stop messag|stop sending|unsubscribe|message mat|messages mat|मैसेज मत|message band"),
    ("medical_question", "dose|dosage|double le|side effect|with milk|khali pet le|खुराक|के साथ ले|दवा ले सक"),
    ("blood_test", "blood test|lab|sample|test ki|report|जाँच|जांच|रिपोर्ट"),
    (
        "cost",
        "price|cost|expensive|discount|charge|payment|refund|money|paisa|paise|mehenga|mehnga|महंगा|पैसे|पैसा|खर्च|किस्त",
    ),
    ("refill_order", "refill|order|parcel|courier|deliver|medicine|tracking|dawai|dawa |दवा|पार्सल|कूरियर|पैकेट"),
    (
        "scheduling",
        "call|check-in|shift|resched|travel|slot|timing|appointment|meeting|baat ho|कॉल|समय|मिलते|बात कर",
    ),
]
REASON_WORDS = [
    ("delivery_problem", "courier|parcel|box|address|deliver|कूरियर|पार्सल"),
    ("cost_concern", "expensive|mehenga|mehnga|money|salary|price|cost|afford|खर्च|महंगा|पैसे"),
    ("travelling", "out of town|travel|trip|gaon|बाहर हूँ|vacation|abroad"),
    ("schedule_conflict", "shift|clash|timing|busy|office|slot|उस वक्त|समय"),
    ("unsure_how", "which lab|don.?t know|kahan|samajh nahi|myself or|कहाँ"),
    ("forgot", "forgot|forget|bhool|nikal gaya|भूल"),
    ("lost_motivation", "giving up|give up|worth|mann nahi|no difference|much difference|result dikh"),
]
TEMPLATE_FOR = {
    ("missed_check_in", "travelling"): "check_in_after_travel",
    ("missed_check_in", "forgot"): "check_in_nudge",
    ("missed_check_in", "lost_motivation"): "check_in_nudge",
    ("missed_check_in", "cost_concern"): "payment_options",
    ("late_refill", "cost_concern"): "payment_options",
    ("late_refill", "delivery_problem"): "refill_delivery_help",
    ("late_refill", "travelling"): "refill_delivery_help",
    ("unbooked_test", "cost_concern"): "payment_options",
    ("unbooked_test", "unsure_how"): "test_how_to_book",
    ("unbooked_test", "travelling"): "test_how_to_book",
    ("scheduling", "travelling"): "check_in_after_travel",
    ("refill_order", "delivery_problem"): "refill_delivery_help",
    ("blood_test", "unsure_how"): "test_how_to_book",
    # Used when no reason above applies.
    ("missed_check_in", None): "check_in_new_time",
    ("late_refill", None): "refill_reminder",
    ("unbooked_test", None): "test_booking_slots",
    ("scheduling", None): "check_in_new_time",
    ("refill_order", None): "refill_reminder",
    ("blood_test", None): "test_booking_slots",
    ("cost", None): "payment_options",
    ("general", None): "thanks_noted",
}
RECENT_DAYS = 30


def first_match(table: list[tuple[str, str]], text: str) -> str | None:
    clean = normalise(text)
    return next((name for name, words in table if re.search(words, clean)), None)


class OfflineBrain:
    name = "offline keyword baseline"
    is_ai = False

    def classify(self, text: str) -> Classification:
        symptom = keyword_hit(text) is not None
        label = "symptom" if symptom else first_match(LABEL_WORDS, text) or "general"
        return Classification(label=label, mentions_symptom=symptom)

    def suggest(self, case: Case) -> Suggestion:
        records = {tool.name: tool.run() for tool in case.tools}
        said = [
            m
            for m in records["get_recent_messages"]
            if m["from"] == "member" and (m["days_ago"] <= RECENT_DAYS or m["ref"] == case.trigger_ref)
        ]
        reason_code, evidence = "unknown", [Evidence(ref=case.trigger_ref, note="What triggered this case")]
        for message in reversed(said):  # newest first
            if found := first_match(REASON_WORDS, message["text"]):
                reason_code = found
                if message["ref"] != case.trigger_ref:
                    evidence.append(
                        Evidence(ref=message["ref"], note="Keyword match in the member's own words")
                    )
                break
        reason = (
            "No keyword in the last 30 days of messages explains this."
            if reason_code == "unknown"
            else f"A recent message matches the keywords for “{reason_code.replace('_', ' ')}”."
        )
        template = TEMPLATE_FOR.get((case.situation, reason_code)) or TEMPLATE_FOR[case.situation, None]
        return Suggestion(reason_code=reason_code, reason=reason, evidence=evidence, template_name=template)
