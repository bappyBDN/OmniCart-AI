import pytest

from backend.database import transaction
from backend.records import CatalogEntry
from backend.retrieval import (HybridRetriever, accessory_mismatch, analyse_query,
                               budget_limit, expand, row_matches_plan, split_policy,
                               tokens)
from models import Product


@pytest.mark.parametrize("query,kind,expected", [
    ("cotton t-shirt", "product", "Premium Cotton T-Shirt"),
    ("টিশার্ট", "product", "Premium Cotton T-Shirt"),
    ("শার্ট", "product", "Polo Shirt"),
    ("wireless earbuds", "product", "Wireless Earbuds"),
    ("যোগা ম্যাট", "product", "Yoga Mat"),
    ("running shoes", "product", "Running Shoes"),
    ("SKU_102", "product", "Smart Watch Pro 2"),
    ("refund policy", "policy", "Refund Policy"),
    ("রিফান্ড", "policy", "Refund Policy"),
    ("return window", "policy", "Return Window"),
    ("shipping charges time", "policy", "Shipping Charges & Time"),
    ("ডেলিভারি", "policy", "Shipping Charges & Time"),
    ("warranty coverage", "policy", "Warranty Coverage"),
    ("damaged item", "policy", "Damaged Items"),
    ("payment methods", "policy", "Payment Methods"),
    ("order cancellation", "policy", "Order Cancellation"),
    ("international shipping", "policy", "International Shipping"),
    ("cash on delivery terms", "policy", "Cash on Delivery Terms"),
])
def test_expected_source_in_top_three(store, query, kind, expected):
    results = HybridRetriever(False).search(query, "shop_01", kind, 3)
    assert expected in [r["title"] for r in results]


def test_no_irrelevant_nearest_neighbor(store):
    assert HybridRetriever(False).search("quantum fusion reactor", "shop_01") == []


def test_bangla_shipping_phrase_retrieves_the_delivery_policy(store):
    query = "শহরের ভিতরে এবং বাইরে ডেলিভারি চার্জ কত?"
    results = HybridRetriever(False).search(query, "shop_01", "policy", 3)
    assert [item["title"] for item in results] == ["Shipping Charges & Time"]
    assert "ের" not in expand(query)


def test_multi_topic_query_preserves_refund_and_return_policies(store):
    results = HybridRetriever(False).search("What is the difference between your refund policy and return window?", "shop_01", "policy", 4)
    titles = [r["title"] for r in results]
    assert "Refund Policy" in titles
    assert "Return Window" in titles


def test_strict_shirt_matching_and_budget(store):
    results = HybridRetriever(False).search("show shirts under $30", "shop_01", "product")
    assert results
    assert all("shirt" in result["title"].lower() for result in results)
    assert all(result["data"]["effective_price"] <= 30 for result in results)


def test_exact_color_and_size_constraints(store):
    results = HybridRetriever(False).search("red shirt size M", "shop_01", "product")
    assert [r["title"] for r in results] == ["Polo Shirt"]
    assert HybridRetriever(False).search("red shirt size XS", "shop_01", "product") == []


def test_accessory_is_not_substituted_for_the_product(store):
    results = HybridRetriever(False).search("gaming keyboard", "shop_01", "product")
    assert [r["title"] for r in results] == ["Gaming Keyboard"]
    assert HybridRetriever(False).search("laptop", "shop_01", "product") == []
    assert HybridRetriever(False).search("laptop stand", "shop_01", "product")[0]["title"] == "Laptop Stand"


def test_attribute_only_queries_use_sql_filters_not_empty_search(store):
    retriever = HybridRetriever(False)
    under_thirty = retriever.search("products under $30", "shop_01", "product")
    assert under_thirty and all(item["data"]["effective_price"] <= 30 for item in under_thirty)
    out_of_stock = retriever.search("out of stock products", "shop_01", "product")
    assert out_of_stock and all(item["data"]["stock_count"] <= 0 for item in out_of_stock)
    electronics = retriever.search("electronics", "shop_01", "product")
    assert electronics and all(item["data"]["category"] == "Electronics" for item in electronics)


def test_live_sql_stock_and_prices_not_json(store):
    with transaction() as db:
        p = db.get(Product, ("shop_01", "SKU_101"))
        p.stock_count, p.price, p.discounted_price = 3, 15, 12
    product = HybridRetriever(False).search("SKU_101", "shop_01", "product", 1)[0]["data"]
    assert product["stock_count"] == 3
    assert product["effective_price"] == 12


