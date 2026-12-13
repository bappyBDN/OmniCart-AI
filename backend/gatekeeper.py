"""Gatekeeper & intent classifier: the first decision for every customer message.

classify() returns the routing decision as the JSON the shop specified:

    {"intent": "GREETING_SMALLTALK | PRODUCT_OR_POLICY_QUERY | OUT_OF_SCOPE | HUMAN_HANDOFF",
     "trigger_human_loop": bool, "admin_alert_reason": str | None, "direct_reply": str | None}

plus "source" ("rules" or "model") and "trigger" (the escalation code used for a handoff).

Cheap, auditable rules decide the clear cases first: greetings, closings, emoji, photos,
explicit requests for a person, complaints and obvious off-topic questions. Only a message the
rules cannot place is sent to the model with GATEKEEPER_PROMPT. If the model is unavailable the
message goes to the main agent: a customer is never left without an answer.
"""
import json
import logging
import re
from typing import Literal

from pydantic import BaseModel

from backend.conversation import purchase_request, referential_question, smalltalk_reply
from backend.language import normalize_query
from backend.prompts import GATEKEEPER_PROMPT

log = logging.getLogger("omnicart.gatekeeper")

GREETING = "GREETING_SMALLTALK"
PRODUCT = "PRODUCT_OR_POLICY_QUERY"
OUT_OF_SCOPE = "OUT_OF_SCOPE"
HANDOFF = "HUMAN_HANDOFF"


class GateDecision(BaseModel):
    intent: Literal["GREETING_SMALLTALK", "PRODUCT_OR_POLICY_QUERY", "OUT_OF_SCOPE", "HUMAN_HANDOFF"]
    trigger_human_loop: bool = False
    admin_alert_reason: str | None = None
    direct_reply: str | None = None


# Anything about the shop goes to the main agent, whatever else the message contains.
SHOP_WORDS = re.compile(
    r"\b(?:price|prices|dam|daam|dham|koto|taka|tk|bdt|size|sizes|colou?rs?|rong|stock|available|order|orders|"
    r"deliver\w*|shipping|courier|return|ferot|refund|exchange|payment|pay|bkash|bikash|nagad|rocket|cod|cash|"
    r"discount|offer|product|products|collection|catalog\w*|dress|shirts?|t-?shirts?|pants?|saree|shari|"
    r"three ?piece|borka|burka|kurti|gown|jama|kapor|panjabi|punjabi|shoes?|juta|bags?|watch|ghori|earbuds?|"
    r"mug|mat|wallet|policy|warranty|guarantee|original|quality|fabric|material|cotton|suti|design|photo|"
    r"picture|chobi|inbox|pp|track|sku_\d+|ord[-_]\d+|kinbo|nibo|nebo|lagbe|sell|selling|sale|items?|shop|"
    r"buy|recommend|suggest|gift)\b|"
    r"৳|\d|দাম|টাকা|সাইজ|রঙ|স্টক|অর্ডার|ডেলিভারি|কুরিয়ার|ফেরত|রিফান্ড|এক্সচেঞ্জ|পেমেন্ট|বিকাশ|নগদ|"
    r"ছাড়|অফার|পণ্য|প্রোডাক্ট|কালেকশন|জামা|কাপড়|পোশাক|শাড়ি|জুতা|ব্যাগ|ঘড়ি|পলিসি|ওয়ারেন্টি|ছবি|কোড|কিনব|নেব|নিব",
    re.I)

OFF_TOPIC = re.compile(
    r"\b(?:weather|abhawa|brishti|temperature|politics?|political|election|vote|prime minister|president|"
    r"jokes?|koutuk|funny story|golpo|coding|code in|python|javascript|programming|homework|math|capital of|"
    r"cricket|football|khela|khelay|match|jitbe|movie|film|song|gaan|recipe|ranna|girlfriend|boyfriend|gf|bf|"
    r"prem|bitcoin|share market|stock market)\b|"
    r"আবহাওয়া|বৃষ্টি|রাজনীতি|নির্বাচন|প্রধানমন্ত্রী|কৌতুক|গল্প বলো|অংক|রাজধানী|ক্রিকেট|ফুটবল|খেলা|জিতবে|সিনেমা|গান|রান্না|প্রেম",
    re.I)

