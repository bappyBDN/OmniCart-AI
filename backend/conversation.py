"""Bounded conversational intent helpers; no model calls or invented business facts."""
import re
import unicodedata
from decimal import Decimal, InvalidOperation

from backend.language import normalize_query


def smalltalk_reply(query, locale="en"):
    """Only social turns: mixed shopping/support requests must still be routed."""
    text = unicodedata.normalize("NFKC", query).casefold().strip(" \t\r\n.!?।,")
    bangla = locale.startswith("bn")
    greeting = r"(?:hi|hello|hey|good morning|good afternoon|good evening|হাই|হ্যালো|সালাম|আসসালামু আলাইকুম|assalamualaikum)"
    addressee = r"(?:[,\s]+(?:ai|bot|there|omnicart|friend|assistant))?"
    wellbeing = r"(?:how are you(?: doing)?|how's it going|how is it going|কেমন আছ(?:েন|ো)?|কেমন আছেন)"
    salam = r"(?:assalamu?\s*alaikum|asalamu?\s*alaikum|assalamualaikum|salam|সালাম|আসসালামু?\s*আলাইকুম)"
    honorific = r"(?:[,\s]+(?:vai|bhai|apu|ভাই|ভাইয়া|আপু))?"
    match = (re.fullmatch(greeting + addressee + honorific + r"(?:[,.!?\s]+" + wellbeing + r")?", text)
             or re.fullmatch(salam + honorific + r"(?:[,.!?\s]+" + wellbeing + r")?", text))
    if match:
        if re.search(r"সালাম|আসসালাম|salam|alaikum", text):
            # Answer a salam with a salam, in the script the customer used.
            bangla = bangla or bool(re.search(r"[\u0980-\u09ff]", text))
            opener = "ওয়ালাইকুম আসসালাম! 😊" if bangla else "Walaikum assalam! 😊"
        else:
            opener = "হ্যালো! 😊" if bangla else "Hi there! 😊"
        if re.search(wellbeing, text):
            opener += " আলহামদুলিল্লাহ, ভালো আছি।" if bangla else " I'm doing well, thank you."
        return opener + (" বলুন, আজ কী খুঁজছেন? আমি সাহায্য করছি।" if bangla else " What are you looking for today?")
    if re.fullmatch(wellbeing + honorific, text):
        return ("আলহামদুলিল্লাহ, ভালো আছি! আপনি কেমন আছেন? বলুন, আজ কী খুঁজছেন? 😊" if bangla else
                "I'm doing well, thanks for asking! How can I help you today? 😊")
    if re.fullmatch(r"(?:(?:ok|okay|accha|acha|thik ache|আচ্ছা|ঠিক আছে|ওকে)[,\s]+)?"
                    r"(?:thanks|thank you|thank you so much|thanks a lot|tnx|thx|ধন্যবাদ|অনেক ধন্যবাদ|"
                    r"dhonnobad|dhanyabad|onek dhonnobad)(?:\s+(?:ai|bot|omnicart|vai|bhai|apu|ভাই|আপু))?", text):
        return ("আপনাকেও ধন্যবাদ! 😊 আর কিছু লাগলে যেকোনো সময় জানাবেন।" if bangla else
                "You're most welcome! 😊 Just message me anytime you need anything else.")
    return None


def recent_discussed_sources(history, sources):
    """Disambiguate retrieval noise using the most recent actual assistant mention."""
    choices = product_choices(sources)
    for row in reversed(history or []):
        if row.sender != "ai":
            continue
        text = row.message_text or ""
        cited = set(re.findall(r"\[product:([^\]\s]+)\]", text))
        matches = [s for s in choices if s["data"]["product_id"] in cited]
        if not matches:
            matches = [s for s in choices if re.search(
                rf"(?<!\w){re.escape(s['title'].casefold())}(?!\w)", text.casefold())]
        if matches:
            return matches
    return choices


def rewrite_product_query(query, focus_product_id, sources, history):
    """A deterministic, auditable query rewriter; no extra LLM call or guessed SKU."""
    if not focus_product_id:
        return query
    choices = recent_discussed_sources(history, sources)
    product = next((s for s in choices if s["data"]["product_id"] == focus_product_id), None)
    name = product["title"] if product else ""
    return f"{query}\nDiscussed product: {name} ({focus_product_id})"


