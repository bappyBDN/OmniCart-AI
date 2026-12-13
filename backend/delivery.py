"""Delivery charge for an order, read from the shop's own shipping policy.

The amounts are never hard-coded: "Inside Dhaka delivery charge is ৳70 ... Outside Dhaka
charge is ৳130 ... Free shipping is available for orders over ৳60,000." is parsed from the
policy text, so changing the policy in the admin panel changes checkout totals too.
If the policy has no readable amounts, quote() returns None and the order summary says
the team will confirm the charge (never a guessed number).
"""
import re
import time

_cache: dict[str, tuple[float, dict]] = {}

AMOUNT = r"(?:৳|tk\.?|bdt|taka)\s?([\d,]+(?:\.\d+)?)|([\d,]+(?:\.\d+)?)\s?(?:৳|tk|bdt|taka|টাকা)"
INSIDE = re.compile(r"inside (?:dhaka|the city|city)[^.]*?(?:" + AMOUNT + ")", re.I)
OUTSIDE = re.compile(r"outside (?:dhaka|the city|city)[^.]*?(?:" + AMOUNT + ")", re.I)
FREE = re.compile(r"free (?:shipping|delivery)[^.]*?(?:over|above|from)\s*(?:" + AMOUNT + ")", re.I)

# Dhaka city areas. Districts around Dhaka (Gazipur, Savar, Narayanganj...) count as outside.
DHAKA_AREAS = (
    "dhaka", "ঢাকা", "mirpur", "মিরপুর", "dhanmondi", "ধানমন্ডি", "gulshan", "গুলশান", "banani", "বনানী",
    "uttara", "উত্তরা", "mohammadpur", "মোহাম্মদপুর", "badda", "বাড্ডা", "bashundhara", "বসুন্ধরা",
    "motijheel", "মতিঝিল", "farmgate", "ফার্মগেট", "tejgaon", "তেজগাঁও", "khilgaon", "খিলগাঁও",
    "rampura", "রামপুরা", "jatrabari", "যাত্রাবাড়ী", "wari", "ওয়ারী", "lalbagh", "লালবাগ", "mohakhali",
    "মহাখালী", "shyamoli", "শ্যামলী", "kafrul", "কাফরুল", "cantonment", "ক্যান্টনমেন্ট", "malibagh",
    "মালিবাগ", "moghbazar", "মগবাজার", "shantinagar", "শান্তিনগর", "paltan", "পল্টন", "azimpur", "আজিমপুর",
    "keraniganj", "কেরানীগঞ্জ")
OUTSIDE_PLACES = (
    "gazipur", "গাজীপুর", "savar", "সাভার", "narayanganj", "নারায়ণগঞ্জ", "tongi", "টঙ্গী", "ashulia", "আশুলিয়া",
    "chattogram", "chittagong", "চট্টগ্রাম", "sylhet", "সিলেট", "rajshahi", "রাজশাহী", "khulna", "খুলনা",
    "barishal", "barisal", "বরিশাল", "rangpur", "রংপুর", "mymensingh", "ময়মনসিংহ", "cumilla", "comilla", "কুমিল্লা",
    "bogura", "bogra", "বগুড়া", "jessore", "jashore", "যশোর", "noakhali", "নোয়াখালী", "feni", "ফেনী")


def _number(match):
    value = next((g for g in match.groups() if g), None)
    return float(value.replace(",", "")) if value else None


def parse(policy_texts):
    """{"inside": 70.0, "outside": 130.0, "free_over": 60000.0} from policy texts (missing keys = unknown)."""
    found = {}
    for text in policy_texts:
        for key, pattern in (("inside", INSIDE), ("outside", OUTSIDE), ("free_over", FREE)):
            match = pattern.search(text or "")
            if match and key not in found:
                found[key] = _number(match)
    return {k: v for k, v in found.items() if v is not None}


def charges(shop_id):
    cached = _cache.get(shop_id)
    if cached and time.monotonic() - cached[0] < 300:
        return cached[1]
    from backend.database import transaction
    from models import Policy
    try:
        with transaction() as db:
            texts = [row.policy_text for row in db.query(Policy).filter_by(shop_id=shop_id)
                     if re.search(r"delivery|shipping", row.policy_text or "", re.I)]
    except Exception:
        texts = []
    result = parse(texts)
    _cache[shop_id] = (time.monotonic(), result)
    return result


def invalidate(shop_id=None):
    _cache.clear() if shop_id is None else _cache.pop(shop_id, None)


def zone(address):
    """"inside" (Dhaka city), "outside", or None when the address does not say."""
    text = (address or "").casefold()

    def has(words):
        return any(re.search(rf"(?<![a-zঀ-৿]){re.escape(w)}(?![a-zঀ-৿])", text) for w in words)

    if has(OUTSIDE_PLACES):
        return "outside"
    if has(DHAKA_AREAS):
        return "inside"
    return "outside" if re.search(r"\b(?:district|zila|jela|upazila)\b|জেলা|উপজেলা", text) else None


def quote(shop_id, address, subtotal):
    """{"zone", "charge", "free", "total"} for this address, or None if it cannot be priced."""
    rates = charges(shop_id)
    where = zone(address)
    if not where or where not in rates:
        return None
    free = bool(rates.get("free_over") and subtotal >= rates["free_over"])
    charge = 0.0 if free else rates[where]
    return {"zone": where, "charge": charge, "free": free, "total": round(subtotal + charge, 2)}