# Explicit requests for a person, phrased the way Bangladeshi customers write them.
ASK_FOR_PERSON = re.compile(
    r"\b(?:admin|owner|manager|moderator)\b|\bcall (?:me|koren|korun|diben|den|dao|dibo)\b|"
    r"\bphone (?:diben|den|koren|korun|dao)\b|\bnumber (?:diben|den|dao)\b|"
    r"এডমিন|অ্যাডমিন|ম্যানেজার|মালিক|কল (?:দিন|দেন|করুন|করেন|দাও)|ফোন (?:দিন|দেন|করুন|করেন|দাও)", re.I)
LATE_DELIVERY = re.compile(
    r"\b(?:order|parcel|porcel|product|jinis|delivery)\b.{0,30}\b(?:ase nai|ashe nai|asheni|ashe ni|ase ni|"
    r"pai nai|paini|pailam na|pelam na|hoy nai|hoyni)\b|\bekhono (?:pai|paini|pai nai|ase nai|ashe nai|asheni)\b|"
    r"(?:অর্ডার|পার্সেল|প্রোডাক্ট|পণ্য|ডেলিভারি).{0,30}(?:আসে নাই|আসেনি|পাইনি|পাই নাই|পেলাম না|হয়নি|হয় নাই)|এখনো পাইনি|এখনও পাইনি",
    re.I)
WRONG_OR_DAMAGED = re.compile(
    r"\b(?:bhul|vul|wrong) (?:product|jinis|size|color|colour|item)\b|\bchera\b|\bnosto\b|\bbhanga\b|"
    r"ভুল (?:পণ্য|প্রোডাক্ট|জিনিস|সাইজ)|ছেঁড়া|ছেড়া|নষ্ট|ভাঙা", re.I)
FRUSTRATED = re.compile(
    # Not bare "baje"/"বাজে": it also means "o'clock" ("koyta baje delivery?").
    r"\b(?:faltu|fraud|batpar|cheat\w*|scam|worst|useless|disgusting|ridiculous)\b|"
    r"\b(?:baje|bajey) (?:service|product|quality|jinis|kaj|behavior|bebohar)\b|"
    r"ফালতু|প্রতারক|ফ্রড|বাটপার|জঘন্য|বাজে (?:সার্ভিস|পণ্য|প্রোডাক্ট|জিনিস|কাজ|ব্যবহার)", re.I)
WHOLESALE = re.compile(r"\b(?:paikari|pykari|wholesale|reseller|resell)\b|পাইকারি", re.I)
BOT_CHECK = re.compile(
    r"\b(?:tumi|apni|apnara|are you|r u)\b.{0,30}\b(?:robot|bot|ai|human|manush)\b|\brobot naki manush\b|"
    r"\bmanush naki\b|(?:তুমি|আপনি).{0,30}(?:রোবট|বট|মানুষ)", re.I)
WELLBEING = re.compile(r"\bkemon (?:achen|acho|aso)\b|\bhow are you\b|কেমন আছেন|কেমন আছো", re.I)
CLOSING = re.compile(r"(?:ok+|okay|okey|acha|accha|thik ache|hmm+|ji|jee|alright|fine|cool|nice|great|"
                     r"আচ্ছা|ঠিক আছে|ওকে|জি|জ্বি)\s*(?:vai|bhai|apu|ভাই|আপু)?\s*[.!।]*", re.I)

TRIGGER_FOR_REASON = (
    (re.compile(r"angry|frustrat|upset|rude|abus", re.I), "customer_distress"),
    (re.compile(r"late|delay|not (?:yet )?(?:arrived|received|delivered)|missing", re.I), "delivery_issue"),
    (re.compile(r"damag|broken|torn|wrong|defect|refund|return|exchange", re.I), "after_sales_request"),
    (re.compile(r"bulk|wholesale|reseller|negotiat|bargain|discount|custom", re.I), "complex_request"),
)


