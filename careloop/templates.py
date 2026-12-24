"""The approved message templates. The AI picks a name from this list and never writes to a member.

Code picks the language: the one the member last wrote in. Staff can change it before approving.
"""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from careloop.config import Rules
from careloop.models import LANGUAGES, Member, Message

LANGUAGE_NAMES = dict(zip(LANGUAGES, ("English", "Hindi", "Hinglish"), strict=True))


@dataclass(frozen=True)
class Template:
    title: str
    use_when: str
    text: dict[str, str]  # language -> wording
    situations: tuple[str, ...]  # stall types and message labels it may be used for


TEMPLATES = {
    "check_in_new_time": Template(
        "Offer a new check-in time",
        "The usual time does not suit the member, or nothing explains the silence.",
        {
            "en": "Hi {name}, we missed you at your check-in. Would {slots} suit you better? Reply with a time and we'll book it.",
            "hi": "नमस्ते {name}, इस बार आपसे चेक-इन पर बात नहीं हो पाई। क्या {slots} का समय ठीक रहेगा? जो समय ठीक लगे, लिख दीजिए, हम बुक कर देंगे।",
            "hinglish": "Namaste {name}, is baar aapse check-in par baat nahi ho payi. Kya {slots} ka time theek rahega? Jo time theek lage, likh dijiye, hum book kar denge.",
        },
        ("missed_check_in", "scheduling"),
    ),
    "check_in_nudge": Template(
        "Gentle check-in nudge",
        "The member forgets, or sounds discouraged and a low-effort reply would help.",
        {
            "en": "Hi {name}, how have things been? A one-line reply is enough, and your coach will take it from there.",
            "hi": "नमस्ते {name}, सब कैसा चल रहा है? एक लाइन का जवाब भी काफ़ी है, आगे आपके कोच देख लेंगे।",
            "hinglish": "Namaste {name}, sab kaisa chal raha hai? Ek line ka reply bhi kaafi hai, aage aapke coach dekh lenge.",
        },
        ("missed_check_in", "general"),
    ),
    "check_in_after_travel": Template(
        "Check in after travel",
        "The member is travelling or away.",
        {
            "en": "Hi {name}, hope the trip is going well. Your coach can pick things up when you're back. Which day suits you?",
            "hi": "नमस्ते {name}, उम्मीद है आपका सफ़र अच्छा चल रहा है। लौटने के बाद आपके कोच आपसे बात कर लेंगे। आपके लिए कौन सा दिन ठीक रहेगा?",
            "hinglish": "Namaste {name}, ummeed hai aapka safar achha chal raha hai. Lautne ke baad aapke coach aapse baat kar lenge. Aapke liye kaun sa din theek rahega?",
        },
        ("missed_check_in", "scheduling"),
    ),
    "refill_reminder": Template(
        "Refill reminder",
        "The supply is running out and there is no sign of a problem with cost or delivery.",
        {
            "en": "Hi {name}, your current supply is about to run out. Reply YES and we'll place the next order.",
            "hi": "नमस्ते {name}, आपकी मौजूदा सप्लाई खत्म होने वाली है। हाँ लिखकर भेजिए, हम अगला ऑर्डर लगा देंगे।",
            "hinglish": "Namaste {name}, aapki maujooda supply khatam hone wali hai. HAAN likh kar bhejiye, hum agla order laga denge.",
        },
        ("late_refill", "refill_order"),
    ),
    "refill_delivery_help": Template(
        "Sort out delivery",
        "Past or present trouble with a delivery, address or courier, or the member is away from home.",
        {
            "en": "Hi {name}, we want your next delivery to go smoothly. Please reply with the address and a time that suits you.",
            "hi": "नमस्ते {name}, हम चाहते हैं कि आपकी अगली डिलीवरी बिना परेशानी के पहुँचे। कृपया पता और अपनी सुविधा का समय लिखकर भेजिए।",
            "hinglish": "Namaste {name}, hum chahte hain ki aapki agli delivery bina pareshani ke pahunche. Kripya address aur apni suvidha ka time likh kar bhejiye.",
        },
        ("late_refill", "refill_order"),
    ),
    "payment_options": Template(
        "Offer to discuss payment options",
        "Cost is what is holding the member back, or they asked about a charge.",
        {
            "en": "Hi {name}, if cost is a worry, reply COST and our team will go through your payment options with you.",
            "hi": "नमस्ते {name}, अगर खर्च की चिंता है, तो खर्च लिखकर भेजिए। हमारी टीम आपके साथ भुगतान के विकल्प देख लेगी।",
            "hinglish": "Namaste {name}, agar kharche ki chinta hai, to COST likh kar bhejiye. Hamari team aapke saath payment ke options dekh legi.",
        },
        ("missed_check_in", "late_refill", "unbooked_test", "cost"),
    ),
    "test_booking_slots": Template(
        "Offer blood test slots",
        "The test is due and the member only needs a time.",
        {
            "en": "Hi {name}, your blood test is due. We have {slots}. Reply with the one you'd like and we'll book it.",
            "hi": "नमस्ते {name}, आपका ब्लड टेस्ट होना बाकी है। हमारे पास {slots} का समय है। जो ठीक लगे, लिख दीजिए, हम बुक कर देंगे।",
            "hinglish": "Namaste {name}, aapka blood test hona baaki hai. Hamare paas {slots} ka time hai. Jo theek lage, likh dijiye, hum book kar denge.",
        },
        ("unbooked_test", "blood_test"),
    ),
    "test_how_to_book": Template(
        "Explain how to book a blood test",
        "The member does not know where to go or how booking works, or is away.",
        {
            "en": "Hi {name}, booking your blood test is simple: reply with your area and a day, and we'll arrange the lab.",
            "hi": "नमस्ते {name}, ब्लड टेस्ट बुक करना आसान है: अपना इलाका और कोई एक दिन लिखकर भेजिए, लैब का इंतज़ाम हम कर देंगे।",
            "hinglish": "Namaste {name}, blood test book karna aasaan hai: apna area aur koi ek din likh kar bhejiye, lab ka intezaam hum kar denge.",
        },
        ("unbooked_test", "blood_test"),
    ),
    "thanks_noted": Template(
        "Thank the member",
        "The message needs no action beyond an acknowledgement.",
        {
            "en": "Hi {name}, thank you for the message. Your care team has seen it.",
            "hi": "नमस्ते {name}, संदेश के लिए धन्यवाद। आपकी केयर टीम ने इसे देख लिया है।",
            "hinglish": "Namaste {name}, message ke liye dhanyavaad. Aapki care team ne ise dekh liya hai.",
        },
        ("general", "scheduling", "refill_order", "blood_test", "cost"),
    ),
}