def test_shop_isolation(store):
    results = HybridRetriever(False).search("cotton shirt refund", "shop_01")
    assert all("OTHER_SECRET" not in r["content"] and "999 days" not in r["content"] for r in results)


def test_chunking_preserves_policy_content():
    text = "Shipping is subject to location. " * 100
    chunks = split_policy(text)
    assert len(chunks) > 1
    assert all(len(chunk) <= 650 for chunk in chunks)
    assert text[-50:].strip() in chunks[-1]


def test_bangla_tokens_are_not_discarded():
    assert "refund" in tokens("রিফান্ড পলিসি")


def test_dense_rrf_uses_live_documents_and_relevance_threshold(store, monkeypatch):
    retriever = HybridRetriever(True)
    class Embedding:
        def embed_query(self, query): return [1.0, 0.0]
    retriever.embedding = Embedding()
    monkeypatch.setattr(retriever, 'warm', lambda shop: ('current', {'product:SKU_101': [0.9, 0.1], 'OTHER_SECRET': [1.0, 0.0]}))
    result = retriever.search('comfortable summer clothing', 'shop_01', 'product', 1)
    assert result[0]['id'] == 'product:SKU_101'
    assert result[0]['retrieval'] == 'hybrid'
    assert result[0]['data']['stock_count'] == 15
    # Cosine similarity of this vector with the mock query is ~0.39, below the
    # configured dense threshold. Do not assume stored vectors are pre-normalized.
    monkeypatch.setattr(retriever, 'warm', lambda shop: ('current', {'product:SKU_101': [0.39, 0.921]}))
    assert retriever.search('quantum fusion reactor', 'shop_01', 'product') == []


def test_dense_index_reuses_cached_vectors_and_retries_after_failure(store, monkeypatch):
    from backend.config import settings
    from langchain_core.documents import Document

    class FakeEmbeddings:
        def __init__(self):
            self.document_calls, self.fail = [], False

        def embed_documents(self, texts):
            if self.fail:
                raise RuntimeError("space asleep")
            self.document_calls.append(list(texts))
            return [[1.0, float(len(text))] for text in texts]

        def embed_query(self, text):
            return [1.0, 0.0]

    def doc(doc_id, text):
        return Document(page_content=text, metadata={"id": doc_id, "embedding_text": text})

    retriever = HybridRetriever(True)
    retriever.embedding = FakeEmbeddings()
    docs = [doc("a", "red shirt"), doc("b", "blue saree")]
    retriever._warm("shop_01", docs, "fp1")
    assert retriever.dense_status == "ready"
    # One product changes: only that document is re-embedded.
    retriever._warm("shop_01", [docs[0], doc("b", "blue silk saree")], "fp2")
    assert retriever.embedding.document_calls == [["red shirt", "blue saree"], ["blue silk saree"]]

    # A failed build (sleeping Space) is retried after the cooldown, not disabled forever.
    retriever.embedding.fail = True
    retriever._warm("shop_01", [doc("c", "green kurti")], "fp3")
    assert retriever.failed and retriever.dense_status == "unavailable"
    monkeypatch.setattr(retriever, "documents", lambda shop_id: [doc("c", "green kurti")])
    retriever.warm("shop_01")
    assert not retriever.loading  # still inside the cooldown
    retriever.failed_at -= settings.embedding_retry_after + 1
    retriever.embedding.fail = False
    started = []
    monkeypatch.setattr("backend.retrieval.threading.Thread",
                        lambda target, args, daemon: type("T", (), {"start": lambda self: started.append((target, args))})())
    retriever.warm("shop_01")
    assert len(started) == 1  # retry scheduled once the cooldown passed
    target, args = started[0]
    target(*args)  # run the background build outside warm()'s lock
    assert retriever.dense_status == "ready" and not retriever.failed

    # Repeated queries hit the vector cache instead of the remote service.
    calls = []
    retriever.embedding.embed_query = lambda text: calls.append(text) or [1.0, 0.0]
    retriever._query_vector("nil shari")
    retriever._query_vector("nil shari")
    assert calls == ["nil shari"]


# --- regression: negated colours, budgets and the accessory guard -------------


def test_excluded_colour_is_dropped_from_the_plan():
    plan = analyse_query("Show me blue tunics under BDT 1400 that are in stock. Exclude red items.")
    assert plan.colors == {"blue"}
    assert plan.excluded_colors == {"red"}
    assert plan.max_price == 1400
    assert plan.in_stock is True


