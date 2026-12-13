"""Context resolution & session state: "1st ta", "black color ta", "etar dam koto?"."""
from uuid import uuid4

import pytest

from backend import agent, context_engine
from backend.context_engine import customer_details, observe, only_customer_details, resolve

PRODUCTS = {
    "SKU_101": {"name": "Premium Cotton T-Shirt", "sizes": ["M", "L", "XL"], "colors": ["Black", "Navy Blue"], "category": "Apparel"},
    "SKU_116": {"name": "Hoodie", "sizes": ["S", "M", "L", "XL"], "colors": ["Grey", "Black"], "category": "Apparel"},
    "SKU_103": {"name": "Leather Wallet", "sizes": [], "colors": ["Brown"], "category": "Accessories"},
}


def listed(*codes):
    """The state after the bot showed these products as a list, in this order."""
    answer = "\n".join(f"- {PRODUCTS[c]['name']}" for c in codes)
    sources = [{"kind": "product", "data": {"product_id": c, "name": PRODUCTS[c]["name"]}} for c in reversed(codes)]
    return observe({}, {"answer": answer, "sources": sources}, PRODUCTS)


def run(text, state, named=None, model=None):
    return resolve(text, state, recent=[], named=named, products=PRODUCTS, model_factory=model)


def test_output_has_the_shops_json_shape():
    result = run("1st ta dam koto?", listed("SKU_101", "SKU_116"))
    assert {"rewritten_query", "search_target", "needs_clarification", "clarification_question",
            "updated_session_state"} <= set(result)
    state = result["updated_session_state"]
    assert set(state) == {"active_product", "recently_viewed_products", "customer_info", "order_intent"}
    assert set(state["active_product"]) == {"product_code", "product_name", "selected_size", "selected_color", "quantity"}


def test_list_order_is_the_order_the_customer_read():
    state = listed("SKU_101", "SKU_116", "SKU_103")
    assert [p["product_code"] for p in state["recently_viewed_products"]] == ["SKU_101", "SKU_116", "SKU_103"]


@pytest.mark.parametrize("text, code", [
    ("1st ta dam koto?", "SKU_101"), ("prothomta", "SKU_101"), ("2nd tar ki ki color ache?", "SKU_116"),
    ("ditiyo ta", "SKU_116"), ("last er ta?", "SKU_103"), ("শেষেরটা দেখান", "SKU_103"),
])
def test_ordinals_pick_from_the_list(text, code):
    result = run(text, listed("SKU_101", "SKU_116", "SKU_103"))
    assert result["product_code"] == code and result["reference"] == "ordinal"
    assert code in result["rewritten_query"]  # product code always injected


def test_ordinal_beyond_the_list_asks_instead_of_guessing():
    result = run("5th ta dekhan", listed("SKU_101", "SKU_116"))
    assert result["product_code"] is None and result["needs_clarification"]
    assert "2" in result["clarification_question"]


def test_attribute_reference_picks_the_matching_product():
    result = run("wallet ta nibo", listed("SKU_101", "SKU_116", "SKU_103"))
    assert result["product_code"] == "SKU_103" and result["updated_session_state"]["order_intent"] == "READY_TO_ORDER"
    brown = run("brown ta koto?", listed("SKU_101", "SKU_103"))
    assert brown["product_code"] == "SKU_103"


def test_ambiguous_colour_asks_which_one():
    result = run("kalo ta koto?", listed("SKU_101", "SKU_116"))  # both come in black
    assert result["product_code"] is None and result["needs_clarification"]
    assert "Premium Cotton T-Shirt" in result["clarification_question"] and "Hoodie" in result["clarification_question"]


def test_colour_reference_stays_on_the_active_product_and_records_the_choice():
    state = run("2nd ta", listed("SKU_101", "SKU_116"))["updated_session_state"]
    result = run("black color ta dam koto?", state)
    assert result["product_code"] == "SKU_116"
    assert result["updated_session_state"]["active_product"]["selected_color"] == "Black"
    assert result["rewritten_query"].startswith("Hoodie (SKU_116) Black") and "price" in result["rewritten_query"]


