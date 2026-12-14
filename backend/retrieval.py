"""Production-shaped hybrid RAG for the web assistant.

Pipeline
--------
Live SQL/published knowledge
  -> deterministic Bangla/Banglish query plan
  -> SQL-first product filters (colour, size, budget, stock, category)
  -> structure-aware policy chunks
  -> BM25 lexical ranking + optional multilingual dense ranking
  -> reciprocal-rank fusion
  -> explainable reranking and a strict relevance gate
  -> cited source records for the agent/UI

The dense model is optional and warms in a background thread. If it is absent,
lexical retrieval still works. SQL remains the sole source of price and stock.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import struct
import threading
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable

from langchain_core.documents import Document
from sqlalchemy import String, case, cast, func, or_

from backend.config import settings
from backend.catalog_state import active_product, customer_text, orderable
from backend.database import transaction
from backend.language import normalize_query
from backend.media import product_image_url
from backend.records import EmbeddingVector, KnowledgeDocument, KnowledgeVersion, ProductAlias
from models import Policy, Product

log = logging.getLogger(__name__)

# Generic question/function words do not carry retrieval evidence. Bangla forms
# are included so short Bangla questions still work without a tokenizer model.
STOP = set("""
a an the is are was were be been being am do does did i me my mine we our ours us
you your yours he she it its they them their this that these those for of to in on
at by with and or but if then than as from about into over under again further once
here there when where why how all any both each few more most other some such no nor
not only own same so too very can could should would will just now please show find
out sold
have has had having tell want wants buy order orders product products policy policies
available price stock what which who whom whose whats hows tell me us our different
difference between something anything everything nothing thing things tell know need
needs give get got make made let lets see look looking help thanks thank hello hi
show me items item catalogue catalog inventory units unit pieces piece count total
currently store shop your yours apnar apnader kache mot koyta koyti kotogulo koto koy
ache ase apni tomader ponno ponnyo dam daam
আমি আমার আমাদের আপনার আপনাদের কি কী কত কতটা কতটি কতগুলো কতগুলি আছে আছেন হয় হবে করে করব
চাই চান দেখান দেখতে বলুন বলবে জন্য থেকে সাথে এবং বা কিন্তু না এর ও এই সেই একটি একটা টি টা
দাম পণ্য প্রোডাক্ট পলিসি নিয়ম নীতি বর্তমানে এখন মোট সংখ্যা প্রকার ধরনের জানতে চাই
""".split())

# Canonical product/policy vocabulary. Keep these deterministic: no model call is
# needed just to understand a colour, size, budget or Banglish spelling.
ALIASES = {
    "টিশার্ট": "t shirt", "টি-শার্ট": "t shirt", "টীশার্ট": "t shirt", "শার্ট": "shirt", "জামা": "shirt",
    "প্যান্ট": "pant", "জুতা": "shoe", "জুতো": "shoe", "ঘড়ি": "watch", "ঘড়ি": "watch",
    "হেডফোন": "headphone", "ইয়ারবাড": "earbud", "ইয়ারবাড": "earbud", "ব্যাগ": "backpack",
    "ওয়ালেট": "wallet", "মানিব্যাগ": "wallet", "কিবোর্ড": "keyboard", "মাউস": "mouse",
    "হুডি": "hoodie", "বোতল": "bottle", "বাতি": "lamp", "যোগা": "yoga", "ম্যাট": "mat",
    "রিফান্ড": "refund", "টাকা ফেরত": "refund", "ফেরত": "return", "রিটার্ন": "return",
    "ডেলিভারি": "delivery shipping", "শিপিং": "shipping", "পেমেন্ট": "payment",
    # "কত দিনে পাবো?" / "কবে পাবো?" in a shop chat asks for delivery time.
    "দিনে": "days delivery", "কবে": "when delivery",
    "চার্জ": "charge", "খরচ": "charge cost", "শহর": "city", "শহরের": "city",
    "ভিতরে": "inside", "ভেতরে": "inside", "বাইরে": "outside",
    "ওয়ারেন্টি": "warranty", "ওয়ারেন্টি": "warranty", "বাতিল": "cancellation",
    "বিনিময়": "exchange", "এক্সচেঞ্জ": "exchange", "নষ্ট": "damaged", "ভাঙা": "damaged",
    "ছাড়": "discount", "ছাড়": "discount", "রঙ": "color", "কালো": "black", "নীল": "blue",
    "লাল": "red", "সাদা": "white", "সবুজ": "green", "শহরে": "inside city", "বাইরে": "outside city",
    "গিফট": "gift", "উপহার": "gift", "মোড়ক": "wrapping", "মোড়ক": "wrapping",
    # English morphology that matters for policy topics.
    "cancel": "cancel cancellation", "cancellation": "cancellation cancel",
    "deliver": "deliver delivery", "delivery": "delivery",
    "pay": "pay payment", "payment": "payment",
    "ship": "ship shipping", "shipping": "shipping",
    "damage": "damage damaged", "damaged": "damaged",
    "exchange": "exchange", "return": "return",
    "subscribe": "subscribe subscription", "subscription": "subscription",
    "crypto": "crypto cryptocurrency", "cryptocurrency": "cryptocurrency",
    "authentic": "authentic authenticity", "authenticity": "authenticity",
    "retain": "retain retention", "retention": "retention",
    "modify": "modify modification", "modification": "modification modifications",
    "promo": "promo promotional", "promotional": "promotional",
    "installment": "installment installments", "installments": "installments",
    "discount": "discount discounts", "discounts": "discounts",
    "warranty": "warranty", "refund": "refund refunds", "refunds": "refunds",
    "gray": "grey", "grey": "grey",
    # Dress catalogue vocabulary (Bangla script -> English).
    "কুর্তি": "kurti tunic", "টিউনিক": "tunic", "ড্রেস": "dress", "গাউন": "gown dress",
    "ফ্রক": "frock dress", "আনারকলি": "anarkali", "আনরকলি": "anarkali",
    "প্যালাজো": "palazzo pant", "প্যালাৎজো": "palazzo pant", "সালোয়ার": "salwar", "কামিজ": "kameez",
    "ওড়না": "dupatta", "দুপাট্টা": "dupatta", "লেহেঙ্গা": "lehenga", "ব্লাউজ": "blouse",
    "বোরকা": "borka", "বোরখা": "borka", "থ্রি পিস": "three piece", "টপ": "top", "জ্যাকেট": "jacket",
    "শার্ট": "shirt", "পাঞ্জাবি": "panjabi", "পাজামা": "pant", "শাড়ি": "saree", "শাঢ়ি": "saree",
    # English spelling customers actually type.
    "sari": "saree",
}

COLOR_CANONICAL = {
    "black", "blue", "red", "white", "green", "brown", "grey", "purple", "silver",
    "gold", "navy", "beige", "clear", "olive", "khaki", "orange", "pink", "yellow",
    "wine", "midnight", "stainless", "terracotta", "floral", "assorted", "cream",
    "burgundy", "lavender", "multicolor",
    "teal", "aqua", "magenta", "plum", "rust", "mustard", "mint", "turquoise",
    "maroon", "indigo", "coral", "crimson", "scarlet",
}

SIZE_WORDS = {
    "small": "S", "medium": "M", "large": "L", "extra large": "XL", "extra-large": "XL",
    "ছোট": "S", "মাঝারি": "M", "বড়": "L", "বড়": "L",
}

CATEGORY_WORDS = {
    "electronics": "Electronics", "electronic": "Electronics",
    "apparel": "Apparel", "clothing": "Apparel", "clothes": "Apparel",
    "accessories": "Accessories", "accessory": "Accessories",
    "home": "Home", "sports": "Sports", "sport": "Sports",
    "stationery": "Stationery", "health": "Health", "beauty": "Beauty",
    "toys": "Toys", "toy": "Toys", "tools": "Tools", "tool": "Tools", "grocery": "Grocery",
}

TYPE_GROUPS = (
    {"shirt", "tshirt"}, {"pant", "sweatpant", "palazzo"}, {"short"}, {"shoe", "sneaker", "sandal"},
    {"watch"}, {"wallet"}, {"earbud"}, {"headphone"}, {"keyboard"}, {"mouse"},
    {"backpack"}, {"hoodie"}, {"bottle"}, {"lamp"}, {"mat"}, {"mug"}, {"dress", "gown", "frock", "anarkali", "lehenga"},
    {"jacket"}, {"blender"}, {"monitor"}, {"speaker"}, {"phone"}, {"laptop"},
    {"saree", "jamdani"}, {"tunic", "kurti"}, {"dupatta"},
)
ACCESSORY_WORDS = {"case", "holder", "band", "sleeve", "stand", "rest", "cable"}

POLICY_DEFAULTS = {
    "refund": "Refund Policy", "return": "Return Window",
    "shipping": "Shipping Charges & Time", "delivery": "Shipping Charges & Time",
    "payment": "Payment Methods", "warranty": "Warranty Coverage",
    "cancellation": "Order Cancellation", "exchange": "Exchange Policy",
}


def _normalise_spaces(text: str) -> str:
    return " ".join(text.split())


def expand(text: str) -> str:
    """Normalise Bangla/Banglish and expand only whole words, never substrings."""
    value = normalize_query(text or "").text
    # "Do not create/place an order" and "order korben na" are safety refusals,
    # not search topics. Removing them keeps ranking from boosting unrelated
    # "how to order" content. Intent detection still sees the original text.
    value = re.sub(
        r"\b(?:do\s+not|don'?t|please\s+do\s+not)\s+(?:create|place|make|put|submit)\s+(?:an?\s+)?order\b",
        " ", value, flags=re.I)
    value = re.sub(
        r"\b(?:অর্ডার|order)\s+(?:করবেন\s*না|করো\s*না|করব\s*না|দেবেন\s*না|"
        r"diben\s+na|korben\s+na|korbo\s+na|koro\s+na|dibo\s+na)\b",
        " ", value, flags=re.I)
    value = value.replace("t-shirt", "tshirt").replace("t shirt", "tshirt")
    # Longest first prevents "শহর" from partially consuming "শহরের".
    for source in sorted(ALIASES, key=len, reverse=True):
        if source not in value:
            continue
        value = re.sub(rf"(?<!\w){re.escape(source)}(?!\w)", f" {ALIASES[source]} ", value)
    return _normalise_spaces(value.replace("t shirt", "tshirt"))


def _stem(word: str) -> str:
    if not word.isascii():
        return word
    if word.endswith("ies") and len(word) > 4:
        return f"{word[:-3]}y"
    if word.endswith("sses"):
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def _token_list(normalised: str) -> list[str]:
    # Documents are stored with their display casing; matching must be case-insensitive.
    words = re.findall(r"[\w\u0980-\u09ff]+", (normalised or "").casefold(), re.UNICODE)
    return [stemmed for word in words if len(word) > 1 and not word.isdigit()
            and (stemmed := _stem(word)) not in STOP]


def tokens(text: str) -> list[str]:
    return _token_list(expand(text))


def offered_colors(data: dict) -> frozenset[str]:
    """Every colour the record offers or shows, accents included."""
    return frozenset(tokens(" ".join((data.get("colors") or [])
                                     + (data.get("observed_colors") or []))))


def blocking_colors(data: dict) -> frozenset[str]:
    """Colours that make a product ineligible when the customer excludes one.

    Confirmed variants always count. From a photograph only the *main* colour
    counts, because the remaining entries are accents and trims: a red kurti
    with a blue motif has to survive "not blue" while still failing "exclude
    red", and one rule cannot do both if every observed colour blocks.
    """
    confirmed = frozenset(tokens(" ".join(data.get("colors") or [])))
    observed = data.get("observed_colors") or []
    return confirmed | (frozenset(tokens(observed[0])) if observed else frozenset())


def named_in_query(product_id, plan) -> bool:
    """True when the customer typed this product ID.

    Naming an item beats colour and budget constraints -- but only as a whole
    token: a naive substring test would let the id "B" match inside "blue".
    """
    product_id = str(product_id or "")
    normalised = (getattr(plan, "normalised", "") or "").casefold()
    if len(product_id) < 4 or not normalised:
        return False
    return bool(re.search(rf"(?<!\w){re.escape(product_id.casefold())}(?!\w)", normalised))


def availability_match(query: str, data: dict) -> bool:
    """Does this record plausibly answer "Do you have X?" for this query?

    An incidental lexical hit is not evidence that we carry what was asked
    for: the word "sleeve" inside "Long-Sleeve Top" must not turn a laptop
    sleeve into a match. A record counts when the customer named its ID, when
    it belongs to a type group or category they named, or when at least half
    of the words they asked for appear in its name or category.
    """
    plan = analyse_query(query)
    if named_in_query(data.get("product_id"), plan):
        return True
    name_terms = set(tokens(f"{data.get('name') or ''} {data.get('category') or ''}"))
    if plan.groups and set().union(*plan.groups) & name_terms:
        return True
    if plan.category and str(plan.category).casefold() == str(data.get("category") or "").casefold():
        return True
    asked = set(plan.terms)
    return bool(asked) and len(asked & name_terms) * 2 >= len(asked)


def row_matches_plan(data: dict, plan) -> bool:
    """Hard constraints a browse or alternative row must satisfy.

    Only the customer's stated colours, exclusions, size and budget decide
    here -- never type relevance or coverage, because browse/alternative tools
    already chose those rows on purpose. Unknown values (no recorded price, no
    listed sizes) never disqualify a row, matching the NULL-means-unknown rule
    used for stock.
    """
    if plan is None:
        return True
    if named_in_query(data.get("product_id"), plan):
        # Naming a product beats a colour or budget constraint, exactly as the
        # graph path does: "what does IMG_005 cost, is it red?" must still see it.
        return True
    if plan.colors and not plan.colors.intersection(offered_colors(data)):
        return False
    if plan.excluded_colors and plan.excluded_colors.intersection(blocking_colors(data)):
        return False
    price = data.get("effective_price")
    if price is not None:
        if plan.max_price is not None and price > plan.max_price:
            return False
        if plan.min_price is not None and price < plan.min_price:
            return False
    if plan.size:
        sizes = [str(size).casefold() for size in (data.get("sizes") or [])]
        if sizes and plan.size.casefold() not in sizes:
            return False
    return True


def accessory_mismatch(title: str, query_terms) -> bool:
    """True when the product is *named as* an accessory the customer never asked for.

    Only the head noun counts. "Short-Sleeve Tunic" is a tunic (sleeve merely
    modifies it), while "Laptop Sleeve" is sold as a sleeve -- judging every
    occurrence would hide whole garment types from a tunic query.
    """
    words = _token_list(title)
    if not words:
        return False
    head = words[-1]
    return head in ACCESSORY_WORDS and head not in set(query_terms)


_BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


def budget_limit(query: str):
    # "BDT 1400" and "১৪০০ টাকার মধ্যে" both mean a 1400 ceiling.
    value = (query or "").translate(_BN_DIGITS)
    patterns = (
        r"(?:under|below|less than|within|max(?:imum)?|budget(?: of)?|up to|মধ্যে|নিচে|কম)"
        r"\s*(?:[$৳]|bdt|taka|tk|usd|dollars?)?\s*([\d,]+(?:\.\d+)?)",
        r"([\d,]+(?:\.\d+)?)\s*(?:under|within|of|dollars?|usd|taka|tk|bdt|টাকা|টাকার|৳)",
    )
    for pattern in patterns:
        match = re.search(pattern, value, re.I)
        if match:
            return float(match[1].replace(",", ""))
    return None


def minimum_price(query: str):
    value = (query or "").translate(_BN_DIGITS)
    match = re.search(r"(?:over|above|more than|starting at)\s*[$৳]?\s*([\d,]+(?:\.\d+)?)", value, re.I)
    return float(match[1].replace(",", "")) if match else None


@dataclass(frozen=True)
class QueryPlan:
    original: str
    normalised: str
    locale: str
    terms: tuple[str, ...]
    colors: frozenset[str]
    excluded_colors: frozenset[str]
    size: str | None
    max_price: float | None
    min_price: float | None
    in_stock: bool | None
    category: str | None
    groups: tuple[frozenset[str], ...]


# Colour words the customer explicitly rules out ("exclude red", "লাল নয়", "lal na").
# Markers are only trusted in a short window so "I want red, not blue" still
# negates blue rather than red.
_PRE_NEGATION = {
    "exclude", "excluding", "excluded", "except", "without", "avoid", "avoiding",
    "never", "not", "no", "other", "than", "minus", "leaving",
    "বাদ", "ছাড়া", "আর", "বাদে",
}
_POST_NEGATION = {"নয়", "না", "নয়া", "na", "no", "বাদ", "ছাড়া"}


def split_colors(query: str, colors: frozenset[str]) -> frozenset[str]:
    """Colours named in a negation window, removed from the positive filter."""
    words = [w.casefold() for w in re.findall(r"[\w\u0980-\u09ff]+", (query or "").casefold(), re.UNICODE)]
    excluded = set()
    for index, word in enumerate(words):
        if word not in colors:
            continue
        before = words[max(0, index - 2):index]
        after = words[index + 1:index + 2]
        if set(before) & _PRE_NEGATION or set(after) & _POST_NEGATION:
            excluded.add(word)
    return frozenset(excluded)


def _extract_size(query: str) -> str | None:
    match = re.search(r"(?i)\bsize\s*[:=]?\s*(xxl|xl|xs|s|m|l|\d{1,2})\b", query)
    if match:
        return match.group(1).upper()
    match = re.search(r"\b(XXL|XL|XS|S|M|L)\b", query)
    if match:
        return match.group(1)
    normalised = normalize_query(query).text
    for word, size in SIZE_WORDS.items():
        if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", normalised, re.I):
            return size
    return None


def analyse_query(query: str) -> QueryPlan:
    normalised = expand(query)
    term_list = _token_list(normalised)
    term_set = set(term_list)
    colors = frozenset(term_set & COLOR_CANONICAL)
    excluded_colors = split_colors(normalised, colors)
    colors = colors - excluded_colors
    size = _extract_size(query)
    stock_state = None
    if re.search(r"out of stock|sold out|স্টক\s*নেই|স্টকে\s*নেই|stock\s*শূন্য", normalised, re.I):
        stock_state = False
    elif re.search(r"in stock|available|স্টকে|আছে|পাওয়া\s*যায়|পাওয়া\s*যায়", normalised, re.I):
        stock_state = True
    category = None
    for word, category_name in CATEGORY_WORDS.items():
        if word in term_set:
            category = category_name
            break
    # "home delivery" is a policy phrase, not a request for the Home category.
    if category == "Home" and ({"delivery", "shipping"} & term_set):
        category = None
    groups = tuple(group for group in TYPE_GROUPS if group & term_set)
    return QueryPlan(
        original=query,
        normalised=normalised,
        locale=normalize_query(query).locale,
        terms=tuple(sorted(term_set)),
        colors=colors,
        excluded_colors=excluded_colors,
        size=size,
        max_price=budget_limit(normalised),
        min_price=minimum_price(normalised),
        in_stock=stock_state,
        category=category,
        groups=groups,
    )


def product_dict(product) -> dict:
    discount = product.discounted_price
    effective = discount if discount is not None and product.price is not None and 0 <= discount < product.price else product.price
    entry = product.catalog_entry
    payload = entry.payload if entry else {}
    # NUMERIC is stored exactly in SQL. Convert at the API/serialisation boundary
    # so existing JSON responses and cost arithmetic keep their historic shape.
    price = float(product.price) if product.price is not None else None
    discount = float(discount) if discount is not None else None
    effective = float(effective) if effective is not None else None
    data = {
        "product_id": product.product_id, "name": product.name, "category": product.category,
        "price": price, "discounted_price": discount, "effective_price": effective,
        "stock_count": product.stock_count, "status": "Needs confirmation" if product.stock_count is None else "Out of Stock" if product.stock_count <= 0 else "In Stock",
        "colors": product.colors or [], "sizes": product.sizes or [], "description": customer_text(product.description or ""),
        "image_url": product_image_url(product.product_id),
        "currency": entry.currency if entry else "BDT", "active": entry.active if entry else True,
        "localized": payload.get("name", {}) or {locale: fields["name"]
                      for locale, fields in payload.get("multilingual", {}).items()},
        "multilingual": payload.get("multilingual", {}), "review": payload.get("review", {}),
        "observed_colors": payload.get("visual_attributes", {}).get("observed_colors", []),
        "gallery": ["/api/catalog-media/" + image["path"].rsplit("/", 1)[-1] for image in payload.get("images", [])],
        "publication_status": "draft_requires_merchant_verification" if entry else "legacy",
    }
    data["orderable"] = orderable(data)
    return data


MAX_CHUNK_CHARS = 1800  # well inside BGE-M3's 1024-token document window


def pack_vector(vector: list[float]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def unpack_vector(data: bytes, dimension: int) -> list[float]:
    return list(struct.unpack(f"<{dimension}f", data))


def embedding_chunks(document: Document) -> list[str]:
    """Texts embedded for one retrieval document, each bounded in size.

    Products with catalogue RAG sections get one vector per section, so a
    question about care or sizing matches that section, not a diluted average.
    """
    texts = document.metadata.get("embedding_chunks") or [document.metadata["embedding_text"]]
    chunks: list[str] = []
    for text in texts:
        text = " ".join(str(text).split())
        if not text:
            continue
        chunks.extend([text] if len(text) <= MAX_CHUNK_CHARS else split_policy(text, 1500, 150))
    return chunks or [document.metadata.get("title") or document.metadata["id"]]


def split_policy(text: str, size: int = 650, overlap: int = 90) -> list[str]:
    """Paragraph/sentence-aware chunks with bounded overlap.

    The exact same chunker is used for source policies and published knowledge,
    so a version change cannot alter boundaries silently in a different module.
    """
    text = re.sub(r"\r\n?", "\n", text or "").strip()
    if not text:
        return []
    if len(text) <= size:
        return [text]
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            floor = start + max(1, size // 2)
            candidates = [
                text.rfind("\n\n", floor, end), text.rfind("\n", floor, end),
                text.rfind(". ", floor, end), text.rfind("! ", floor, end),
                text.rfind("? ", floor, end), text.rfind("।", floor, end),
            ]
            boundary = max(candidates)
            if boundary > start:
                end = boundary + 1
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(text):
            break
        start = max(start + 1, end - overlap)
    return chunks


class HybridRetriever:
    def __init__(self, dense_enabled: bool | None = None):
        # The standalone embedding service (Hugging Face ZeroGPU / Docker) takes
        # precedence over the legacy in-process dense model. Enabling the service
        # implicitly enables dense ranking so no second flag has to be flipped.
        self.dense_enabled = (settings.embedding_service_enabled or settings.dense_enabled) if dense_enabled is None else dense_enabled
        self.min_confidence = settings.rag_min_confidence
        self.dense_min_similarity = settings.rag_dense_min_similarity
        self.lock = threading.Lock()
        self.indexes: dict[str, tuple[str, dict[str, list[float]]]] = {}
        self.loading = False
        self.failed = False
        self.failed_at = 0.0
        self.embedding = None
        self.dense_status = "not_started" if self.dense_enabled else "disabled"
        # Vectors are cached by text hash, so a single product edit re-embeds one
        # document instead of the whole catalogue (each remote batch costs GPU quota).
        self._doc_vectors: dict[str, list[float]] = {}
        self._query_vectors: OrderedDict[str, list[float]] = OrderedDict()
        self.build_lock = threading.Lock()
        self.stats: dict[str, dict] = {}

    # ------------------------------------------------------------------
    # Corpus construction
    # ------------------------------------------------------------------
    def _product_documents(self, db, shop_id: str, plan: QueryPlan | None) -> list[Document]:
        query = db.query(Product).filter_by(shop_id=shop_id).filter(active_product())
        if plan:
            if plan.category:
                query = query.filter(func.lower(Product.category) == plan.category.lower())
            if plan.size:
                query = query.filter(cast(Product.sizes, String).ilike(f'%"{plan.size}"%'))
            effective = case((Product.discounted_price.is_not(None) & (Product.discounted_price < Product.price),
                              Product.discounted_price), else_=Product.price)
            if plan.max_price is not None:
                query = query.filter(effective <= plan.max_price)
            if plan.min_price is not None:
                query = query.filter(effective >= plan.min_price)
            if plan.in_stock is True:
                query = query.filter(Product.stock_count > 0)
            elif plan.in_stock is False:
                query = query.filter(Product.stock_count <= 0)
        aliases: dict[str, list[str]] = {}
        for alias in db.query(ProductAlias).filter_by(shop_id=shop_id):
            aliases.setdefault(alias.product_id, []).append(alias.alias)
        documents = []
        for product in query.all():
            data = product_dict(product)
            alias_text = " ".join(aliases.get(product.product_id, []))
            base_text = " ".join(filter(None, [
                product.product_id, product.name, product.category,
                " ".join(product.colors or []), " ".join(product.sizes or []),
                alias_text, product.description or "",
            ]))
            sections = [customer_text(doc["text"]) for doc in (product.catalog_entry.documents or [])] if product.catalog_entry else []
            embedding_text = " ".join(filter(None, [base_text, *sections]))
            documents.append(Document(
                page_content=json.dumps(data, ensure_ascii=False),
                metadata={
                    "id": f"product:{product.product_id}", "kind": "product", "title": product.name,
                    "shop_id": shop_id, "data": data, "embedding_text": embedding_text,
                    "embedding_chunks": [base_text] + [f"{product.name}: {text}" for text in sections],
                    "keywords": f"{product.product_id} {product.name} {product.name} {product.category} "
                                f"{' '.join(product.colors or [])} {' '.join(product.sizes or [])} {alias_text} "
                                f"{product.description or ''} {' '.join(sections)}",
                },
            ))
        return documents

    def _policy_documents(self, db, shop_id: str) -> list[Document]:
        documents = []
        from backend.records import PolicySource
        localized = {row.policy_id: row for row in db.query(PolicySource).filter_by(shop_id=shop_id)}
        for policy in db.query(Policy).filter_by(shop_id=shop_id).all():
            source = localized.get(policy.policy_id)
            text = policy.policy_text
            if source:
                # SQL is authoritative. Localized policy bodies are kept only while
                # their source hash still matches; after an edit they are stale.
                current = hashlib.sha256(policy.policy_text.encode()).hexdigest() == source.source_hash
                for locale, translation in source.translations.items():
                    body, *faqs = translation.split("\nFAQ: ")
                    # The English body is the canonical policy text already added above.
                    if locale != "en" and current:
                        text += "\n" + body
                    # Every FAQ block repeats the answer on its second line; only the
                    # question is a useful alias, so never index that copied answer.
                    text += "\n" + "\n".join(part.split("\n", 1)[0] for part in faqs)
            for index, chunk in enumerate(split_policy(text)):
                embedding_text = f"{policy.policy_type} {policy.policy_type} {chunk}"
                documents.append(Document(
                    page_content=chunk,
                    metadata={
                        "id": f"policy:{policy.policy_id}:{index}", "kind": "policy",
                        "title": policy.policy_type, "shop_id": shop_id, "source_type": "policy",
                        "embedding_text": embedding_text,
                        "keywords": embedding_text,
                    },
                ))
        published = db.query(KnowledgeDocument, KnowledgeVersion).join(
            KnowledgeVersion,
            (KnowledgeVersion.shop_id == KnowledgeDocument.shop_id) &
            (KnowledgeVersion.document_id == KnowledgeDocument.document_id) &
            (KnowledgeVersion.version == KnowledgeDocument.published_version),
        ).filter(KnowledgeDocument.shop_id == shop_id).all()
        for document, version in published:
            for index, chunk in enumerate(split_policy(version.content)):
                embedding_text = f"{document.title} {document.category} {chunk}"
                documents.append(Document(
                    page_content=chunk,
                    metadata={
                        "id": f"knowledge:{document.document_id}:{version.version}:{index}",
                        "kind": "policy", "title": document.title, "shop_id": shop_id,
                        "source_type": "knowledge", "version": version.version,
                        "locale": document.locale, "category": document.category,
                        "embedding_text": embedding_text, "keywords": embedding_text,
                    },
                ))
        from backend.edgecases import edgecase_documents
        documents.extend(edgecase_documents(db, shop_id))
        return documents

    def documents(self, shop_id: str, kind: str | None = None, plan: QueryPlan | None = None) -> list[Document]:
        with transaction() as db:
            documents: list[Document] = []
            if kind != "policy":
                documents.extend(self._product_documents(db, shop_id, plan))
            if kind != "product":
                documents.extend(self._policy_documents(db, shop_id))
        return documents

    # ------------------------------------------------------------------
    # Dense index lifecycle
    # ------------------------------------------------------------------
    def _index_fingerprint(self, documents: Iterable[Document]) -> str:
        digest = hashlib.sha256()
        for document in sorted(documents, key=lambda item: item.metadata["id"]):
            digest.update(document.metadata["id"].encode())
            for chunk in embedding_chunks(document):
                digest.update(chunk.encode())
        return digest.hexdigest()

    def _build_embedding(self):
        """Choose the vector backend once: standalone service, then in-process."""
        if settings.embedding_service_enabled:
            from backend.embedding_adapter import ServiceEmbeddings
            from backend.embedding_client import get_embedding_client
            return ServiceEmbeddings(get_embedding_client(), expected_dim=settings.embedding_text_dim)
        from langchain_huggingface import HuggingFaceEmbeddings
        return HuggingFaceEmbeddings(
            model_name=settings.embedding_model,
            model_kwargs={"local_files_only": not settings.embedding_download, "device": "cpu"},
            encode_kwargs={"normalize_embeddings": True},
        )

    @staticmethod
    def model_key() -> str:
        """Identity of stored vectors: a model/revision/dimension change re-embeds."""
        if settings.embedding_service_enabled:
            return (f"service:{settings.embedding_text_model}@{settings.embedding_text_revision}"
                    f":{settings.embedding_text_dim}")
        return f"local:{settings.embedding_model}"

    # Persistent vectors are best-effort: a database hiccup only costs re-embedding.
    def _load_stored(self, model: str, keys: list[str]) -> dict[str, list[float]]:
        found: dict[str, list[float]] = {}
        try:
            with transaction() as db:
                for start in range(0, len(keys), 500):
                    rows = db.query(EmbeddingVector).filter(
                        EmbeddingVector.model == model,
                        EmbeddingVector.text_hash.in_(keys[start:start + 500])).all()
                    for row in rows:
                        found[row.text_hash] = unpack_vector(row.vector, row.dimension)
        except Exception as exc:
            log.warning("Stored vectors unavailable (%s); embedding afresh.", type(exc).__name__)
        return found

    def _store(self, model: str, items: dict[str, list[float]]) -> None:
        if not items:
            return
        try:
            with transaction() as db:
                for key, vector in items.items():
                    db.merge(EmbeddingVector(model=model, text_hash=key, dimension=len(vector),
                                             vector=pack_vector(vector)))
        except Exception as exc:
            log.warning("Could not persist %s vectors (%s); they stay in memory.", len(items), type(exc).__name__)

    def _build_index(self, shop_id: str, documents: list[Document], fingerprint: str,
                     progress=None, force: bool = False) -> dict:
        """Chunk, reuse stored vectors, embed only what is missing, then publish."""
        if self.embedding is None:
            self.embedding = self._build_embedding()
        model = self.model_key()
        chunk_keys: dict[str, list[str]] = {}
        texts: dict[str, str] = {}
        for document in documents:
            keys = []
            for chunk in embedding_chunks(document):
                key = self._text_key(chunk)
                texts.setdefault(key, chunk)
                keys.append(key)
            chunk_keys[document.metadata["id"]] = keys
        wanted = list(texts)
        if force:
            cached: dict[str, list[float]] = {}
        else:
            cached = {key: self._doc_vectors[key] for key in wanted if key in self._doc_vectors}
            stored = self._load_stored(model, [key for key in wanted if key not in cached])
            self._doc_vectors.update(stored)
            cached.update(stored)
        missing = [key for key in wanted if key not in cached]
        total, done = len(wanted), len(wanted) - len(missing)
        if progress:
            progress(done, total)
        batch_size = max(1, int(getattr(self.embedding, "batch_size", 32) or 32))
        for start in range(0, len(missing), batch_size):
            batch = missing[start:start + batch_size]
            fresh = self.embedding.embed_documents([texts[key] for key in batch])
            if len(fresh) != len(batch):
                raise RuntimeError("embedding count mismatch")
            produced = dict(zip(batch, fresh))
            self._doc_vectors.update(produced)
            self._store(model, produced)  # partial progress survives a failure
            done += len(batch)
            if progress:
                progress(done, total)
        if len(self._doc_vectors) > 50_000:
            self._doc_vectors = {key: self._doc_vectors[key] for key in wanted}
        index = {doc_id: [self._doc_vectors[key] for key in keys] for doc_id, keys in chunk_keys.items()}
        stats = {"documents": len(documents), "chunks": total, "embedded": len(missing),
                 "reused": total - len(missing), "model": model,
                 "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        with self.lock:
            self.indexes[shop_id] = (fingerprint, index)
            self.stats[shop_id] = stats
            self.dense_status = "ready"
            self.failed = False
        log.info("Dense index ready for %s: %s documents, %s chunks (%s newly embedded).",
                 shop_id, len(documents), total, len(missing))
        return stats

    def _warm(self, shop_id: str, documents: list[Document], fingerprint: str) -> None:
        try:
            with self.build_lock:
                self._build_index(shop_id, documents, fingerprint)
        except Exception as exc:
            # Reason strings are safe (network/provider status); they never carry keys.
            log.warning("Dense index unavailable; lexical RAG remains active (%s: %s).",
                        type(exc).__name__, exc)
            with self.lock:
                self.failed = True
                self.failed_at = time.monotonic()
                self.dense_status = "unavailable"
        finally:
            with self.lock:
                self.loading = False

    def reindex(self, shop_id: str, progress=None, force: bool = False) -> dict:
        """Synchronous full rebuild for the admin "embed now" action. Raises on failure."""
        if not self.dense_enabled:
            raise RuntimeError("Dense search is disabled: set EMBEDDING_SERVICE_ENABLED=true")
        documents = self.documents(shop_id)
        if not documents:
            raise RuntimeError("Nothing to index: the catalogue and knowledge base are empty")
        with self.build_lock:
            with self.lock:
                self.loading, self.dense_status = True, "indexing"
            try:
                return self._build_index(shop_id, documents, self._index_fingerprint(documents), progress, force)
            except Exception:
                with self.lock:
                    self.failed, self.failed_at, self.dense_status = True, time.monotonic(), "unavailable"
                raise
            finally:
                with self.lock:
                    self.loading = False

    def warm(self, shop_id: str):
        documents = self.documents(shop_id)
        fingerprint = self._index_fingerprint(documents)
        with self.lock:
            current = self.indexes.get(shop_id)
            # A failed build (sleeping Space, cold start, quota) is retried after a
            # cooldown instead of disabling dense search for the process lifetime.
            retry_ok = not self.failed or time.monotonic() - self.failed_at >= settings.embedding_retry_after
            should_start = bool(documents) and self.dense_enabled and not self.loading and retry_ok and (
                not current or current[0] != fingerprint
            )
            if should_start:
                self.loading = True
                self.dense_status = "indexing"
                threading.Thread(target=self._warm, args=(shop_id, documents, fingerprint), daemon=True).start()
        return current if current and current[0] == fingerprint else None

    def invalidate(self, shop_id: str | None = None) -> None:
        """Explicit refresh for admin publish/rollback or a failed model load."""
        with self.lock:
            if shop_id:
                self.indexes.pop(shop_id, None)
            else:
                self.indexes.clear()
            self.failed = False
            self.dense_status = "not_started" if self.dense_enabled else "disabled"

    # ------------------------------------------------------------------
    # Ranking helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _text_key(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _query_vector(self, text: str) -> list[float]:
        key = self._text_key(text)
        with self.lock:
            cached = self._query_vectors.get(key)
            if cached is not None:
                self._query_vectors.move_to_end(key)
                return cached
        vector = self.embedding.embed_query(text)
        with self.lock:
            self._query_vectors[key] = vector
            while len(self._query_vectors) > 512:
                self._query_vectors.popitem(last=False)
        return vector

    @staticmethod
    def _cosine(a: list[float], b: list[float]) -> float:
        if not a or not b or len(a) != len(b):
            return 0.0
        dot = sum(x * y for x, y in zip(a, b))
        norm_a = math.sqrt(sum(x * x for x in a))
        norm_b = math.sqrt(sum(y * y for y in b))
        return dot / (norm_a * norm_b) if norm_a and norm_b else 0.0

    @staticmethod
    def _title_coverage(title_terms: set[str], query_terms: set[str]) -> float:
        return len(title_terms & query_terms) / len(title_terms) if title_terms else 0.0

    def search(self, query: str, shop_id: str, kind: str | None = None, limit: int = 5) -> list[dict]:
        plan = analyse_query(query)
        if not plan.terms and not (
            plan.colors or plan.size or plan.max_price is not None or plan.min_price is not None
            or plan.in_stock is not None or plan.category
        ):
            return []
        documents = self.documents(shop_id, kind, plan)
        if not documents:
            return []
        index = self.warm(shop_id) if self.dense_enabled else None
        query_terms = set(plan.terms)
        corpora = [_token_list(document.metadata["keywords"]) for document in documents]
        document_frequency = Counter(term for corpus in corpora for term in set(corpus))
        total_documents = len(documents)
        average_length = sum(len(corpus) for corpus in corpora) / max(1, total_documents)
        lexical_scores: dict[str, float] = {}
        lexical_confidence: dict[str, float] = {}

        for document, corpus in zip(documents, corpora):
            counts = Counter(corpus)
            title_terms = set(_token_list(document.metadata["title"]))
            matched_terms = query_terms & set(corpus)
            score = 0.0
            for term in query_terms:
                frequency = counts[term]
                if not frequency:
                    continue
                inverse_document_frequency = math.log(
                    1 + (total_documents - document_frequency[term] + 0.5) / (document_frequency[term] + 0.5)
                )
                denominator = frequency + 1.5 * (0.25 + 0.75 * len(corpus) / max(average_length, 1))
                score += inverse_document_frequency * frequency * 2.5 / denominator
            title_overlap = len(title_terms & query_terms)
            score += 2.2 * title_overlap
            if title_terms and title_terms.issubset(query_terms):
                score += 8 * len(title_terms)
            if document.metadata["title"].casefold() in plan.normalised.casefold():
                score += 6
            if document.metadata.get("kind") == "product":
                if any(group & query_terms and group & title_terms for group in TYPE_GROUPS):
                    score += 4
                if document.metadata.get("data", {}).get("product_id", "").casefold() in plan.normalised.casefold():
                    score += 10
            else:
                for term, title in POLICY_DEFAULTS.items():
                    if term in query_terms and document.metadata["title"] == title:
                        score += 3
            if score <= 0:
                continue
            key = document.metadata["id"]
            lexical_scores[key] = score
            coverage = len(matched_terms) / max(1, len(query_terms))
            title_coverage = self._title_coverage(title_terms, query_terms)
            exact_topic = bool(title_terms and title_terms.issubset(query_terms))
            type_match = any(group & query_terms and group & title_terms for group in TYPE_GROUPS)
            lexical_confidence[key] = min(0.99, max(
                coverage,
                title_coverage * 0.9,
                0.9 if exact_topic else 0.0,
                0.8 if type_match else 0.0,
            ))

        # Attribute-only requests such as "out of stock products" or "products
        # under $30" carry no semantic term after stopword removal. The SQL filter
        # is the user's intent, so return the filtered rows deterministically.
        if not lexical_scores and not query_terms and (
            plan.colors or plan.size or plan.max_price is not None or plan.min_price is not None
            or plan.in_stock is not None or plan.category
        ):
            for document in documents:
                lexical_scores[document.metadata["id"]] = 1.0
                lexical_confidence[document.metadata["id"]] = 0.8

        dense_scores: dict[str, float] = {}
        if index and self.embedding:
            try:
                query_vector = self._query_vector(plan.normalised)
                for document in documents:
                    vectors = index[1].get(document.metadata["id"])
                    if not vectors:
                        continue
                    if vectors and isinstance(vectors[0], (int, float)):
                        vectors = [vectors]
                    # A document scores by its best-matching chunk.
                    similarity = max(self._cosine(query_vector, vector) for vector in vectors)
                    if similarity >= self.dense_min_similarity:
                        dense_scores[document.metadata["id"]] = similarity
            except Exception:
                log.warning("Dense query failed; lexical results retained")

        fused: dict[str, float] = {}
        for weight, scores in ((1.2, lexical_scores), (1.0, dense_scores)):
            for rank, key in enumerate(sorted(scores, key=scores.get, reverse=True)):
                fused[key] = fused.get(key, 0.0) + weight / (60 + rank + 1)
        if not fused:
            return []

        max_lexical = max(lexical_scores.values(), default=1.0)
        filter_only = not query_terms and bool(
            plan.colors or plan.size or plan.max_price is not None or plan.min_price is not None
            or plan.in_stock is not None or plan.category
        )
        candidates = []
        for document in documents:
            key = document.metadata["id"]
            if key not in fused:
                continue
            data = document.metadata.get("data") or {}
            if document.metadata["kind"] == "product":
                if plan.groups and not any(group & query_terms and group & set(_token_list(document.metadata["title"])) for group in plan.groups):
                    continue
                title_terms = set(_token_list(document.metadata["title"]))
                if plan.groups and accessory_mismatch(document.metadata["title"], query_terms):
                    continue
                # Discovery search matches confirmed variants *and* colours observed in
                # the photo (products with no confirmed variants would otherwise be
                # unreachable). Aggregate counts keep using confirmed colours only.
                if plan.colors and not plan.colors.intersection(offered_colors(data)):
                    continue
                if plan.excluded_colors and plan.excluded_colors.intersection(blocking_colors(data)):
                    continue
                if plan.size and plan.size.casefold() not in [size.casefold() for size in data.get("sizes", [])]:
                    continue
                if plan.max_price is not None and data.get("effective_price", 0) > plan.max_price:
                    continue
                if plan.min_price is not None and data.get("effective_price", 0) < plan.min_price:
                    continue
            lexical_score = lexical_scores.get(key, 0.0)
            dense_score = dense_scores.get(key, 0.0)
            title_terms = set(_token_list(document.metadata["title"]))
            coverage = len(query_terms & set(corpus := _token_list(document.metadata["keywords"]))) / max(1, len(query_terms))
            title_coverage = self._title_coverage(title_terms, query_terms)
            phrase = document.metadata["title"].casefold() in plan.normalised.casefold()
            exact_topic = bool(title_terms and title_terms.issubset(query_terms))
            type_match = any(group & query_terms and group & title_terms for group in TYPE_GROUPS)
            relevance = (
                0.45 * (lexical_score / max_lexical)
                + 0.25 * dense_score
                + 0.15 * coverage
                + 0.10 * max(title_coverage, 1.0 if phrase else 0.0)
                + 0.05 * (1.0 if (type_match or exact_topic) else 0.0)
            )
            confidence = max(lexical_confidence.get(key, 0.0), dense_score)
            if document.metadata["kind"] == "policy":
                # One generic word ("gift" in Gift Cards) must not turn into an
                # answer to an unrelated policy question ("gift wrapping").
                accepted = exact_topic or title_coverage >= 0.75 or coverage >= 0.60 or (
                    dense_score >= self.dense_min_similarity and coverage >= 0.34
                ) or dense_score >= 0.55
            else:
                # Lexical products need title/type/attribute evidence. A single
                # incidental description word must not match an unrelated query
                # such as "car loan" -> "Car vent" phone holder. Attribute-only
                # requests are already narrowed by SQL, so the filter is evidence.
                accepted = filter_only or (
                    exact_topic or phrase or type_match or title_coverage >= 0.5
                    or coverage >= 0.60 or dense_score >= self.dense_min_similarity
                )
            if not accepted:
                continue
            candidates.append({
                "document": document,
                "relevance": relevance,
                "confidence": confidence,
                "lexical_score": lexical_score,
                "dense_score": dense_score,
                "coverage": coverage,
                "retrieval": "hybrid" if key in lexical_scores and key in dense_scores else "dense" if key in dense_scores else "lexical",
            })

        candidates.sort(key=lambda item: (item["relevance"], item["confidence"], item["lexical_score"]), reverse=True)
        output = []
        title_counts: Counter[str] = Counter()
        for candidate in candidates:
            document = candidate["document"]
            title_key = document.metadata["title"]
            if document.metadata["kind"] == "policy":
                if title_counts[title_key] >= 2:
                    continue
                title_counts[title_key] += 1
            output.append({
                "id": document.metadata["id"],
                "kind": document.metadata["kind"],
                "title": document.metadata["title"],
                "content": document.page_content,
                "score": round(candidate["relevance"], 5),
                "confidence": round(candidate["confidence"], 3),
                "lexical_score": round(candidate["lexical_score"], 5),
                "dense_score": round(candidate["dense_score"], 5),
                "coverage": round(candidate["coverage"], 3),
                "data": document.metadata.get("data"),
                "version": document.metadata.get("version"),
                "source_type": document.metadata.get("source_type", document.metadata["kind"]),
                "retrieval": candidate["retrieval"],
            })
            if len(output) >= limit:
                break
        return output


retriever = HybridRetriever()
