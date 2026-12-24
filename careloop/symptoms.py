"""First symptom check: a keyword list. It can only escalate. A miss still goes to the AI check.

The list leans towards false alarms on purpose: a needless human reply costs a minute,
a missed symptom could cost much more.
"""

import re
import unicodedata

# Whole words or phrases in Latin script (English and Hinglish spellings).
LATIN = """
pain|pains|painful|ache|aches|aching|headache|migraine|hurt|hurts|hurting|sore|cramp|cramps|cramping
dizzy|dizziness|giddy|lightheaded|light headed|faint|fainted|fainting|blackout|passed out|collapsed
nausea|nauseous|vomit|vomiting|vomited|threw up|throwing up|puking|diarrhea|diarrhoea|loose motions?
constipation|constipated|bloating|acidity|heartburn|reflux
fever|chills|shivering|sweating|rash|rashes|itching|itchy|hives|swelling|swollen|allergy|allergic
breathless|breathlessness|short of breath|shortness of breath|cant breathe|chest|palpitations?|heart racing
numb|numbness|tingling|weakness|very weak|fatigue|exhausted|tremors?|trembling|shaking|seizure
bleeding|blood in|bruising|blurred vision|blurry|side effects?|unwell|feeling sick|feel sick
low sugar|high sugar|hypo|sugar low|sugar high|overdose|suicidal|kill myself|depressed|panic attack
dard|sir dard|sar dard|pet dard|chakkar|chakar|ulti|ultiyan|ulti jaisa|matli|ji machal\\w*|jee machal\\w*
bukhar|bukhaar|kamzori|kamjori|thakan|khujli|sujan|soojan|jalan|ghabrahat|ghabrahaat|behosh|behoshi
saans|sans phool\\w*|dast|pet kharab|kabz|kaanp\\w*|kaamp\\w*|khoon aa\\w*|tabiyat|tabiyat kharab|bimar|beemar
"""
# Devanagari stems. Matched anywhere, because vowel signs break ordinary word boundaries.
DEVANAGARI = [
    "दर्द",
    "चक्कर",
    "उल्टी",
    "मतली",
    "मितली",
    "जी मचल",
    "बुखार",
    "कमज़ोरी",
    "कमजोरी",
    "थकान",
    "खुजली",
    "सूजन",
    "जलन",
    "घबराहट",
    "बेहोश",
    "साँस",
    "सांस",
    "दस्त",
    "पेट खराब",
    "पेट ख़राब",
    "कब्ज",
    "कब्ज़",
    "काँप",
    "कांप",
    "खून आ",
    "ख़ून आ",
    "तबीयत",
    "तबियत",
    "बीमार",
    "एलर्जी",
    "चकत्ते",
    "दाने",
    "सुन्न",
]
_latin = re.compile(rf"(?<![a-z])(?:{'|'.join(LATIN.split(chr(10))).strip('|')})(?![a-z])")


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFC", text).lower()
    text = re.sub("[\u200b-\u200f\u2060\ufeff]", "", text)  # invisible characters
    text = re.sub("['’`]", "", text)
    return re.sub(r"\s+", " ", text)


def keyword_hit(text: str) -> str | None:
    """Return the first symptom word found, or None."""
    clean = normalise(text)
    if match := _latin.search(clean):
        return match.group()
    return next((stem for stem in DEVANAGARI if unicodedata.normalize("NFC", stem) in clean), None)
