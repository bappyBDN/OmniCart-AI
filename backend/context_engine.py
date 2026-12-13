"""Context resolution & session state tracking.

Every customer has one structured session state (the shape the shop specified):

    {"active_product": {"product_code", "product_name", "selected_size", "selected_color", "quantity"},
     "recently_viewed_products": [{"product_code", "product_name"}],
     "customer_info": {"name", "phone", "address"},
     "order_intent": "BROWSING | INQUIRING | READY_TO_ORDER"}

resolve() reads a new message against that state and returns the shop's JSON:
    {"rewritten_query", "search_target", "needs_clarification", "clarification_question",
     "updated_session_state"}
plus "product_code" (the product the message is about, if any), "reference" (how it was found:
named / pronoun / ordinal / attribute) and "source" (rules / model).

Rules resolve the common references for free: "eta/etar/this/it", "1st ta/prothomta/2nd/last",
"black color ta", "hoodie ta", a size/price question with no product named. The model (with
CONTEXT_RESOLVER_PROMPT) is asked only when a message clearly refers back but the rules cannot
tell to what; its answer is accepted only if it names a product the customer has actually seen.
Zero guessing: an unresolved reference asks the customer instead.
"""
import copy
import json
import logging
import re
import time
from datetime import datetime

from backend.language import normalize_query

log = logging.getLogger("omnicart.context")

MAX_RECENT = 8
INTENTS = ("BROWSING", "INQUIRING", "READY_TO_ORDER")
_BANGLA_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


def empty_state():
    return {"active_product": {"product_code": None, "product_name": None, "selected_size": None,
                               "selected_color": None, "quantity": None},
            "recently_viewed_products": [],
            "customer_info": {"name": None, "phone": None, "address": None},
            "order_intent": "BROWSING"}


def normalized_state(state):
    """A complete, well-typed copy of a stored state (old or partial rows are fine)."""
    clean = empty_state()
    state = state if isinstance(state, dict) else {}
    for section in ("active_product", "customer_info"):
        value = state.get(section)
        if isinstance(value, dict):
            clean[section].update({k: value.get(k) for k in clean[section]})
    viewed = state.get("recently_viewed_products")
    if isinstance(viewed, list):
        clean["recently_viewed_products"] = [
            {"product_code": str(p["product_code"]), "product_name": str(p.get("product_name") or "")}
            for p in viewed if isinstance(p, dict) and p.get("product_code")][:MAX_RECENT]
    if state.get("order_intent") in INTENTS:
        clean["order_intent"] = state["order_intent"]
    return clean


# ------------------------------------------------------------------ storage

def load(db, customer_id):
    from backend.records import SessionContext
    row = db.get(SessionContext, customer_id)
    return normalized_state(row.state if row else None)


def save(db, customer_id, shop_id, state):
    from backend.records import SessionContext
    row = db.get(SessionContext, customer_id)
    if row is None:
        row = SessionContext(customer_id=customer_id, shop_id=shop_id)
        db.add(row)
    row.state = normalized_state(state)
    row.updated_at = datetime.utcnow()


# ------------------------------------------------------------------ catalogue

_catalogue: dict[str, tuple[float, dict]] = {}


def catalogue(shop_id):
    """product_code -> {name, sizes, colors, category} for live products (cached 2 minutes)."""
    cached = _catalogue.get(shop_id)
    if cached and time.monotonic() - cached[0] < 120:
        return cached[1]
    from backend.catalog_state import active_product
    from backend.database import transaction
    from backend.retrieval import product_dict
    from models import Product
    rows = {}
    try:
        with transaction() as db:
            for product in db.query(Product).filter_by(shop_id=shop_id).filter(active_product()):
                data = product_dict(product)
                rows[data["product_id"]] = {"name": data["name"], "sizes": [str(s) for s in data.get("sizes") or []],
                                            "colors": [str(c) for c in data.get("colors") or []],
                                            "category": data.get("category") or ""}
    except Exception:
        log.warning("Could not read the catalogue for context resolution")
    _catalogue[shop_id] = (time.monotonic(), rows)
    return rows