def decision(intent, reply=None, reason=None, source="rules", trigger=None):
    handoff = intent == HANDOFF
    return {"intent": intent, "trigger_human_loop": handoff,
            "admin_alert_reason": (reason or "Customer needs a person") if handoff else None,
            "direct_reply": reply if intent != PRODUCT else None,
            "source": source, "trigger": (trigger or "customer_request") if handoff else None}


def _bangla(message, locale):
    return (locale or "").startswith("bn") or normalize_query(message).locale.startswith("bn") or bool(
        re.search(r"[ঀ-৿]", message))


def off_topic_reply(shop_name, bangla):
    return (f"হা হা, এই বিষয়ে আমি ঠিক এক্সপার্ট নই 😅 তবে {shop_name}-এর পণ্য, দাম, অর্ডার বা ডেলিভারি নিয়ে "
            "যেকোনো প্রশ্নে আমি আছি! কী দেখতে চান?" if bangla else
            f"Haha, that's a bit outside my expertise 😅 But I'm happy to help with anything about "
            f"{shop_name}'s products, prices, orders or delivery! What can I find for you?")


def identity_reply(shop_name, bangla, wellbeing=False):
    if bangla:
        return (("আলহামদুলিল্লাহ, ভালো আছি! " if wellbeing else "") +
                f"আমি {shop_name}-এর AI অ্যাসিস্ট্যান্ট 😊 পণ্য, দাম, অর্ডার বা ডেলিভারি — যেকোনো বিষয়ে সাহায্য করতে পারি। "
                "দরকার হলে আমাদের টিমের একজন মানুষও আপনার সাথে কথা বলবেন। বলুন, কী খুঁজছেন?")
    return (("I'm doing well, thank you! " if wellbeing else "") +
            f"I'm {shop_name}'s AI assistant 😊 I can help with products, prices, orders and delivery — "
            "and a real person from our team can step in whenever you need. What are you looking for?")


def _last_bot_question(recent):
    for row in reversed(recent or []):
        if row.get("role") in ("ai", "assistant"):
            return "?" in (row.get("text") or "") or "？" in (row.get("text") or "")
    return False


def rules(message, recent=(), has_image=False, locale="en", shop_name="our shop", catalogue_terms=frozenset()):
    """The deterministic decision, or None when the model should decide."""
    text = " ".join((message or "").split())
    bangla = _bangla(text, locale)
    if has_image:
        return decision(PRODUCT)
    if not text:
        return decision(PRODUCT)
    from backend.agent import complex_order_request, handoff_trigger
    trigger = handoff_trigger(text)
    if trigger:
        return decision(HANDOFF, reason=_label(trigger), trigger=trigger)
    if ASK_FOR_PERSON.search(text):
        return decision(HANDOFF, reason="Asked for a person (admin / call)", trigger="customer_request")
    if LATE_DELIVERY.search(text):
        return decision(HANDOFF, reason="Order not received / late delivery", trigger="delivery_issue")
    if WRONG_OR_DAMAGED.search(text):
        return decision(HANDOFF, reason="Wrong or damaged product", trigger="after_sales_request")
    if FRUSTRATED.search(text):
        return decision(HANDOFF, reason="Angry / frustrated customer", trigger="customer_distress")
    if WHOLESALE.search(text) or complex_order_request(text):
        return decision(HANDOFF, reason="Wholesale / bulk inquiry", trigger="complex_request")
    social = smalltalk_reply(text, "bn" if bangla else "en")
    if social:
        return decision(GREETING, social)
    if not re.search(r"[0-9A-Za-zঀ-৿]", text):  # only emoji / punctuation
        return decision(GREETING, "😊 আর কিছু জানতে চাইলে বলবেন!" if bangla else
                        "😊 Let me know if there's anything I can help you find!")
    if BOT_CHECK.search(text):
        return decision(GREETING, identity_reply(shop_name, bangla, bool(WELLBEING.search(text))))
    # A short reply ("ji", "L", "2") answers the bot's last question. A full sentence
    # is judged on its own: most bot replies end with a friendly question.
    answering = _last_bot_question(recent) and len(text.split()) <= 3
    if CLOSING.fullmatch(text) and not answering:
        return decision(GREETING, "জি 😊 আর কিছু লাগলে জানাবেন।" if bangla else
                        "Great 😊 Just let me know if you need anything else.")
    from backend.catalog import is_catalog_browse_question, is_catalog_count_question
    from backend.retrieval import tokens
    refers_back = re.search(r"\b(?:1st|2nd|3rd|4th|5th|last|prothom\w*|ditiy\w*|eta|etar|eita|oita|ota|"
                            r"this one|that one)\b|এটা|এটার|ওটা|প্রথম|দ্বিতীয়", text, re.I)
    if (answering or refers_back or is_catalog_browse_question(text) or is_catalog_count_question(text)
            or SHOP_WORDS.search(text) or SHOP_WORDS.search(normalize_query(text).text)
            or purchase_request(text) or referential_question(text)):
        return decision(PRODUCT)
    # A word from this shop's own catalogue ("jacket", "hoodie") suggests shopping;
    # an off-topic word ("weather", "code") suggests not. Both at once: let the model decide.
    in_catalogue = bool(set(tokens(text)) & set(catalogue_terms))
    off_topic = bool(OFF_TOPIC.search(text))
    if in_catalogue and not off_topic:
        return decision(PRODUCT)
    if off_topic and not in_catalogue:
        return decision(OUT_OF_SCOPE, off_topic_reply(shop_name, bangla))
    return None