def implicit_product_followup(query):
    """Attribute-only turns need context; 'picture of running shoes' is discovery."""
    text = normalize_query(query).original.casefold()
    words = re.findall(r"[a-z]+", text)
    subject = re.search(r"\b(?:pictures?|images?|photos?|sizes?|stock)\b", text)
    filler = set("give send show me us a an the its it this that one product item please picture pictures photo photos image images what which sizes size is in stock available now currently do does you have can could would i see of for s".split())
    return bool(subject and words and all(word in filler for word in words) and not re.search(r"\d|sku_", text))


def currency_question(query):
    text = normalize_query(query).text + " " + query.casefold()
    # An explicit exchange rate ("1 USD = 120 BDT") is a currency statement.
    if re.search(r"(?:=|\busd\b|\bdollars?\b|\bডলার)", text):
        return True
    # A numeric budget filter ("under BDT 1400", "৫০০ টাকার মধ্যে") is browsing,
    # not a conversion request. Treating it as a conversion made the assistant
    # ask "which product?" instead of listing matching items.
    if re.search(
        r"(?:under|below|less\s+than|within|max(?:imum)?|budget|up\s+to|মধ্যে|নিচে|কম)\s*[$৳]?\s*[\d,]+"
        r"|\b(?:bdt|tk|taka|৳)\s*[\d,]+"
        r"|[\d,]+(?:\.\d+)?\s*(?:bdt|tk|taka|৳|টাকা)\b",
        text,
    ):
        return False
    return bool(re.search(
        r"\b(?:bdt|tk|taka|bangladeshi|bangladesh\s+currency|exchange\s+rate)\b"
        r"|বাংলাদেশি|বাংলাদেশী|টাকায়|টাকায়|টাকাতে|বিনিময়\s*হার",
        text,
    ))


