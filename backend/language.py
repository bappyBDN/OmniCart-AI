"""Deterministic Bangla/Banglish normalization before any model or embedding call."""
import re
import unicodedata
from dataclasses import dataclass


BANGLISH = {
    "lal": "red", "laal": "red", "kalo": "black", "kala": "black", "nil": "blue", "neel": "blue",
    "shobuj": "green", "sobuj": "green", "shada": "white", "sada": "white", "holud": "yellow",
    "jamdani": "jamdani", "shari": "saree", "sharee": "saree", "sari": "saree",
    "jama": "shirt", "tshart": "tshirt", "tshirt": "tshirt", "juta": "shoe", "juto": "shoe",
    "kapor": "apparel", "suti": "cotton", "sutir": "cotton", "sutii": "cotton",
    "dam": "price", "daam": "price", "dham": "price", "koto": "", "kotoo": "", "ta": "", "ti": "",
    "ache": "", "ase": "", "achen": "", "hobe": "", "pabo": "", "dekhate": "", "dekhan": "",
    "chai": "", "chay": "", "amar": "", "amake": "", "apnader": "", "ekta": "", "er": "", "ki": "",
    "moddhe": "under", "vitore": "inside", "bhitore": "inside", "baire": "outside",
    "delivery": "delivery", "delivari": "delivery", "ferot": "return", "ferat": "return",
    "refund": "refund", "taka": "", "manush": "human", "manusher": "human", "agent": "agent",
    "dhonnobad": "thanks", "dhanyabad": "thanks", "assalamualaikum": "hello",
    "medium": "size M", "large": "size L", "small": "size S",
    "eta": "this", "ata": "this", "eita": "this", "aita": "this", "oita": "that",
    "etar": "its", "atar": "its", "eitar": "its", "aitar": "its",
    "keno": "why", "kano": "why", "khabo": "consume", "khawa": "consume",
    "khেতে": "consume", "khete": "consume", "nibo": "take", "nebo": "take",
    "kinbo": "buy", "kinte": "buy", "korte": "", "bolo": "tell", "bolen": "tell",
    "dine": "days delivery", "kivabe": "how", "kemne": "how", "kobe": "when", "koydin": "how many days", "takar": "",
    "prise": "price", "tshrt": "tshirt", "tshirts": "tshirt",
    "bkash": "bkash mobile wallet payment", "bikash": "bkash mobile wallet payment",
    "nagad": "nagad mobile wallet payment", "rocket": "rocket mobile wallet payment",
    # Garment and dress vocabulary (Banglish -> English).
    "kurti": "kurti tunic", "kurtii": "kurti tunic", "kurta": "kurti tunic", "tunic": "tunic",
    "dress": "dress", "gown": "gown dress", "frock": "frock dress", "anarkali": "anarkali", "ankarkali": "anarkali",
    "palazzo": "palazzo pant", "salwar": "salwar", "shalwar": "salwar", "kameez": "kameez", "kamiz": "kameez",
    "dupatta": "dupatta", "orna": "dupatta", "odhna": "dupatta", "lehenga": "lehenga", "blouse": "blouse",
    "boroka": "borka", "burka": "borka", "borka": "borka", "threepiece": "three piece", "top": "top",
    "jacket": "jacket", "shirt": "shirt", "pant": "pant", "punjabi": "panjabi",
}
MARKERS = {"lal", "laal", "kalo", "nil", "neel", "shari", "sharee", "jama", "juta", "suti", "sutir",
           "dam", "daam", "dham", "koto", "kotoo", "ache", "ase", "hobe", "pabo", "chai", "amar", "amake", "apnader", "ferot", "dhonnobad", "manush", "manusher", "kotha",
           "eta", "ata", "eita", "aita", "oita", "etar", "atar", "eitar", "aitar", "keno", "kano",
           "khabo", "khawa", "khete", "nibo", "nebo", "kinbo", "kinte", "korte", "bolo", "bolen", "taka", "tk",
           "sobuj", "shobuj", "holud", "shada", "sada", "beguni", "komola",
           "kurti", "kurtii", "kurta", "tunic", "gown", "frock", "anarkali", "ankarkali",
           "palazzo", "salwar", "shalwar", "kameez", "kamiz", "dupatta", "orna", "odhna",
           "lehenga", "blouse", "boroka", "burka", "borka", "threepiece", "punjabi"}

