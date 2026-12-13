"""Gatekeeper & intent classifier: the first routing decision for every message."""
import pytest

from backend import agent, gatekeeper
from backend.gatekeeper import GREETING, HANDOFF, OUT_OF_SCOPE, PRODUCT, classify

SHOP = "Deshi Bazar"
CATALOGUE = frozenset({"jacket", "hoodie", "shirt", "wallet"})


def gate(text, recent=(), image=False, model=None):
    return classify(text, recent, image, "en", SHOP, model_factory=model, catalogue_terms=CATALOGUE)


@pytest.mark.parametrize("text", ["আসসালামু আলাইকুম", "Hi", "👍", "ok", "thik ache vai", "Dhonnobad",
                                  "Tumi ki robot naki manush?"])
def test_greetings_and_closings_get_a_direct_reply(text):
    result = gate(text)
    assert result["intent"] == GREETING and result["direct_reply"] and not result["trigger_human_loop"]


def test_bot_check_is_answered_honestly():
    reply = gate("Kemon achen? Bhat khaichen? Tumi ki robot naki manush?")["direct_reply"]
    assert "AI অ্যাসিস্ট্যান্ট" in reply and SHOP in reply


@pytest.mark.parametrize("text", ["vai t-shirt er dam koto?", "pp?", "Dhakar baire delivery charge koto?",
                                  "I need a hoodie", "koyta baje delivery dibe?", "track ORD-1001", "what do you sell"])
def test_shopping_questions_go_to_the_main_agent(text):
    result = gate(text)
    assert result["intent"] == PRODUCT and result["direct_reply"] is None


def test_catalogue_word_plus_off_topic_word_is_left_to_the_model():
    assert gatekeeper.rules("winter jacket for cold weather?", catalogue_terms=CATALOGUE) is None
    assert gatekeeper.rules("write python code", catalogue_terms=frozenset({"code"})) is None
    assert gate("winter jacket for cold weather?")["intent"] == PRODUCT  # no model: main agent answers


def test_photo_is_always_a_product_query():
    assert gate("ajker abhawa kemon?", image=True)["intent"] == PRODUCT


def test_short_answer_to_the_bots_question_is_not_a_closing():
    assert gate("ji", recent=[{"role": "ai", "text": "অর্ডার প্রস্তুত করব?"}])["intent"] == PRODUCT
    # A full sentence after the bot's friendly question is still classified on its own.
    asked = [{"role": "ai", "text": "হা হা, এই বিষয়ে আমি এক্সপার্ট নই 😅 কী দেখতে চান?"}]
    assert gate("write python code for me", recent=asked)["intent"] == OUT_OF_SCOPE


@pytest.mark.parametrize("text", ["ajker abhawa kemon?", "ajker khelay ke jitbe?", "write python code for me",
                                  "Who is the prime minister?", "tell me a joke"])
def test_off_topic_is_redirected_politely(text):
    result = gate(text)
    assert result["intent"] == OUT_OF_SCOPE and SHOP in result["direct_reply"]


@pytest.mark.parametrize("text, trigger", [
    ("manusher sathe kotha bolbo", "customer_request"), ("admin k den", "customer_request"),
    ("call me please", "customer_request"), ("parcel ekhono pai nai", "delivery_issue"),
    ("৩ দিন হয়ে গেল অর্ডার আসে নাই", "delivery_issue"), ("bhul product pathiyechen", "after_sales_request"),
    ("faltu service apnader", "customer_distress"), ("paikari dam koto?", "complex_request"),
])
def test_handoffs_alert_the_admin_with_a_reason(text, trigger):
    result = gate(text)
    assert result["intent"] == HANDOFF and result["trigger_human_loop"] and result["trigger"] == trigger
    assert result["admin_alert_reason"] and result["direct_reply"] is None


class FakeModel:
    def __init__(self, decision):
        self.decision = decision

    def __call__(self, schema):
        return self

    def invoke(self, messages):
        assert "Deshi Bazar" in messages[0].content and "Baki deya jabe?" in messages[0].content
        return gatekeeper.GateDecision(**self.decision)


def test_unclear_messages_use_the_prompt_and_strict_json():
    model = FakeModel({"intent": "HUMAN_HANDOFF", "trigger_human_loop": True,
                       "admin_alert_reason": "Wants to buy on credit (negotiation)", "direct_reply": "x"})
    result = gate("Baki deya jabe?", model=model)
    assert result == {"intent": HANDOFF, "trigger_human_loop": True, "direct_reply": None, "source": "model",
                      "admin_alert_reason": "Wants to buy on credit (negotiation)", "trigger": "complex_request"}


def test_model_reply_must_be_safe_and_in_the_customers_script():
    model = FakeModel({"intent": "OUT_OF_SCOPE", "direct_reply": "Sorry, only shopping help here. Our shirts cost 500 tk!"})
    reply = gate("Baki deya jabe?", model=model)["direct_reply"]
    assert "500" not in reply and "এক্সপার্ট নই" in reply  # template: no prices, Bangla for a Banglish customer


def test_model_failure_falls_back_to_the_main_agent():
    def broken(schema):
        raise RuntimeError("provider down")
    assert gate("Baki deya jabe?", model=broken) == {
        "intent": PRODUCT, "trigger_human_loop": False, "admin_alert_reason": None, "direct_reply": None,
        "source": "fallback", "trigger": None}


def test_agent_uses_gatekeeper_replies_and_handoffs(store, monkeypatch):
    monkeypatch.setattr(agent, "chat_model", lambda **kw: (_ for _ in ()).throw(AssertionError("no model needed")))
    greeting = agent.run_agent(store["customer_id"], "shop_01", "👍", [])
    assert greeting["answer"].startswith("😊") and not greeting["handoff"]
    off_topic = agent.run_agent(store["customer_id"], "shop_01", "ajker abhawa kemon?", [])
    assert "এক্সপার্ট নই" in off_topic["answer"] and not off_topic["sources"]
    handoff = agent.run_agent(store["customer_id"], "shop_01", "admin k den", [])
    assert handoff["handoff"] and handoff["route"] == "human"
    assert any(t["node"] == "gatekeeper" and "HUMAN_HANDOFF" in t["detail"] for t in handoff["trace"])