# ------------------------------------------------------------------ reference patterns

PRONOUN = re.compile(
    r"\b(?:eta|etar|etai|eita|eitar|eitai|oita|oitar|ota|otar|eti|etir|ei ?ta|oi ?ta|this|this one|that|"
    r"that one|it|its|same|oi ?je|ager ?ta|ager ?tar|aager ?ta|previous one|ager product)\b|"
    r"এটা|এটার|এটি|এটির|এইটা|এইটার|ওটা|ওটার|ওইটা|ঐটা|সেটা|আগেরটা|আগের পণ্য", re.I)
ORDINALS = (
    (re.compile(r"\b(?:1st|first|prothom\w*|1\s*(?:no|number|nombor)|number\s*1)\b|প্রথম|১ নম্বর", re.I), 0),
    (re.compile(r"\b(?:2nd|second|ditiy\w*|dwitiy\w*|2\s*(?:no|number|nombor)|number\s*2)\b|দ্বিতীয়|দ্বিতীয়|২ নম্বর", re.I), 1),
    (re.compile(r"\b(?:3rd|third|tritiy\w*|3\s*(?:no|number|nombor)|number\s*3)\b|তৃতীয়|৩ নম্বর", re.I), 2),
    (re.compile(r"\b(?:4th|fourth|choturth\w*|4\s*(?:no|number|nombor))\b|চতুর্থ", re.I), 3),
    (re.compile(r"\b(?:5th|fifth|ponchom\w*|5\s*(?:no|number|nombor))\b|পঞ্চম", re.I), 4),
    (re.compile(r"\b(?:last|shesh\w*|sesh\w*|latest)\b|শেষ", re.I), -1),
)
# "black color ta", "kalo ta", "hoodie ta", "navy blue tar" — an attribute picked from a list.
TA_REFERENCE = re.compile(r"\b(?:ta|tar|ti|tir|tai|gula|gulo)\b|(?<=\S)(?:টা|টার|টি|টির)\b", re.I)
PRODUCT_QUESTION = re.compile(
    r"\b(?:price|dam|daam|koto|cost|stock|ache|achee|ase|available|size|sizes|colou?rs?|colou?re|rong|koyta|material|fabric|"
    r"details?|photo|picture|chobi|lagbe|nibo|nebo|kinbo|order)\b|দাম|কত|স্টক|আছে|সাইজ|রঙ|ছবি|লাগবে|নেব|নিব|কিনব|অর্ডার",
    re.I)
POLICY = re.compile(
    r"\b(?:delivery|shipping|courier|return|refund|exchange|payment|bkash|bikash|nagad|rocket|cod|cash on|"
    r"warranty|policy|charge)\b|ডেলিভারি|কুরিয়ার|ফেরত|রিফান্ড|এক্সচেঞ্জ|পেমেন্ট|বিকাশ|নগদ|ওয়ারেন্টি|চার্জ", re.I)
COLOUR_ALIASES = {
    "kalo": "black", "kala": "black", "কালো": "black", "sada": "white", "shada": "white", "সাদা": "white",
    "lal": "red", "লাল": "red", "nil": "blue", "neel": "blue", "নীল": "blue", "sobuj": "green", "সবুজ": "green",
    "holud": "yellow", "হলুদ": "yellow", "golapi": "pink", "গোলাপি": "pink", "beguni": "purple", "বেগুনি": "purple",
    "dhushor": "grey", "ছাই": "grey", "ধূসর": "grey", "badami": "brown", "khoyeri": "brown", "বাদামি": "brown",
    "komla": "orange", "কমলা": "orange", "meroon": "maroon", "মেরুন": "maroon", "nevi": "navy", "নেভি": "navy",
}
SIZE_TOKEN = re.compile(r"\b(XXXL|XXL|XL|XS|S|M|L|\d{2})\b", re.I)
SIZE_WORDS = {"small": "S", "medium": "M", "large": "L", "extra large": "XL"}
PHONE = re.compile(r"(?<!\d)(?:\+?88)?(01[3-9]\d{8})(?!\d)")
NAME = re.compile(
    r"(?:\bamar\s+nam(?:e)?\b|\bmy\s+name\s+is\b|\bname\s*[:：]|\bnam\s*[:：]|\bami\b(?=\s+(?-i:[A-Z]))|আমার\s+নাম)\s*[:：]?\s*"
    r"([A-Za-zঀ-৿][A-Za-zঀ-৿.'\- ]{1,40}?)"
    r"(?=\s*(?:,|।|\.|\bnumber\b|\bphone\b|\bmobile\b|\baddress\b|\bthikana\b|\band\b|\bar\b|নম্বর|ফোন|ঠিকানা|$))", re.I)
