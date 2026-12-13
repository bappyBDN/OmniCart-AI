"""Conversational order form for Messenger (state stored per customer).

    start (text "order this" / "Order Now" card button)
      -> size -> color -> quantity            (skipped when known or single-option)
      -> full name -> phone -> delivery address (saved profile values are reused)
      -> summary + [Confirm Order] [Change details] [Cancel]
      -> confirm_order(): live price recheck + atomic stock decrement + Order row
      -> OrderDetail (ORD-1001, variant, phone, address) + admin alert + receipt

The explicit "Confirm Order" reply is the customer's confirmation, the same
safety rule as the web checkout's Confirm button. Off-topic questions during the
flow are answered by the agent, then the customer is reminded where they were.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from fastapi import HTTPException

from backend.commerce import confirm_order, get_customer, order_code, prepare_order, save_profile
from backend.catalog_state import active_product, orderable
from backend.conversation import purchase_request, stated_name
from backend.conversation_state import get_state, set_order_state
from backend.database import transaction
from backend.config import settings
from backend.records import OrderDetail
from backend.retrieval import SIZE_WORDS, product_dict
from backend.catalog_state import amount
from models import Product

FLOW_TTL = timedelta(minutes=30)
MAX_QUICK_REPLIES = 13
STEPS = ("size", "color", "quantity", "name", "phone", "address", "confirm")

CANCEL = re.compile(r"^\s*(?:cancel(?: order| it)?|stop|never ?mind|nevermind|forget it|no thanks|"
                    r"বাতিল|থাক|লাগবে না|cancel koro|bad dao)\s*[.!।]?\s*$", re.I)
EDIT = re.compile(r"\b(?:change|edit|update|wrong|correct)\b|পরিবর্তন|ভুল", re.I)
QUESTION = re.compile(r"\?|^\s*(?:what|how|when|where|why|which|who|do|does|is|are|can|could|will|would)\b|"
                      r"(?:কি|কী|কেন|কিভাবে|কখন|কোথায়)\s*[?？]?\s*$", re.I)
BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
NEGATIVE = re.compile(r"\b(?:no|not|don'?t|nah|na|cancel|wait)\b|(?:^|\s)(?:না|নাহ|বাতিল|দাঁড়ান)(?=$|[\s,।!.?])", re.I)
AFFIRM = re.compile(
    r"\b(?:yes|yep|yeah|yup|ok(?:ay)?|sure|confirm\w*|place|go ahead|done|correct|right|perfect|ha+|hae|hya|ji+|jee|"
    r"thik ache|order (?:din|den|koren|korun|dao|koro|kore din))\b|"
    r"(?:^|\s)(?:হ্যাঁ|হ্যা|জি|জ্বি|ঠিক আছে|কনফার্ম|অর্ডার\s*(?:দিন|দেন|করুন|করেন|দাও|কনফার্ম))(?=$|[\s,।!.?])", re.I)


def _confirms(text):
    """'yes', 'ji confirm korun', 'হ্যাঁ অর্ডার দিন', 'ok vai' — a short reply that agrees."""
    value = " ".join((text or "").split())
    return bool(value) and len(value.split()) <= 8 and not NEGATIVE.search(value) and bool(AFFIRM.search(value))


def _clean(text):
    """Web chips and Messenger titles start with emoji ("✅ কনফার্ম"); match on the words."""
    return re.sub(r"^[^\w\u0980-\u09ff]+", "", text or "").strip()



NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
                "nine": 9, "ten": 10, "ekta": 1, "duita": 2, "tinta": 3, "একটি": 1, "একটা": 1, "দুইটি": 2, "দুটো": 2, "তিনটি": 3}


@dataclass
class FlowReply:
    text: str
    quick_replies: list = field(default_factory=list)
    product_id: str | None = None
    done: bool = False           # order placed or flow ended
    passthrough: bool = False    # let the agent answer this message, then append `text` as a reminder
    order: dict | None = None    # receipt for a placed order


def _qr(title, payload):
    return {"content_type": "text", "title": title[:20], "payload": payload[:1000]}


def _bn(locale):
    return (locale or "en").startswith("bn")


def _load_product(db, shop_id, product_id):
    row = db.query(Product).filter_by(product_id=product_id, shop_id=shop_id).filter(active_product()).first()
    return product_dict(row) if row else None


def _match_option(text, options, payload=None, prefix=""):
    if payload and payload.startswith(prefix):
        value = payload[len(prefix):]
        return next((o for o in options if o.casefold() == value.casefold()), None)
    cleaned = (text or "").strip().casefold()
    if not cleaned:
        return None
    for option in options:
        if cleaned == option.casefold() or re.search(rf"(?<!\w){re.escape(option.casefold())}(?!\w)", cleaned):
            return option
    for word, size in SIZE_WORDS.items():  # "medium" -> M
        if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", cleaned):
            return next((o for o in options if o.casefold() == size.casefold()), None)
    return None


def _quantity(text, payload=None):
    if payload and payload.startswith("QTY:") and payload[4:].isdigit():
        return int(payload[4:])
    value = (text or "").translate(BN_DIGITS).casefold()
    match = re.search(r"(?<![\d.])(\d{1,4})(?![\d.])", value)
    if match:
        return int(match.group(1))
    return next((n for word, n in NUMBER_WORDS.items() if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", value)), None)


def _name(text):
    candidate = stated_name(text) or (text or "").strip()
    candidate = re.sub(r"^(?:it'?s|i am|i'm|this is|name)\s*[:\-]?\s+", "", candidate, flags=re.I).strip(" .!।")
    letters = [c for c in candidate if c.isalpha()]
    if not 2 <= len(candidate) <= 80 or len(letters) < 2 or re.search(r"\d|@|http", candidate) or len(candidate.split()) > 6:
        return None
    # Commands and chat words are not names ("confirm", "ok", "change", "ji", "dam koto").
    if NOT_NAME.search(candidate):
        return None
    return candidate


NOT_NAME = re.compile(
    r"^\s*(?:confirm\w*|ok(?:ay)?|yes|no|na|ji|jee|hmm+|thanks?|change|edit|cancel|order|done|hi|hello|"
    r"kon(?:firm)?|thik ache|acha|accha)\s*[.!।]*\s*$|\b(?:price|dam|koto|size|color|colour|delivery|"
    r"address|thikana|phone|number|stock|ache|nibo|lagbe|kinbo)\b|"
    r"(?<![\u0980-\u09ff])(?:কনফার্ম|ঠিক আছে|জি|হ্যাঁ|না|ধন্যবাদ|বাতিল|পরিবর্তন|দাম|কত|সাইজ|ঠিকানা|নম্বর|ডেলিভারি)"
    r"(?![\u0980-\u09ff])", re.I)


def _phone(text, payload=None):
    raw = (payload if payload and re.fullmatch(r"\+?[\d\s\-()]{7,20}", payload) else text or "").translate(BN_DIGITS)
    match = re.search(r"\+?\d[\d\s\-()]{5,18}\d", raw)
    if not match:
        return None
    digits = re.sub(r"\D", "", match.group(0))
    if not 7 <= len(digits) <= 15:
        return None
    # Bangladesh mobile numbers: 01XXXXXXXXX (11 digits) or +8801XXXXXXXXX.
    if digits.startswith("01") and len(digits) != 11:
        return None
    return match.group(0).strip()


def _address(text):
    value = " ".join((text or "").split())
    return value if len(value) >= 12 and sum(c.isalpha() for c in value) >= 6 and len(value) <= 600 else None


def _money(value):
    return f"৳{amount(value)}"


def _variant_label(state):
    return ", ".join(v for v in (state.get("size"), state.get("color")) if v)


# ------------------------------------------------------------------ prompts

def _ask(state, product, profile, locale):
    """Advance to the next missing field and return its question."""
    bn = _bn(locale)
    name = product["name"]
    sizes, colors = product.get("sizes") or [], product.get("colors") or []
    if len(sizes) == 1 and not state.get("size"):
        state["size"] = sizes[0]
    if len(colors) == 1 and not state.get("color"):
        state["color"] = colors[0]
    if sizes and not state.get("size"):
        state["step"] = "size"
        return FlowReply(f"দারুণ পছন্দ! 😊 {name} কোন সাইজে নেবেন? আছে: {', '.join(sizes)}" if bn else
                         f"Great choice! 😊 Which size would you like for the {name}? We have {', '.join(sizes)}.",
                         [_qr(s, f"SIZE:{s}") for s in sizes[:MAX_QUICK_REPLIES]], product["product_id"])
    if colors and not state.get("color"):
        state["step"] = "color"
        flavour = str(product.get("category", "")).casefold() in ("health", "grocery", "food")
        return FlowReply((f"কোন ফ্লেভারটা নেবেন? আছে: {', '.join(colors)}" if flavour else
                          f"কোন রঙটা নেবেন? আছে: {', '.join(colors)}") if bn else
                         (f"And which flavour would you like? We have {', '.join(colors)}." if flavour else
                          f"And which color would you like? It comes in {', '.join(colors)}."),
                         [_qr(c, f"COLOR:{c}") for c in colors[:MAX_QUICK_REPLIES]], product["product_id"])
    if not state.get("quantity"):
        state["step"] = "quantity"
        options = [n for n in (1, 2, 3) if n <= product["stock_count"]]
        return FlowReply("কয়টি নেবেন?" if bn else "How many would you like?",
                         [_qr(str(n), f"QTY:{n}") for n in options], product["product_id"])
    use_saved = not state.get("editing")
    for key, value in (("name", profile.get("name")), ("phone", profile.get("phone")), ("address", profile.get("address"))):
        if not state.get(key) and use_saved and value:
            state[key] = value
            state.setdefault("prefilled", []).append(key)
    if not state.get("name"):
        state["step"] = "name"
        return FlowReply("অর্ডারটি কনফার্ম করতে আপনার পুরো নামটা বলবেন?" if bn else
                         "Perfect! To place the order, may I have your full name?", [], product["product_id"])
    if not state.get("phone"):
        state["step"] = "phone"
        return FlowReply("ধন্যবাদ! ডেলিভারির জন্য আপনার মোবাইল নম্বরটা দিন (যেমন 01712345678)।" if bn else
                         "Thanks! What's the best phone number for delivery updates?",
                         [{"content_type": "user_phone_number"}], product["product_id"])
    if not state.get("address"):
        state["step"] = "address"
        return FlowReply("আর পুরো ডেলিভারি ঠিকানাটা লিখুন — বাসা/ফ্ল্যাট, রোড, এলাকা ও জেলা।" if bn else
                         "And the full delivery address, please? (house, road, area, city)", [], product["product_id"])
    state["step"] = "confirm"
    return _summary(state, product, locale)


def _delivery(state, subtotal):
    """Delivery charge for the order's address, from the shop's shipping policy (or None)."""
    from backend import delivery
    shop_id = state.get("shop_id") or settings.shop_id
    return delivery.quote(shop_id, state.get("address"), subtotal)


def delivery_lines(quote, subtotal, bn):
    """Subtotal / delivery / grand total lines, or the honest "team will confirm" note."""
    if not quote:
        return [f"মোট (পণ্যের দাম): {_money(subtotal)}", "(ঠিকানা অনুযায়ী ডেলিভারি চার্জ আমাদের টিম জানিয়ে দেবে।)"] if bn else \
               [f"Merchandise total: {_money(subtotal)}", "(Our team will confirm the delivery charge for your address.)"]
    where = ("ঢাকার ভিতরে" if quote["zone"] == "inside" else "ঢাকার বাইরে") if bn else \
            ("inside Dhaka" if quote["zone"] == "inside" else "outside Dhaka")
    charge = ("ফ্রি 🎉" if bn else "Free 🎉") if quote["free"] else _money(quote["charge"])
    if bn:
        return [f"পণ্যের দাম: {_money(subtotal)}", f"ডেলিভারি চার্জ ({where}): {charge}", f"সর্বমোট: {_money(quote['total'])}"]
    return [f"Subtotal: {_money(subtotal)}", f"Delivery ({where}): {charge}", f"Grand total: {_money(quote['total'])}"]


def _summary(state, product, locale):
    bn = _bn(locale)
    qty, unit = state["quantity"], product["effective_price"]
    variant = _variant_label(state)
    subtotal = unit * qty
    totals = delivery_lines(_delivery(state, subtotal), subtotal, bn)
    if bn:
        lines = ["অর্ডারটা একবার মিলিয়ে নিন 👇", f"🛍 {product['name']}" + (f" ({variant})" if variant else ""),
                 f"পরিমাণ: {qty} × {_money(unit)} = {_money(subtotal)}", *totals, f"নাম: {state['name']}",
                 f"ফোন: {state['phone']}", f"ঠিকানা: {state['address']}",
                 "সব ঠিক থাকলে “কনফার্ম” লিখুন, কিছু বদলাতে চাইলে “পরিবর্তন” লিখুন।"]
    else:
        lines = ["Here's your order summary — please check it 👇", f"🛍 {product['name']}" + (f" ({variant})" if variant else ""),
                 f"Qty: {qty} × {_money(unit)} = {_money(subtotal)}", *totals, f"Name: {state['name']}",
                 f"Phone: {state['phone']}", f"Deliver to: {state['address']}",
                 "If everything looks right, just reply \"Confirm\" — or \"Change\" to edit your details."]
    replies = [_qr("✅ Confirm Order" if not bn else "✅ কনফার্ম", "ORDER_CONFIRM"),
               _qr("✏️ Change details" if not bn else "✏️ পরিবর্তন", "ORDER_EDIT"),
               _qr("❌ Cancel" if not bn else "❌ বাতিল", "ORDER_CANCEL")]
    return FlowReply("\n".join(lines), replies, product["product_id"])


def _reminder(state, locale):
    bn = _bn(locale)
    step = state.get("step")
    labels = {"size": ("size", "সাইজ"), "color": ("color", "রঙ"), "quantity": ("quantity", "পরিমাণ"),
              "name": ("full name", "পুরো নাম"), "phone": ("phone number", "মোবাইল নম্বর"),
              "address": ("delivery address", "ডেলিভারি ঠিকানা")}
    if step == "confirm":
        return ("আপনার অর্ডারটা কনফার্মের অপেক্ষায় আছে — তৈরি হলে “কনফার্ম” লিখুন 😊" if bn else
                "Your order is still waiting — just reply \"Confirm\" whenever you're ready 😊")
    en, bangla = labels.get(step, ("details", "তথ্য"))
    return (f"(আপনার অর্ডারটা চালু আছে — সুবিধামতো {bangla} পাঠান, বা বাতিল করতে “বাতিল” লিখুন।)" if bn else
            f"(We're still on your order — send your {en} whenever you're ready, or say cancel.)")



# ------------------------------------------------------------------ entry point

def _profile(db, customer_id, shop_id):
    customer = get_customer(db, customer_id, shop_id)
    profile = {"name": customer.name, "phone": customer.phone_number, "address": customer.address,
               "paused": bool(customer.human_intervention)}
    # Details the customer shared earlier in the chat ("amar nam Rahim, number 017…").
    from backend import context_engine
    for key, value in context_engine.load(db, customer_id)["customer_info"].items():
        if value and not profile.get(key):
            profile[key] = value
    return profile


def start(customer_id, shop_id, product_id, text="", locale="en", quantity=None, channel="messenger"):
    """Begin (or restart) the flow for a product, using anything already in `text`."""
    with transaction() as db:
        product = _load_product(db, shop_id, product_id)
        profile = _profile(db, customer_id, shop_id)
        if not product or profile["paused"]:
            return None
        if not orderable(product):
            return FlowReply("দাম, মুদ্রা ও স্টক বিক্রেতার নিশ্চিত করা প্রয়োজন। এখন অর্ডার করা যাবে না।" if _bn(locale) else
                             "Price, currency and stock need merchant confirmation. Checkout is not available yet.")
        if product["stock_count"] <= 0:
            set_order_state(db, customer_id, shop_id, {})
            return FlowReply(f"দুঃখিত, {product['name']} এখন স্টকে নেই।" if _bn(locale) else
                             f"Sorry, the {product['name']} is sold out right now. Want me to suggest something similar?",
                             [], product_id, done=True)
        now = datetime.utcnow().isoformat()
        state = {"product_id": product_id, "shop_id": shop_id, "started_at": now, "updated_at": now, "locale": locale, "channel": channel,
                 "size": _match_option(text, product.get("sizes") or []),
                 "color": _match_option(text, product.get("colors") or [])}
        named = quantity or _quantity_in_order_text(text)
        # Remembered from earlier in the chat: "L size ache?", "black ta", "amar nam Rahim, 017…"
        from backend import context_engine
        session = context_engine.load(db, customer_id)
        chosen = session["active_product"] if session["active_product"].get("product_code") == product_id else {}
        if not state["size"] and chosen.get("selected_size") in (product.get("sizes") or []):
            state["size"] = chosen["selected_size"]
        if not state["color"] and chosen.get("selected_color") in (product.get("colors") or []):
            state["color"] = chosen["selected_color"]
        named = named or chosen.get("quantity")
        if named and 1 <= named <= product["stock_count"]:
            state["quantity"] = named
        reply = _ask(state, product, profile, locale)
        set_order_state(db, customer_id, shop_id, state)
        return reply


def _quantity_in_order_text(text):
    from backend.conversation import named_quantity
    return named_quantity(text or "")


def active_state(customer_id, shop_id):
    with transaction() as db:
        state = dict(get_state(db, customer_id, shop_id).order_state or {})
        if state and datetime.utcnow() - datetime.fromisoformat(state.get("updated_at", "2000-01-01")) > FLOW_TTL:
            set_order_state(db, customer_id, shop_id, {})
            return {}
        return state


def handle(customer_id, shop_id, text, payload=None, focus_product_id=None, locale=None, channel="messenger"):
    """Return a FlowReply, or None when the order flow is not involved."""
    from backend.language import normalize_query
    payload = (payload or "").strip()
    text = _clean(text)
    # Reply in the customer's own language (Banglish counts as Bangla).
    locale = locale or (normalize_query(text).locale if text else "en")
    if payload.startswith("ORDER_NOW:"):
        return start(customer_id, shop_id, payload.split(":", 1)[1], "", locale, channel=channel)
    state = active_state(customer_id, shop_id)
    if not state:
        if focus_product_id and purchase_request(text or ""):
            return start(customer_id, shop_id, focus_product_id, text, locale, channel=channel)
        return None
    locale = state.get("locale", locale)
    bn = _bn(locale)
    from backend.order_tracking import is_cancel_request
    if payload == "ORDER_CANCEL" or CANCEL.match(text or "") or is_cancel_request(text or ""):
        with transaction() as db:
            set_order_state(db, customer_id, shop_id, {})
        return FlowReply("ঠিক আছে, অর্ডারটা বাতিল করে দিলাম 🙂 আর কিছু দেখাতে পারি?" if bn else
                         "No problem — I've cancelled that order. Anything else I can help you find?", [], done=True)
    with transaction() as db:
        product = _load_product(db, shop_id, state["product_id"])
        profile = _profile(db, customer_id, shop_id)
        if not product or profile["paused"]:
            set_order_state(db, customer_id, shop_id, {})
            return None
        step = state.get("step")
        accepted = _accept(step, state, product, text, payload)
        if accepted is None:  # invalid answer
            if QUESTION.search(text or "") and not payload:
                return FlowReply(_reminder(state, locale), passthrough=True, product_id=product["product_id"])
            reply = _invalid(step, state, product, locale)
            set_order_state(db, customer_id, shop_id, {**state, "updated_at": datetime.utcnow().isoformat()})
            return reply
        if accepted == "edit":
            for key in ("name", "phone", "address"):
                state.pop(key, None)
            state["editing"] = True
        if accepted == "confirm":
            set_order_state(db, customer_id, shop_id, state)
        else:
            state["updated_at"] = datetime.utcnow().isoformat()
            reply = _ask(state, product, profile, locale)
            set_order_state(db, customer_id, shop_id, state)
            return reply
    return _place(customer_id, shop_id, state, locale)


def _accept(step, state, product, text, payload):
    """Store a valid answer for `step`. Return True/'edit'/'confirm', or None if invalid."""
    if step in ("size", "color") and not payload:
        # "2 ta" while we ask for the size: keep the quantity, then ask the size again.
        named = _quantity_in_order_text(text)
        if named and 1 <= named <= product["stock_count"] and not state.get("quantity"):
            state["quantity"] = named
    if step == "size":
        value = _match_option(text, product.get("sizes") or [], payload, "SIZE:")
        if value:
            state["size"] = value
            state["color"] = state.get("color") or _match_option(text, product.get("colors") or [])
        return True if value else None
    if step == "color":
        value = _match_option(text, product.get("colors") or [], payload, "COLOR:")
        if value:
            state["color"] = value
        return True if value else None
    if step == "quantity":
        value = _quantity(text, payload)
        if value and 1 <= value <= product["stock_count"]:
            state["quantity"] = value
            return True
        state["bad_quantity"] = value
        return None
    if step == "name":
        value = _name(text)
        if value:
            state["name"] = value
        return True if value else None
    if step == "phone":
        value = _phone(text, payload)
        if value:
            state["phone"] = value
        return True if value else None
    if step == "address":
        value = _address(text)
        if value:
            state["address"] = value
        return True if value else None
    if step == "confirm":
        if payload == "ORDER_EDIT" or EDIT.search(text or ""):
            return "edit"
        if payload == "ORDER_CONFIRM" or _confirms(text):
            return "confirm"
        return None
    return None


def _invalid(step, state, product, locale):
    bn = _bn(locale)
    pid = product["product_id"]
    if step == "size":
        sizes = product.get("sizes") or []
        return FlowReply(f"এই সাইজগুলো আছে: {', '.join(sizes)} — কোনটা নেবেন?" if bn else
                         f"We have it in {', '.join(sizes)} — which one works for you?",
                         [_qr(s, f"SIZE:{s}") for s in sizes[:MAX_QUICK_REPLIES]], pid)
    if step == "color":
        colors = product.get("colors") or []
        return FlowReply(f"এই রঙগুলো আছে: {', '.join(colors)}" if bn else
                         f"It comes in {', '.join(colors)} — which would you like?",
                         [_qr(c, f"COLOR:{c}") for c in colors[:MAX_QUICK_REPLIES]], pid)
    if step == "quantity":
        stock, wanted = product["stock_count"], state.pop("bad_quantity", None)
        if wanted and wanted > stock:
            return FlowReply(f"দুঃখিত, এখন মাত্র {stock}টি আছে। {stock}টি নেবেন?" if bn else
                             f"Sorry, we only have {stock} left right now. Would you like {stock}?",
                             [_qr(str(stock), f"QTY:{stock}"), _qr("Cancel", "ORDER_CANCEL")], pid)
        return FlowReply("কয়টি লাগবে, সংখ্যায় লিখুন (যেমন 2)।" if bn else "Just send me a number, like 2.",
                         [_qr(str(n), f"QTY:{n}") for n in (1, 2, 3) if n <= stock], pid)
    if step == "name":
        return FlowReply("পুরো নামটা লিখবেন? (যেমন: Amina Rahman)" if bn else
                         "Could you type the full name for the order? (e.g. Amina Rahman)", [], pid)
    if step == "phone":
        return FlowReply("নম্বরটা ঠিক মনে হচ্ছে না। ১১ ডিজিটের মোবাইল নম্বর দিন (যেমন 01712345678)।" if bn else
                         "That number doesn't look quite right. Could you send it again? (e.g. 01712345678)",
                         [{"content_type": "user_phone_number"}], pid)
    if step == "address":
        return FlowReply("ঠিকানাটা আরেকটু বিস্তারিত লিখবেন? (বাসা, রোড, এলাকা, শহর)" if bn else
                         "Could you add a bit more detail to the address? House, road, area and city help the courier find you.",
                         [], pid)
    return _summary(state, product, locale)


def _place(customer_id, shop_id, state, locale):
    """Save contact details, create + confirm the order atomically, record details, alert admins."""
    from backend import escalation
    bn = _bn(locale)
    pid = state["product_id"]
    try:
        save_profile(customer_id, shop_id, {"name": state["name"], "phone": state["phone"], "address": state["address"]})
        draft = prepare_order(customer_id, shop_id, pid, int(state["quantity"]), automated=True)
        if draft.get("error") == "insufficient_stock":
            available = draft.get("available", 0)
            with transaction() as db:
                set_order_state(db, customer_id, shop_id, {**state, "step": "quantity", "quantity": None,
                                                           "updated_at": datetime.utcnow().isoformat()})
            return FlowReply(f"দুঃখিত, এর মধ্যে স্টক কমে গেছে — এখন {available}টি আছে। কয়টি নেবেন?" if bn else
                             f"Sorry — stock just changed and only {available} are left. How many would you like?",
                             [_qr(str(n), f"QTY:{n}") for n in range(1, min(available, 3) + 1)], pid)
        if draft.get("error"):
            raise HTTPException(409, draft.get("message", "Order could not be prepared"))
        receipt = confirm_order(customer_id, shop_id, draft["draft_id"], phone=state["phone"], address=state["address"])
    except HTTPException as exc:
        with transaction() as db:
            set_order_state(db, customer_id, shop_id, {})
        detail = str(exc.detail)
        if "Price changed" in detail:
            message = ("দাম এইমাত্র পরিবর্তন হয়েছে, তাই অর্ডারটা কনফার্ম করিনি। নতুন দাম দেখে আবার “Order” লিখুন।" if bn else
                       "The price just changed, so I didn't place the order. Say \"order this\" again and I'll show you the new total.")
        elif "stock" in detail.lower():
            message = "দুঃখিত, পণ্যটি এইমাত্র শেষ হয়ে গেছে।" if bn else "Sorry — that item just sold out, so I couldn't place the order."
        else:
            message = ("অর্ডারটা এই মুহূর্তে সম্পন্ন করা গেল না। আবার চেষ্টা করবেন, বা আমি টিমকে জানাতে পারি।" if bn else
                       "I couldn't complete the order just now. Please try again in a moment, or ask for a human and I'll bring in the team.")
        return FlowReply(message, [], pid, done=True)

    code = order_code(receipt["order_id"])
    variant = {k: state[k] for k in ("size", "color") if state.get(k)}
    subtotal = float(receipt["total_price"])
    quote = _delivery(state, subtotal)
    totals = delivery_lines(quote, subtotal, bn)
    with transaction() as db:
        channel = state.get("channel") or "messenger"
        db.add(OrderDetail(order_id=receipt["order_id"], shop_id=shop_id, order_code=code, channel=channel,
                           variant={**variant, **({"delivery_charge": quote["charge"], "grand_total": quote["total"]} if quote else {})},
                           customer_name=state["name"], phone=state["phone"],
                           delivery_address=state["address"]))
        set_order_state(db, customer_id, shop_id, {})
        escalation.enqueue_alerts(db, f"order:{receipt['order_id']}", {
            "type": "order", "order_code": code, "customer_id": customer_id, "channel": channel,
            "product_name": receipt["product_name"], "quantity": receipt["quantity"],
            "variant_label": f"({_variant_label(state)})" if variant else "", "total_price": receipt["total_price"],
            "delivery_charge": quote["charge"] if quote else None, "grand_total": quote["total"] if quote else None,
            "customer_name": state["name"], "phone": state["phone"], "address": state["address"]})
    variant_text = f" ({_variant_label(state)})" if variant else ""
    first = state["name"].split()[0] if state.get("name") else ""
    if bn:
        text = (f"ধন্যবাদ{', ' + first if first else ''}! 🎉 আপনার অর্ডারটি সফলভাবে কনফার্ম হয়েছে।\n"
                f"আপনার অর্ডার আইডি: {code}\n\n"
                f"🛍 {receipt['quantity']} × {receipt['product_name']}{variant_text}\n"
                + "\n".join(totals) + "\n"
                f"📍 {state['address']}\n📞 {state['phone']}\n\n"
                f"অর্ডারের খবর জানতে যেকোনো সময় “track {code}” লিখুন। আমাদের সাথে কেনাকাটার জন্য আবারও ধন্যবাদ! 😊")
    else:
        text = (f"Thank you{', ' + first if first else ''}! 🎉 Your order is confirmed.\n"
                f"Your order ID is {code}.\n\n"
                f"🛍 {receipt['quantity']} × {receipt['product_name']}{variant_text}\n"
                + "\n".join(totals) + "\n"
                f"📍 {state['address']}\n📞 {state['phone']}\n\n"
                f"Just say \"track {code}\" anytime to check on it. Thanks so much for shopping with us! 😊")
    return FlowReply(text, [], pid, done=True, order={**receipt, "order_code": code, "variant": variant,
                                                      "customer_name": state["name"], "address": state["address"]})
