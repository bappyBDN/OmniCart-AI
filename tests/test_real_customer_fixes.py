"""Failures seen in real customer chats: each one is locked in here."""
from uuid import uuid4

import pytest

from backend import agent, delivery
from backend.catalog import is_catalog_browse_question
from backend.catalog_state import customer_text, localized_description, money_text
from backend.context_engine import customer_details
from backend.conversation import purchase_request
from backend.language import normalize_query
from backend.order_tracking import is_cancel_request, is_tracking_request

POLICY = ("Inside Dhaka delivery charge is ৳70 and takes 1-2 days. Outside Dhaka charge is ৳130 and takes "
          "3-5 days. Free shipping is available for orders over ৳60,000.")


@pytest.mark.parametrize("text", ["Ki ki product achee?", "kon kon product ache", "show me what you have",
                                  "what do you sell", "Can I see your catalogue?"])
def test_general_catalogue_questions_browse(text):
    assert is_catalog_browse_question(text)


def test_delivery_time_without_the_word_delivery_is_a_policy_question():
    assert "delivery" in normalize_query("Any product koy din er modde hate paya jabe").text


@pytest.mark.parametrize("text", ["Ami order ta cancle korte chi", "ORD-1019 cancle korte chi", "অর্ডারটা বাতিল করুন"])
def test_cancel_requests_are_not_new_orders_or_names(text):
    assert is_cancel_request(text) and not purchase_request(text) and not is_tracking_request(text)
    assert customer_details(text) == {}


def test_cancel_policy_questions_are_not_cancellations():
    assert not is_cancel_request("order cancel korar niyom ki?")


@pytest.mark.parametrize("text, tracking", [
    ("Amar koyta oder on the way te ache?", True), ("amar orderta kobe pabo", True), ("parcel kothay ache", True),
    ("koyta order dite parbo?", False), ("amar order korte chai", False)])
def test_tracking_phrases(text, tracking):
    assert is_tracking_request(text) is tracking


def test_delivery_charge_is_read_from_the_policy_and_the_address():
    assert delivery.parse([POLICY]) == {"inside": 70.0, "outside": 130.0, "free_over": 60000.0}
    assert delivery.zone("Q2, road, md, dhaka") == "inside"
    assert delivery.zone("House 5, Mirpur 10") == "inside"
    assert delivery.zone("Holding 12, Gazipur Sadar, Dhaka") == "outside"  # district outside the city
    assert delivery.zone("Agrabad, Chattogram") == "outside"
    assert delivery.zone("House 5") is None  # unknown: the team confirms, never a guess


def test_delivery_quote(monkeypatch):
    monkeypatch.setattr(delivery, "charges", lambda shop_id: delivery.parse([POLICY]))
    assert delivery.quote("s", "Mirpur, Dhaka", 6600) == {"zone": "inside", "charge": 70.0, "free": False, "total": 6670.0}
    assert delivery.quote("s", "Sylhet", 2200)["total"] == 2330.0
    assert delivery.quote("s", "Dhaka", 70000)["free"] is True
    assert delivery.quote("s", "House 5", 2200) is None


def test_caption_disclaimers_and_languages_are_cleaned():
    raw = ("Muted denim-blue colored shirt with a collar. Blue color does not establish that the fabric is denim.\n"
           "মিউটেড ডেনিম-নীল রঙের শার্ট। নীল রং দেখেই কাপড় ডেনিম বলা যায় না।")
    clean = customer_text(raw)
    assert "does not establish" not in clean and "বলা যায় না" not in clean
    assert localized_description(clean, bangla=True) == "মিউটেড ডেনিম-নীল রঙের শার্ট।"
    assert localized_description(clean) == "Muted denim-blue colored shirt with a collar."


def test_taka_amounts_have_no_needless_decimals():
    assert money_text(2200.0) == "৳2,200" and money_text(19.99) == "৳19.99"


def test_banglish_bargaining_is_detected_as_bangla():
    for text in ("Mani fixed price?", "2 ta nile koto tk rakben"):
        assert normalize_query(text).locale == "bn-Latn"


def test_web_customer_can_track_and_cancel_their_order(client, headers, store, monkeypatch):
    from backend.database import transaction
    from models import Order, Product
    monkeypatch.setattr(agent, "chat_model", lambda **kw: (_ for _ in ()).throw(RuntimeError("offline")))

    def send(text):
        response = client.post("/api/chat", headers=headers, json={"message": text, "request_id": str(uuid4())})
        assert response.status_code == 200, response.text
        return response.json()

    with transaction() as db:
        start = db.get(Product, ("shop_01", "SKU_101")).stock_count
    for text in ("Premium Cotton T-Shirt order korte chai", "M", "Black", "2 ta", "Rahim Uddin", "01712345678",
                 "House 5, Road 2, Mirpur, Dhaka"):
        summary = send(text)
    assert "কনফার্ম" in summary["answer"]
    assert "ORD-1001" in send("ji confirm korun")["answer"]
    assert "ORD-1001" in send("Amar koyta oder on the way te ache?")["answer"]
    cancelled = send("Ami order ta cancle korte chi")
    assert "ORD-1001" in cancelled["answer"] and "বাতিল" in cancelled["answer"]
    with transaction() as db:
        assert db.get(Product, ("shop_01", "SKU_101")).stock_count == start  # stock restored
        assert db.query(Order).one().status == "Cancelled"
    assert "আগেই বাতিল" in send("ORD-1001 cancel korte chai")["answer"]
    assert "পাচ্ছি না" in send("ORD-1019 cancle korte chi")["answer"]  # not this customer's order