# Unambiguous Banglish words only: Bangla colours, pronouns, verbs and particles.
# Garment loanwords ("tunic", "gown", "frock", "blouse", "kurti"...) are valid in
# English too and must NOT flip an otherwise-English sentence into Banglish.
STRONG_MARKERS = {
    "lal", "laal", "kalo", "kala", "nil", "neel", "shobuj", "sobuj", "shada", "sada",
    "holud", "beguni", "komola",
    "jama", "juta", "juto", "suti", "sutir", "sharee", "shari",
    "dam", "daam", "dham", "koto", "kotoo", "ache", "ase", "hobe", "pabo", "chai", "chay",
    "amar", "amake", "apnader", "apni", "tomader", "ponno", "ponnyo",
    "ferot", "ferat", "dhonnobad", "dhanyabad", "manush", "manusher", "kotha",
    "eta", "ata", "eita", "aita", "oita", "etar", "atar", "eitar", "aitar",
    "keno", "kano", "khabo", "khawa", "khete", "nibo", "nebo", "kinbo", "kinte",
    "korte", "bolo", "bolen", "taka", "tk",
    # Everyday Banglish verbs, pronouns and particles (none is an English word).
    "ami", "amra", "apnara", "er", "tar", "apnar", "tumi", "tomar", "kon", "kivabe", "kemne", "kemon", "kobe",
    "parbo", "jabe", "korbo", "korle", "korechi", "dite", "nite", "deya", "debo", "dibo", "diben",
    "hoyeche", "hoye", "peyechi", "pathiyechen", "esheche", "dekhlam", "dekhacche", "kintu", "ektu",
    "komano", "lagbe", "naki", "nai", "nei", "bhul", "vul", "valo", "bhalo", "khub", "bolte",
    "shathe", "sathe", "vai", "bhai", "apu", "dhakar", "porte", "mapbo", "banano", "baki",
    "shamne", "khule", "hole", "thakle", "bastobe", "temoni", "thik", "acha", "accha", "koydin",
    "takar", "pp", "na", "ki", "kora", "khaichen", "achen", "ajke", "ajker", "khela", "khelay", "jitbe",
    "koreche", "korben", "jante", "den", "dao", "bolbo", "bolben", "chacchi", "dorkar", "ekhon", "kalke", "porshu",
}


@dataclass(frozen=True)
class NormalizedQuery:
    original: str
    text: str
    locale: str


# Whole phrases first (Banglish customers ask delivery time without the word "delivery").
PHRASES = (
    (re.compile(r"\bhate (?:paya|pawa|paoa) jabe\b|\bhate pabo\b|\bhate paw\w*\b|\bhate ashbe\b"), "delivery time"),
    (re.compile(r"\b(?:koy|koto|koi) ?din(?: er)?(?: modd?h?e| moddhe| lagbe| lage)?\b"), "how many days delivery"),
    (re.compile(r"\bfixed (?:price|dam)\b|\bek ?dam\b|\bdam (?:kom|komano|komabe)\w*\b|\blast price\b"), "fixed price bargain"),
)
BANGLISH_EXTRA_MARKERS = {"mani", "mane", "rakben", "rakhben", "nile", "kinte", "chi", "achee", "modde", "moddhe",
                          "koyta", "koy", "cancle", "korbo", "hobe", "paya", "pabo", "lagbe", "kono", "colore"}


def normalize_query(value):
    original = unicodedata.normalize("NFKC", value)
    lowered = original.casefold().translate(str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789"))
    words = set(re.findall(r"[a-z]+", lowered))
    locale = "bn" if re.search(r"[\u0980-\u09ff]", lowered) else "bn-Latn" if words & (STRONG_MARKERS | BANGLISH_EXTRA_MARKERS) else "en"
    if locale == "bn-Latn":
        for pattern, meaning in PHRASES:
            lowered = pattern.sub(meaning, lowered)
    # Replace complete words, never substrings (e.g. 'dam' must not alter 'damaged').
    result = re.sub(r"\b[a-z]+\b", lambda m: BANGLISH.get(m[0], m[0]) if locale == "bn-Latn" else m[0], lowered)
    return NormalizedQuery(original, " ".join(result.split()), locale)


def is_bangla(value):
    return normalize_query(value).locale.startswith("bn")