def _label(trigger):
    from backend.escalation import TRIGGER_LABELS
    return TRIGGER_LABELS.get(trigger, trigger.replace("_", " ").capitalize())


def classify(message, recent=(), has_image=False, locale="en", shop_name="our shop", model_factory=None,
             catalogue_terms=frozenset()):
    """Return the gatekeeper decision for one customer message.

    recent: the last few turns as [{"role": "user"|"ai", "text": ...}].
    model_factory(schema) returns a structured-output chat model, or raises.
    """
    decided = rules(message, recent, has_image, locale, shop_name, catalogue_terms)
    if decided:
        return decided
    if model_factory is None:
        return decision(PRODUCT)
    try:
        prompt = GATEKEEPER_PROMPT.format(
            SHOP_NAME=shop_name, recent_messages=json.dumps(list(recent)[-6:], ensure_ascii=False),
            user_message=json.dumps(message, ensure_ascii=False), has_image=str(bool(has_image)).lower())
        from langchain_core.messages import HumanMessage, SystemMessage
        result = model_factory(GateDecision).invoke(
            [SystemMessage(content=prompt), HumanMessage(content="Classify the current user message. JSON only.")])
        if isinstance(result, dict):
            result = GateDecision(**result)
    except Exception:
        log.warning("Gatekeeper model unavailable; sending the message to the main agent")
        return decision(PRODUCT, source="fallback")
    bangla = _bangla(message, locale)
    reply = (result.direct_reply or "").strip()
    # A direct reply must be short, in the customer's script and free of shop facts
    # (prices, quantities): otherwise use the reviewed template.
    usable = reply and len(reply) <= 400 and not re.search(r"\d|৳|\$", reply) and (
        not bangla or re.search(r"[ঀ-৿]", reply))
    if result.intent == HANDOFF or result.trigger_human_loop:
        reason = (result.admin_alert_reason or "Customer needs a person").strip()[:200]
        trigger = next((code for pattern, code in TRIGGER_FOR_REASON if pattern.search(reason)), "customer_request")
        return decision(HANDOFF, reason=reason, source="model", trigger=trigger)
    if result.intent == OUT_OF_SCOPE:
        return decision(OUT_OF_SCOPE, reply if usable else off_topic_reply(shop_name, bangla), source="model")
    if result.intent == GREETING:
        fallback = "জি 😊 বলুন, কীভাবে সাহায্য করতে পারি?" if bangla else "Hi there 😊 How can I help you today?"
        return decision(GREETING, reply if usable else fallback, source="model")
    return decision(PRODUCT, source="model")