NOT_A_NAME = re.compile(r"\b(?:ki|kি|koto|what|na|nai|janen|bolchi|bolbo)\b|কী|কি|কত", re.I)
ADDRESS = re.compile(r"(?:\baddress\b|\bthikana\b|ঠিকানা)\s*(?:holo|is|:|：|-)?\s*[:：]?\s*(.{6,160})", re.I)


def _norm(text):
    return " ".join((text or "").translate(_BANGLA_DIGITS).split())


def _colour_terms(text):
    """Colour words in the message, English or Bangla/Banglish."""
    lowered = text.casefold()
    found = [english for word, english in COLOUR_ALIASES.items() if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", lowered)]
    return found + re.findall(r"\b(?:black|white|red|blue|green|yellow|pink|purple|grey|gray|silver|gold|brown|navy|"
                              r"orange|beige|maroon|cream|olive|khaki|teal)\b", lowered)


def match_colour(text, options):
    """The product colour the message names, e.g. "navy blue ta" -> "Navy Blue"."""
    lowered = text.casefold()
    for option in sorted(options, key=len, reverse=True):
        if re.search(rf"(?<!\w){re.escape(option.casefold())}(?!\w)", lowered):
            return option
    for term in _colour_terms(text):
        hit = next((o for o in options if term in o.casefold().split() or term == o.casefold()), None)
        if hit:
            return hit
    return None


def match_size(text, options, require_hint=False):
    """The product size the message names: "L size", "size 38", "medium"; a bare "L" only when asked."""
    lowered = text.casefold()
    hinted = bool(re.search(r"\bsize\b|সাইজ|\bmap\b", lowered))
    if require_hint and not hinted:
        return None
    for word, size in SIZE_WORDS.items():
        if re.search(rf"\b{word}\b", lowered):
            return next((o for o in options if o.casefold() == size.casefold()), None)
    for token in SIZE_TOKEN.findall(text):
        hit = next((o for o in options if o.casefold() == token.casefold()), None)
        # Single letters (S/M/L) need a "size" word nearby or a very short message.
        if hit and (len(token) > 1 or hinted or len(text.split()) <= 2):
            return hit
    return None


def customer_details(text):
    """Name / phone / address the customer volunteered in this message."""
    found = {}
    clean = _norm(text)
    phone = PHONE.search(clean.replace("-", "").replace(" ", ""))
    if phone:
        found["phone"] = phone.group(1)
    name = NAME.search(clean)
    if name and not NOT_A_NAME.search(name.group(1)):
        value = re.sub(r"\s+", " ", name.group(1)).strip(" .,-")
        if 2 <= len(value) <= 40 and not re.search(r"\d", value):
            found["name"] = value.title() if value.isascii() else value
    address = ADDRESS.search(clean)
    if address:
        value = address.group(1).strip(" .,")
        value = re.split(r"\s*(?:,\s*)?(?:\bnumber\b|\bphone\b|\bmobile\b|নম্বর|ফোন)\s*[:：]?\s*(?:\+?88)?01", value)[0]
        if len(value) >= 6:
            found["address"] = value
    return found


QUESTION_FILLER = set("""price prices size sizes color colors colour colours stock available availability how much many what
which is are its it the this that these details detail photo picture image material fabric quality ki kii koto ache ase
er ar ta tar ti vai bhai apu please plz pls do you have any there left still now take order want buy lagbe nibo nebo
kinbo korbo korte chai dam daam rong r one show me give tell about of in for and or with ar aro onno kono other
colore colorer koyta stock stocke ee e te achee nile tk taka rakben rakhben porbe total mani mane fixed bargain ase""".split())


def bare_question(text):
    """A product question that names nothing ("dam koto?", "size ki ache?", "order korbo"):
    it can only be about the product already in focus."""
    words = re.findall(r"[a-z]+|[\u0980-\u09ff]+", normalize_query(text).text.casefold())
    words += re.findall(r"[a-z]+", text.casefold())
    content = [w for w in words if w not in QUESTION_FILLER and not _colour_terms(w)
               and not SIZE_TOKEN.fullmatch(w) and not PRODUCT_QUESTION.fullmatch(w)]
    return not content


def ordinal_index(text):
    for pattern, index in ORDINALS:
        if pattern.search(text):
            return index
    return None


# ------------------------------------------------------------------ query rewriting

SEARCH_WORDS = (
    (re.compile(r"\b(?:dam|daam|koto|price|cost)\b|দাম|কত টাকা", re.I), "price"),
    (re.compile(r"\b(?:ache|ase|available|stock|pawa jabe)\b|আছে|স্টক|পাওয়া যাবে", re.I), "stock availability"),
    (re.compile(r"\bsizes?\b|সাইজ|\bmap\b", re.I), "available sizes"),
    (re.compile(r"\bcolou?rs?\b|\brong\b|রঙ|কালার", re.I), "available colors"),
    (re.compile(r"\b(?:material|fabric|kapor|quality)\b|কাপড়|ফেব্রিক|কোয়ালিটি", re.I), "material and quality"),
    (re.compile(r"\b(?:photo|picture|chobi|image)\b|ছবি", re.I), "product photo"),
    (re.compile(r"\b(?:lagbe|nibo|nebo|kinbo|order|buy)\b|লাগবে|নেব|নিব|কিনব|অর্ডার", re.I), "order"),
    (re.compile(r"\bdelivery\s*charge|ডেলিভারি\s*চার্জ", re.I), "delivery charge policy"),
    (re.compile(r"\b(?:delivery|shipping|courier|kobe pabo|koydin)\b|ডেলিভারি|কুরিয়ার", re.I), "delivery time policy"),
    (re.compile(r"\b(?:return|ferot|refund|exchange)\b|ফেরত|রিফান্ড|এক্সচেঞ্জ", re.I), "return and exchange policy"),
    (re.compile(r"\b(?:payment|bkash|bikash|nagad|rocket|cod|cash)\b|পেমেন্ট|বিকাশ|নগদ", re.I), "payment methods policy"),
)


def rewrite(message, product=None, size=None, color=None):
    """A standalone search query: product name + code + clear keywords."""
    wants = []
    for pattern, keyword in SEARCH_WORDS:
        if pattern.search(message) and keyword not in wants:
            if keyword == "delivery time policy" and "delivery charge policy" in wants:
                continue
            wants.append(keyword)
    if "delivery charge policy" in wants and "price" in wants:
        wants.remove("price")  # "delivery charge koto?" asks the charge, not a product price
    if "stock availability" in wants and ({"available sizes", "available colors"} & set(wants)):
        wants.remove("stock availability")  # "ki ki color ache?" asks the options
    subject = ""
    if product:
        subject = f"{product['product_name']} ({product['product_code']})"
        variant = " ".join(v for v in (color, size and f"size {size}") if v)
        if variant:
            subject += " " + variant
    if not wants:
        rest = normalize_query(message).text
        rest = PRONOUN.sub(" ", rest)
        for pattern, _ in ORDINALS:
            rest = pattern.sub(" ", rest)
        rest = TA_REFERENCE.sub(" ", rest)
        rest = " ".join(w for w in rest.split() if w.casefold().strip("?!।,.") not in QUESTION_FILLER)
        wants = [rest.strip(" ?!।")]
    return " ".join(part for part in (subject, " ".join(w for w in wants if w)) if part).strip() or message.strip()


def search_target(message, product):
    product_words = bool(re.search(r"price|stock|sizes|colors|material|photo|order", rewrite(message)))
    policy = bool(POLICY.search(message))
    if policy and (product or product_words):
        return "BOTH_SQL_AND_RAG"
    if policy:
        return "RAG_ONLY"
    if product and product_words:
        return "SQL_ONLY"
    return "BOTH_SQL_AND_RAG"


# ------------------------------------------------------------------ resolution

def _entry(code, products):
    return {"product_code": code, "product_name": products.get(code, {}).get("name") or code}


def _focus(state, code, products):
    """Switch the active product; selections belong to a product, so they reset on a switch."""
    active = state["active_product"]
    if active.get("product_code") != code:
        state["active_product"] = {"product_code": code, "product_name": products.get(code, {}).get("name") or code,
                                   "selected_size": None, "selected_color": None, "quantity": None}
    viewed = [p for p in state["recently_viewed_products"] if p["product_code"] != code]
    if not any(p["product_code"] == code for p in state["recently_viewed_products"]):
        state["recently_viewed_products"] = (viewed + [_entry(code, products)])[-MAX_RECENT:]


def _by_attribute(message, viewed, products):
    """Products in the recent list that the message picks by colour or name word ("kalo ta", "hoodie ta")."""
    colours = _colour_terms(message)
    words = set(re.findall(r"[a-z]{3,}", message.casefold())) - {"color", "colour", "size", "price", "koto", "dam",
                                                                  "ache", "nibo", "lagbe", "the", "one", "this"}
    hits = []
    for entry in viewed:
        product = products.get(entry["product_code"], {})
        names = set(re.findall(r"[a-z]{3,}", (product.get("name") or entry["product_name"]).casefold()))
        colour_hit = colours and any(match_colour(c, product.get("colors") or []) for c in colours)
        if colour_hit or words & names:
            hits.append(entry["product_code"])
    return hits


def resolve(message, state=None, shop_id=None, recent=(), named=None, model_factory=None, products=None):
    """Resolve one message against the session state. Never invents a product.

    named: product codes the message names explicitly (backend.agent.named_products).
    products: catalogue override for tests; otherwise read for shop_id.
    """
    from backend.conversation import purchase_request
    from backend.catalog import is_catalog_browse_question
    state = normalized_state(copy.deepcopy(state))
    products = products if products is not None else (catalogue(shop_id) if shop_id else {})
    text = _norm(message)
    viewed = state["recently_viewed_products"]
    active_code = state["active_product"].get("product_code")
    code, reference, source = None, None, "rules"
    clarify = None
    bangla = normalize_query(text).locale.startswith("bn") or bool(re.search(r"[ঀ-৿]", text))

    named = [c for c in (named or []) if c in products or not products]
    ordinal = ordinal_index(text)
    attribute_hits = _by_attribute(text, viewed, products) if TA_REFERENCE.search(text) or ordinal is None else []
    if len(named) == 1:
        code, reference = named[0], "named"
    elif len(named) > 1:
        reference = "named_many"
    elif ordinal is not None and viewed and (TA_REFERENCE.search(text) or PRODUCT_QUESTION.search(text)
                                             or re.search(r"\b(?:one|product|item)\b|টি|টা", text, re.I)
                                             or len(text.split()) <= 3):
        if -len(viewed) <= ordinal < len(viewed):
            code, reference = viewed[ordinal]["product_code"], "ordinal"
        else:
            reference = "ordinal_missing"
            clarify = ("আমি এখন পর্যন্ত {n}টি পণ্য দেখিয়েছি 😊 কোনটির কথা বলছেন — নাম বা কোড বলবেন?" if bangla else
                       "I've only shown you {n} products so far 😊 Which one do you mean — could you tell me its name or code?"
                       ).format(n=len(viewed))
    elif TA_REFERENCE.search(text) and len(set(attribute_hits)) > 1 and active_code not in attribute_hits:
        names = [products.get(c, {}).get("name") or c for c in dict.fromkeys(attribute_hits)][:4]
        clarify = (f"কোনটার কথা বলছেন — {' নাকি '.join(names)}? 😊" if bangla else
                   f"Which one do you mean — {' or '.join(names)}? 😊")
        reference = "ambiguous"
    elif TA_REFERENCE.search(text) and len(set(attribute_hits)) == 1:
        code, reference = attribute_hits[0], "attribute"
    elif TA_REFERENCE.search(text) and active_code and attribute_hits and active_code in attribute_hits:
        code, reference = active_code, "attribute"
    elif PRONOUN.search(text) or (TA_REFERENCE.search(text) and PRODUCT_QUESTION.search(text)) or (
            PRODUCT_QUESTION.search(text) and not POLICY.search(text) and bare_question(text)
            and not is_catalog_browse_question(text)):
        if active_code:
            code, reference = active_code, "pronoun"

    refers_back = bool(PRONOUN.search(text) or ordinal is not None or
                       (TA_REFERENCE.search(text) and (PRODUCT_QUESTION.search(text) or _colour_terms(text))))
    if code is None and clarify is None and refers_back and reference not in ("named_many", "ambiguous", "ordinal_missing"):
        if viewed and model_factory is not None:
            code, source = _ask_model(message, state, recent, model_factory, products), "model"
        if code is None:
            clarify = ("কোন পণ্যটির কথা বলছেন? নাম, কোড বা একটা ছবি পাঠালে এখনই দেখে দিচ্ছি 😊" if bangla else
                       "Which product do you mean? Send me its name, code or a photo and I'll check right away 😊")

    if code:
        _focus(state, code, products)
    active = state["active_product"]
    details = products.get(active.get("product_code"), {}) if active.get("product_code") else {}
    if details:
        size = match_size(text, details.get("sizes") or [], require_hint=reference not in ("named", "pronoun", None))
        colour = match_colour(text, details.get("colors") or [])
        if size:
            active["selected_size"] = size
        if colour:
            active["selected_color"] = colour
    from backend.conversation import named_quantity
    quantity = named_quantity(message)
    if quantity and active.get("product_code"):
        active["quantity"] = quantity
    state["customer_info"].update(customer_details(message))

    if purchase_request(message) or (reference and re.search(r"\b(?:lagbe|nibo|nebo|kinbo)\b|লাগবে|নেব|নিব|কিনব", text, re.I)):
        state["order_intent"] = "READY_TO_ORDER"
    elif is_catalog_browse_question(message):
        state["order_intent"] = "BROWSING"
    elif active.get("product_code") and state["order_intent"] != "READY_TO_ORDER":
        state["order_intent"] = "INQUIRING"

    product = active if code else None
    return {"rewritten_query": rewrite(text, product, active.get("selected_size") if product else None,
                                       active.get("selected_color") if product else None),
            "search_target": search_target(text, product),
            "needs_clarification": bool(clarify),
            "clarification_question": clarify,
            "updated_session_state": state,
            "product_code": code, "reference": reference, "source": source}


def _ask_model(message, state, recent, model_factory, products):
    """Ask CONTEXT_RESOLVER_PROMPT; accept only a product the customer has actually seen."""
    from pydantic import BaseModel
    from langchain_core.messages import HumanMessage, SystemMessage
    from backend.prompts import CONTEXT_RESOLVER_PROMPT

    class Resolution(BaseModel):
        rewritten_query: str = ""
        needs_clarification: bool = False
        product_code: str | None = None

    try:
        prompt = CONTEXT_RESOLVER_PROMPT.format(
            current_session_state=json.dumps(state, ensure_ascii=False),
            recent_messages=json.dumps(list(recent)[-6:], ensure_ascii=False),
            user_message=json.dumps(message, ensure_ascii=False))
        result = model_factory(Resolution).invoke(
            [SystemMessage(content=prompt), HumanMessage(content="Resolve the new user message. JSON only.")])
        result = Resolution(**(result if isinstance(result, dict) else result.model_dump()))
    except Exception:
        log.warning("Context model unavailable; asking the customer instead")
        return None
    seen = {p["product_code"] for p in state["recently_viewed_products"]} | {state["active_product"].get("product_code")}
    code = (result.product_code or "").strip()
    if result.needs_clarification or code not in seen or (products and code not in products):
        return None
    return code


# ------------------------------------------------------------------ after the reply

def observe(state, response, products=None):
    """Update the state from what the bot just showed: listed products become the
    numbered "recently viewed" list (in the order shown); the focused product becomes active."""
    state = normalized_state(copy.deepcopy(state))
    answer = response.get("answer") or ""
    shown = []
    for source in response.get("sources") or []:
        data = source.get("data") or {}
        if source.get("kind") == "product" and data.get("product_id") and data.get("name"):
            shown.append((data["product_id"], data["name"]))
    # Keep only products the reply actually mentions, in the order the customer read them.
    positions = []
    for code, name in dict(shown).items():
        where = [i for i in (answer.find(code), answer.casefold().find(name.casefold())) if i >= 0]
        if where:
            positions.append((min(where), code, name))
    listed = [(code, name) for _, code, name in sorted(positions)]
    if len(listed) > 1:
        state["recently_viewed_products"] = [{"product_code": c, "product_name": n} for c, n in listed][:MAX_RECENT]
    elif listed:
        code, name = listed[0]
        rest = [p for p in state["recently_viewed_products"] if p["product_code"] != code]
        if not any(p["product_code"] == code for p in state["recently_viewed_products"]):
            state["recently_viewed_products"] = (rest + [{"product_code": code, "product_name": name}])[-MAX_RECENT:]
    focus = response.get("focus_product_id") or (listed[0][0] if len(listed) == 1 else None)
    if focus:
        name = dict(shown).get(focus) or (products or {}).get(focus, {}).get("name") or focus
        if state["active_product"].get("product_code") != focus:
            state["active_product"] = {"product_code": focus, "product_name": name, "selected_size": None,
                                       "selected_color": None, "quantity": None}
    if (response.get("order") or {}).get("order_code"):
        # Order placed: start fresh for the next purchase, keep the customer's details.
        state["active_product"].update(selected_size=None, selected_color=None, quantity=None)
        state["order_intent"] = "BROWSING"
    return state


def info_reply(found, state, bangla):
    """Acknowledge details the customer shared before ordering."""
    first = (found.get("name") or "").split(" ")[0]
    product = state["active_product"].get("product_name")
    saved = [label for key, label in (("name", ("নাম", "name")), ("phone", ("নম্বর", "number")),
                                      ("address", ("ঠিকানা", "address"))) if found.get(key)]
    if bangla:
        what = " ও ".join(label[0] for label in saved)
        lead = f"ধন্যবাদ{', ' + first if first else ''}! 😊 আপনার {what} সেভ করে রাখলাম — অর্ডারের সময় আর লিখতে হবে না।"
        return lead + (f" {product} অর্ডার করতে চাইলে “অর্ডার করব” লিখুন।" if product else " কোন পণ্যটি দেখতে চান?")
    what = " and ".join(label[1] for label in saved)
    lead = f"Thanks{', ' + first if first else ''}! 😊 I've noted your {what} so you won't need to type it again at checkout."
    return lead + (f" Just say \"order\" whenever you'd like the {product}." if product else " What would you like to look at?")


def only_customer_details(message):
    """True when the message just shares name/phone/address (no product question)."""
    from backend.order_tracking import ORDER_WORD
    if ORDER_WORD.search(message or "") and not PHONE.search(_norm(message)):
        return {}  # "Ami order ta cancle korte chi" is about an order, not a name
    found = customer_details(message)
    if not found:
        return {}
    rest = _norm(message)
    for pattern in (NAME, ADDRESS):
        rest = pattern.sub(" ", rest)
    rest = PHONE.sub(" ", rest.replace("-", ""))
    rest = re.sub(r"\b(?:amar|my|number|phone|mobile|nombor|is|holo|and|ar|,|ok|vai|bhai|apu)\b|আমার|নম্বর|ফোন", " ", rest, flags=re.I)
    if re.search(r"[A-Za-zঀ-৿]{3,}", rest) and (PRODUCT_QUESTION.search(rest) or POLICY.search(rest)):
        return {}
    return found