def allowed_for(situation: str) -> list[str]:
    return [name for name, t in TEMPLATES.items() if situation in t.situations]


# Common Hindi words in Latin script that are not also English words.
_HINGLISH = """
    aa aap aapka aapki abhi accha achha aur baar baat band bhej bhejo bhi bhool bol chahiye chakkar dawa dawai
    dijiye diya gaya gayi haan hai hain ho hoon hota hua hum jaldi ji kab kahan kaise kal kar karo karwana ke ki
    kiya koi ko kuch kya kyun liye mahine mann mehenga mein mera mere meri mila mujhe nahi nahin namaste paise
    payega phir pichhli raha rahe rahi sab samajh se subah tha theek thi thoda toh wala waise yaad yeh
    karna chalega
"""
HINGLISH_WORDS = set(_HINGLISH.split())


def language_of(text: str) -> str | None:
    """The language a message is written in, or None if it is too short to tell."""
    if re.search("[\u0900-\u097f]", text):
        return "hi"
    words = re.findall(r"[a-z']+", text.lower())
    if len(HINGLISH_WORDS.intersection(words)) >= 2:
        return "hinglish"
    return "en" if len(words) >= 3 else None


def language_for(session: Session, member_id: int) -> str:
    """The language the member last wrote in. English if they never have, or if it is unclear."""
    recent = session.scalars(
        select(Message.body)
        .where(Message.member_id == member_id, Message.direction == "in")
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(5)
    )
    return next(filter(None, map(language_of, recent)), "en")


HINDI_DAYS = ("सोम", "मंगल", "बुध", "गुरु", "शुक्र", "शनि", "रवि")
HINDI_MONTHS = (
    "जनवरी", "फ़रवरी", "मार्च", "अप्रैल", "मई", "जून",
    "जुलाई", "अगस्त", "सितंबर", "अक्टूबर", "नवंबर", "दिसंबर",
)  # fmt: skip


def _slot(day: date, at: time, language: str) -> str:
    clock = f"{at.hour % 12 or 12}:{at:%M}"
    if language == "en":
        return f"{day:%a} {day.day} {day:%b} at {clock} {'am' if at.hour < 12 else 'pm'}"
    part = 0 if at.hour < 12 else 1 if at.hour < 16 else 2
    if language == "hi":
        when = ("सुबह", "दोपहर", "शाम")[part]
        return f"{HINDI_DAYS[day.weekday()]} {day.day} {HINDI_MONTHS[day.month - 1]} {when} {clock} बजे"
    return f"{day:%a} {day.day} {day:%b} {('subah', 'dopahar', 'shaam')[part]} {clock} baje"


def offered_slots(rules: Rules, now: datetime, language: str = "en") -> str:
    """The first time on each of the next working days (Monday to Saturday)."""
    slots, day = [], rules.today(now)
    while len(slots) < rules.slot_days:
        day += timedelta(days=1)
        if day.weekday() != 6:
            slots.append(_slot(day, rules.slot_times[len(slots) % len(rules.slot_times)], language))
    return {"en": " or ", "hi": " या ", "hinglish": " ya "}[language].join(slots)


def render(name: str, member: Member, rules: Rules, now: datetime, language: str = "en") -> str:
    first_name = member.name.split()[0]
    return TEMPLATES[name].text[language].format(name=first_name, slots=offered_slots(rules, now, language))