def test_bangla_negation_and_bengali_digit_budget():
    plan = analyse_query("১৪০০ টাকার মধ্যে নীল বা সবুজ কুর্তি চাই, লাল নয়।")
    assert plan.colors == {"blue", "green"}
    assert plan.excluded_colors == {"red"}
    assert plan.max_price == 1400


def test_trailing_not_negates_only_the_following_colour():
    plan = analyse_query("I want a red kurti, not blue.")
    assert plan.colors == {"red"}
    assert plan.excluded_colors == {"blue"}
    # A question with no price in it must not invent a ceiling.
    assert analyse_query("what is your return window").max_price is None


def test_budget_limit_reads_bdt_and_bengali_digits():
    assert budget_limit("show shirts under $30") == 30
    assert budget_limit("under BDT 1400") == 1400
    assert budget_limit("within ১৪০০ টাকা") == 1400
    assert budget_limit("how much does shipping cost") is None


def test_excluded_colour_is_absent_from_results(store):
    results = HybridRetriever(False).search("show shirts excluding red", "shop_01", "product", 10)
    titles = [result["title"] for result in results]
    assert "Premium Cotton T-Shirt" in titles
    assert "Polo Shirt" not in titles  # its confirmed colour is red


def test_colour_observed_in_the_photo_is_still_discoverable(store):
    # No confirmed variants: colour filtering must not make the product unreachable.
    with transaction() as db:
        db.add(Product(product_id="IMG_900", name="Teal Scenic Tunic", category="Apparel",
                       price=1299, stock_count=12, colors=[], sizes=[],
                       description="Teal tunic with a scenic panel", shop_id="shop_01"))
        db.flush()
        db.add(CatalogEntry(shop_id="shop_01", product_id="IMG_900", active=True,
                            payload={"visual_attributes": {"observed_colors": ["teal", "blue"]}},
                            documents=[]))
    results = HybridRetriever(False).search("teal tunic", "shop_01", "product", 5)
    assert [result["title"] for result in results] == ["Teal Scenic Tunic"]

    # The same product must be dropped when its colour is explicitly excluded.
    results = HybridRetriever(False).search("teal tunic excluding teal", "shop_01", "product", 5)
    assert [result["title"] for result in results] == []


def test_accessory_guard_only_fires_on_the_head_noun():
    # "sleeve" merely modifies the garment; judging it would hide tunics.
    assert accessory_mismatch("Short-Sleeve Tunic", {"tunic"}) is False
    # A stand sold *as* a stand is an accessory the customer never asked for.
    assert accessory_mismatch("Laptop Stand", {"laptop"}) is True
    assert accessory_mismatch("Laptop Stand", {"laptop", "stand"}) is False


def test_row_matches_plan_applies_only_hard_constraints():
    plan = analyse_query("blue tunics under BDT 1400, not red")
    offered = {"product_id": "A", "name": "Blue Tunic", "colors": ["Blue"],
               "sizes": ["M"], "effective_price": 1299}
    excluded = {"product_id": "B", "name": "Red Kurti", "colors": ["Red"],
                "sizes": ["M"], "effective_price": 1299}
    over_budget = {"product_id": "C", "name": "Blue Silk Tunic", "colors": ["Blue"],
                   "sizes": ["M"], "effective_price": 1500}
    unknown_price = {"product_id": "D", "name": "Blue Tunic", "colors": ["Blue"],
                     "sizes": ["M"], "effective_price": None}
    assert row_matches_plan(offered, plan) is True
    assert row_matches_plan(excluded, plan) is False
    assert row_matches_plan(over_budget, plan) is False
    # Unknown price is unknown, not "over budget".
    assert row_matches_plan(unknown_price, plan) is True
    # Type relevance is not this filter's job: a row the tool picked stays.
    assert row_matches_plan({"name": "Dragon Egg", "colors": ["Blue"], "effective_price": 100}, plan) is True
    assert row_matches_plan(excluded, None) is True
    # Naming a product beats a colour constraint, as in the graph path.
    assert row_matches_plan({"product_id": "SKU_101", "colors": ["Black"], "effective_price": 100},
                            analyse_query("is SKU_101 red?")) is True


def test_row_matches_plan_treats_missing_sizes_as_unknown():
    plan = analyse_query("size L tunics")
    assert row_matches_plan({"colors": ["Blue"], "sizes": ["L"], "effective_price": 100}, plan) is True
    assert row_matches_plan({"colors": ["Blue"], "sizes": ["M"], "effective_price": 100}, plan) is False
    assert row_matches_plan({"colors": ["Blue"], "sizes": [], "effective_price": 100}, plan) is True
