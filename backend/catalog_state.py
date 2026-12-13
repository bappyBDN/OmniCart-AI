"""Publication and commercial-fact invariants shared by catalog consumers."""
import re

from sqlalchemy import select

from backend.records import CatalogEntry
from models import Product

CURRENCY_SYMBOLS = {"USD": "$", "BDT": "৳", "EUR": "€", "GBP": "£"}


# Sentences written for the merchant by the photo-captioning step ("Blue color does not
# establish that the fabric is denim", "নীল রং দেখেই কাপড় ডেনিম বলা যায় না") — never for customers.
_DISCLAIMER = re.compile(
    r"does not (?:establish|prove|imply)|doesn't (?:establish|prove|imply)|cannot be (?:established|confirmed|determined)|"
    r"(?:is|are) not (?:established|confirmed|verified|known)|not (?:a )?confirmed|not verified|unverified|unknown|"
    r"needs? (?:merchant )?confirmation|do not assume|image observation|from the photo|"
    r"বলা যায় না|নিশ্চিত (?:নয়|না)|নিশ্চিত করা যায় না|নিশ্চয়তা নয়|যাচাই করা হয়নি|"
    r"bola jay na|nishchit (?:noy|na)|nishchoyota noy|jachai kora hoyni", re.I)


def customer_text(text):
    """Product text with internal caption disclaimers removed (sentence by sentence)."""
    if not text:
        return text
    lines = []
    for line in str(text).split("\n"):
        sentences = re.split(r"(?<=[.।!?])\s+", line)
        kept = " ".join(s for s in sentences if s and not _DISCLAIMER.search(s)).strip()
        if kept:
            lines.append(kept)
    return "\n".join(lines)


def localized_description(text, bangla=False):
    """Photo products keep English, Bangla and Banglish lines together: show one."""
    lines = [line.strip() for line in str(text or "").split("\n") if line.strip()]
    if len(lines) < 2:
        return lines[0] if lines else ""
    if bangla:
        return next((line for line in lines if re.search(r"[\u0980-\u09ff]", line)), lines[0])
    return next((line for line in lines if not re.search(r"[\u0980-\u09ff]", line)), lines[0])


def amount(value):
    """2200 -> "2,200"; 19.99 -> "19.99" (taka prices are usually whole)."""
    value = float(value)
    return f"{value:,.0f}" if abs(value - round(value)) < 0.005 else f"{value:,.2f}"


def money_text(value, currency="BDT"):
    """Compact price string with the right symbol; never formats None as zero."""
    if value is None:
        return "price needs confirmation"
    symbol = CURRENCY_SYMBOLS.get(currency or "BDT")
    if symbol:
        return f"{symbol}{amount(value)}"
    return f"{amount(value)} {currency}"


def active_product():
    """NOT EXISTS filter: active unless an explicit inactive catalog entry exists.

    `correlate_except` pins CatalogEntry inside the subquery's own FROM even when
    the enclosing query also joins CatalogEntry, so correlation never collapses.
    """
    sub = select(CatalogEntry.product_id).where(
        CatalogEntry.product_id == Product.product_id,
        CatalogEntry.shop_id == Product.shop_id,
        CatalogEntry.active.is_(False),
    ).correlate_except(CatalogEntry)
    return ~sub.exists()


def orderable(data):
    return (data.get("active", True) and data.get("effective_price") is not None
            and data.get("currency") is not None and data.get("stock_count") is not None)


def commercial_text(data):
    price, currency = data.get("effective_price"), data.get("currency")
    pricing = f"{price:.2f} {currency}" if price is not None and currency else "Price/currency needs confirmation"
    stock = data.get("stock_count")
    inventory = f"{stock} in stock" if stock is not None else "Stock needs confirmation"
    return f"{pricing}; {inventory}"