def test_pronouns_and_bare_questions_use_the_active_product():
    state = run("Hoodie", listed("SKU_101"), named=["SKU_116"])["updated_session_state"]
    for text in ("etar dam koto?", "size ki ki ache?", "L size ache?", "eta lagbe"):
        result = run(text, state)
        assert result["product_code"] == "SKU_116", text
        state = result["updated_session_state"]
    assert state["active_product"]["selected_size"] == "L"


def test_a_new_product_resets_choices_and_a_generic_search_is_not_forced():
    state = run("L size", run("Hoodie", {}, named=["SKU_116"])["updated_session_state"])["updated_session_state"]
    switched = run("Leather Wallet er dam koto?", state, named=["SKU_103"])["updated_session_state"]
    assert switched["active_product"]["product_code"] == "SKU_103" and switched["active_product"]["selected_size"] is None
    assert run("shirt ache?", state)["product_code"] is None  # a new search, not the hoodie


def test_policy_questions_go_to_rag_without_a_product():
    result = run("delivery charge koto?", run("Hoodie", {}, named=["SKU_116"])["updated_session_state"])
    assert result["product_code"] is None and result["search_target"] == "RAG_ONLY"
    assert result["rewritten_query"] == "delivery charge policy"


def test_reference_with_no_context_asks():
    result = run("etar dam koto?", {})
    assert result["needs_clarification"] and result["product_code"] is None


def test_model_answer_is_accepted_only_for_a_product_the_customer_saw():
    class Model:
        def __init__(self, code):
            self.code = code

        def __call__(self, schema):
            return self

        def invoke(self, messages):
            return {"rewritten_query": "x", "needs_clarification": False, "product_code": self.code}

    state = listed("SKU_101", "SKU_116")
    assert run("oi je ager ta", state, model=Model("SKU_116"))["product_code"] == "SKU_116"
    invented = run("oi je ager ta", state, model=Model("SKU_999"))
    assert invented["product_code"] is None and invented["needs_clarification"]


def test_customer_details_are_extracted():
    assert customer_details("amar nam Rahim Uddin, number 01712345678") == {"name": "Rahim Uddin", "phone": "01712345678"}
    assert customer_details("ঠিকানা: House 12, Road 5, Mirpur, Dhaka")["address"] == "House 12, Road 5, Mirpur, Dhaka"
    assert customer_details("number ০১৮১২৩৪৫৬৭৮")["phone"] == "01812345678"
    assert only_customer_details("amar nam ki?") == {}
    assert only_customer_details("amar nam Rahim, Hoodie er dam koto?") == {}


def test_web_chat_remembers_the_list_choices_and_details(client, headers, store, monkeypatch):
    monkeypatch.setattr(agent, "chat_model", lambda **kw: (_ for _ in ()).throw(RuntimeError("offline")))

    def send(text):
        response = client.post("/api/chat", headers=headers, json={"message": text, "request_id": str(uuid4())})
        assert response.status_code == 200, response.text
        return response.json()

    shown = send("apnader ki ki product ache?")
    viewed = shown["session_state"]["recently_viewed_products"]
    assert len(viewed) >= 2
    first = send("1st ta dam koto?")
    assert first["focus_product_id"] == viewed[0]["product_code"]
    second = send("2nd ta")
    assert second["focus_product_id"] == viewed[1]["product_code"]
    saved = send("amar nam Rahim, number 01812345678")
    assert "Rahim" in saved["answer"] and "সেভ" in saved["answer"]
    from backend.database import transaction
    from backend.records import SessionContext
    with transaction() as db:
        states = [context_engine.normalized_state(row.state) for row in db.query(SessionContext)]
    assert any(s["customer_info"] == {"name": "Rahim", "phone": "01812345678", "address": None} for s in states)