def supplied_exchange_rate(query):
    """Only accept an explicitly stated USD→BDT rate, not an unlabelled number."""
    text = unicodedata.normalize("NFKC", query).casefold().translate(str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")).replace(",", "")
    match = re.search(
        r"(?:\b1\s*(?:usd|us\s*dollars?|dollars?)|১\s*ডলার|1\s*ডলার)\s*"
        r"(?:=|:|is|equals?|equal\s+to|মানে|সমান|হলে|ধরে)?\s*"
        r"(\d+(?:\.\d+)?)\s*(?:bdt\b|tk\b|taka\b|টাকা)", text,
    )
    if not match:
        return None
    try:
        rate = Decimal(match.group(1))
        return rate if Decimal("0") < rate <= Decimal("10000") else None
    except InvalidOperation:
        return None


def purpose_question(query):
    text = normalize_query(query).text
    return bool(re.search(
        r"\bwhy\b|\bwhat\b.{0,30}\b(?:used\s+for|benefits?|purpose)\b|"
        r"\b(?:benefits?|dosage|consume|safe\s+for|suitable\s+for|should\s+i\s+(?:take|eat|use))\b|"
        r"কেন|কী\s*কাজ|কি\s*কাজ|উপকার|খাব|খেতে|সেবন|ডোজ|আমার\s*জন্য", text))


def purchase_request(query):
    text = normalize_query(query).text
    # "don't order", "অর্ডার করবেন না", "order korben na" are refusals, not intents.
    if purpose_question(query) or re.search(
        r"\b(?:don't|do\s+not|not\s+ready|cancel\w*|cancle\w*|cansel\w*|batil|refund|return|exchange|track|status|on the way)\b|"
        r"\bhow\s+(?:do|can|to)\b|\b(?:which|kon)\s+size\b|\bsize\s+(?:kon|ki)\b|কোন\s*সাইজ|বাতিল|রিফান্ড|ফেরত|কিনব\s*না|নেব\s*না|চাই\s*না|"
        r"অর্ডার\s*\S*\s*না|order\s+(?:kor|korbo|korben|koro|dibo|diben|di|de|deo|na)\w*\s+na\b", text):
        return False
    return bool(re.search(
        r"\b(?:buy|purchase|order|take)\b|কিনতে|কিনব|নেব|নিব|অর্ডার\s*(?:কর|দে|দি|চাই)", text)
        # "nite chai" (want to take) — but not "check kore nite parbo?" (may I check?)
        or re.search(r"\b(?:nite|kinte|nete)\s+(?:chai|chay|chacchi|icche)\b|নিতে\s*চাই", query.casefold())
        # "eta lagbe", "2 ta lagbe", "L size ta lagbe" — but not "ki lagbe?" / "koto din lagbe?"
        or (re.search(r"\blagbe\b|লাগবে", query.casefold()) and "?" not in query and len(query.split()) <= 6
            and not re.search(r"\blagbe\s+na\b|লাগবে\s*না", query.casefold())
            and not re.search(r"\b(?:ki|kি|koto|kotodin|koydin|din|somoy|charge|taka)\b|কী|কি|কত|দিন|সময়|চার্জ", query.casefold())))


def referential_question(query):
    text = normalize_query(query).text
    return bool(re.search(
        r"\b(?:it|this|that|its|they|them|their|these|those|one|colors?|colours?|sizes?|price|cost|stock|"
        r"available|availability|details|more|images?|photos?|pictures?)\b|"
        r"এটা|এটি|এটার|এটির|ওটা|ওটির|সেটা|রঙ|সাইজ|দাম|স্টক|বিস্তারিত|ছবি|একই", text)
        or currency_question(query) or purpose_question(query))


def selection_question(query):
    """"Which of those two is teal?" asks about products already on the table.

    Such a turn is answered from the previous choices; it is never a fresh
    catalogue search and never a "which product do you mean?" clarification.
    """
    text = normalize_query(query).text
    return bool(re.search(
        r"\bwhich(?:'s|\s+is|\s+of)?\s+(?:those|these|them|the|one|ones)\b"
        r"|\bwhich (?:one|two|three|is|are)\b|\bwho(?:'s|\s+is)\s+(?:the|that)\b"
        r"|কোনটা|কোনটি|কোন একটা|কোনটাই|কোন দুটো|কোন একটি|কোনটার", text))


def alternative_request(query):
    text = normalize_query(query).text
    # Another attribute of the SAME product is not a request for another product.
    if re.search(r"\b(?:different|other|another)\s+(?:colou?rs?|sizes?|flavou?rs?)\b|অন্য\s*(?:রঙ|সাইজ|ফ্লেভার)", text):
        return False
    return bool(re.search(r"\b(?:alternatives?|similar|instead|other|else|compare|versus|vs)\b|বিকল্প|অন্য|তুলনা|পার্থক্য", text))


def product_choices(sources):
    result, seen = [], set()
    for source in sources or []:
        product_id = source.get("data", {}).get("product_id") if source.get("kind") == "product" else None
        if product_id and product_id not in seen:
            result.append(source)
            seen.add(product_id)
    return result


def selected_choice(query, sources):
    """Resolve an explicit name, SKU or ordinal; a bare 'this' never picks top-1."""
    choices = product_choices(sources)
    text = normalize_query(query).text
    explicit_ids = set(re.findall(r"\bsku_\d+\b", text))
    if explicit_ids:
        matches = [s for s in choices if s["data"]["product_id"].casefold() in explicit_ids]
    else:
        matches = [s for s in choices if re.search(rf"(?<!\w){re.escape(s['title'].casefold())}(?!\w)", text)]
    if len(matches) == 1:
        return matches[0]["data"]["product_id"]
    for index, pattern in enumerate((r"\bfirst\s+(?:one|product|item)\b|প্রথমটি|প্রথমটা", r"\bsecond\s+(?:one|product|item)\b|দ্বিতীয়টি|দ্বিতীয়টি|দ্বিতীয়টা")):
        if re.search(pattern, text) and index < len(choices):
            return choices[index]["data"]["product_id"]
    return None


def named_quantity(query):
    """Explicit purchase units, excluding weights, prices, dates and product sizes."""
    text = normalize_query(query).text
    match = re.search(r"(?<![\d.\-])([1-9]\d{0,2})\s*(?:packs?|packets?|pcs?|pieces?|units?|টি|টা|প্যাকেট)(?!\w)", text)
    if not match:
        # Banglish counters ("5 ta", "2 ti") are dropped by normalisation: read the raw text.
        raw = query.casefold()
        match = re.search(r"(?<![\d.\-])([1-9]\d{0,2})\s*(?:ta|ti|pis|piece)\b", raw)
        if match and re.search(r"(?:size|সাইজ|number|no)\s*$", raw[:match.start()]):
            match = None  # "size 38 ta" is a size, not a quantity
    if not match:
        match = re.search(r"\b(?:buy|order|purchase|take)\s+([1-9]\d{0,2})(?![\d.])\b", text)
    return int(match.group(1)) if match else None


def stated_name(query):
    match = re.fullmatch(r"\s*(?:my\s+name\s+is|name\s*[:=]|আমার\s*নাম|নাম\s*[:=])\s+([^\n]{2,120}?)\s*[.!।]?\s*", query, re.I)
    return match.group(1).strip() if match else None
