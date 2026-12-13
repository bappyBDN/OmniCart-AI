"""Bulk data upload, one-click embedding and first-start bootstrap."""
import dataclasses
import json
import time
import pytest

from sqlalchemy.orm import sessionmaker

from backend import data_import, database
from backend.catalog_state import active_product
from backend.records import CatalogEntry, EdgeCaseQA, EmbeddingVector, KnowledgeDocument, PolicySource
from backend.retrieval import HybridRetriever, embedding_chunks, retriever
from models import Admin, Base, Policy, Product, Shop


@pytest.mark.parametrize("field,value", [("price", "nan"), ("price", "inf"),
                                          ("stock_count", "1.5"), ("stock_count", "inf")])
def test_invalid_commercial_numbers_are_rejected(field, value):
    with pytest.raises(data_import.DataImportError):
        data_import.normalize_product({"product_id": "CHECK_1", "name": "Shirt", field: value})


def test_multilingual_drafts_preserve_sources_but_never_enter_rag(client, admin_headers):
    content = (data_import.ROOT / "Data" / "clothing_drafts.json").read_text(encoding="utf-8")
    rows = json.loads(content)
    assert len(rows) == 6
    request = {"files": [{"name": "drafts.json", "content": content}]}
    for _ in range(2):
        response = client.post("/api/admin/knowledge/data/upload", headers=admin_headers, json=request)
        assert response.status_code == 200 and response.json()["imported"]
    with database.transaction() as db:
        for source in rows:
            row = db.get(Product, ("shop_01", source["product_id"]))
            assert row.price is None and row.stock_count is None and row.sizes == []
            entry = row.catalog_entry
            assert not entry.active
            assert entry.payload["provenance"] == source["provenance"]
            assert entry.payload["image_references"] == source["image_references"]
            assert entry.payload["multilingual"] == source["multilingual"]
            assert len(entry.documents) == 3
    assert not any(d.metadata["id"].startswith("product:DRAFT_FS_")
                   for d in retriever.documents("shop_01", "product"))


def test_multilingual_live_enrichment_is_searchable(client, admin_headers):
    rows = json.loads((data_import.ROOT / "Data" / "clothing_drafts.json").read_text(encoding="utf-8"))
    source = rows[0]
    with database.transaction() as db:
        db.add(Product(shop_id="shop_01", product_id="LOCALIZED_TEST", name="Top", price=700, stock_count=3))
    content = json.dumps([{"product_id": "LOCALIZED_TEST", "name": "Henley Top",
                           "import_mode": "enrich", "multilingual": source["multilingual"]}])
    response = client.post("/api/admin/knowledge/data/upload", headers=admin_headers,
                           json={"files": [{"name": "enrich.json", "content": content}]})
    assert response.json()["imported"]
    doc = next(d for d in retriever.documents("shop_01", "product")
               if d.metadata["id"] == "product:LOCALIZED_TEST")
    for text in ("র‍্যাগলান", "Raglan hatar", "Henley"):
        assert text in doc.metadata["keywords"] and text in doc.metadata["embedding_text"]
    with database.transaction() as db:
        assert float(db.get(Product, ("shop_01", "LOCALIZED_TEST")).price) == 700
    assert not any(d.metadata["id"] == "product:LOCALIZED_TEST"
                   for d in retriever.documents("other_shop", "product"))


def test_policy_edit_removes_stale_answers_but_keeps_questions(client, admin_headers):
    from backend.catalog_import import import_policies
    with database.transaction() as db:
        import_policies(db, "shop_01", [{"id": "POL_TEST", "topic": "Test delivery", "content": "Old fee 999."}],
                        {"POL_TEST": {"bn": "পুরনো ফি ৯৯৯।", "banglish": "Purono fee 999."}},
                        [{"source_id": "POL_TEST", "en": "Delivery fee?", "bn": "ডেলিভারি ফি কত?",
                          "banglish": "Delivery fee koto?"}])
        mapping = db.get(PolicySource, ("shop_01", "POL_TEST"))
        policy_id = mapping.policy_id
        assert mapping.translations["en"].count("Old fee") == 1
        db.get(Policy, policy_id).policy_text = "Current fee 123."
    docs = [d for d in retriever.documents("shop_01", "policy")
            if d.metadata["id"].startswith(f"policy:{policy_id}:")]
    text = " ".join(d.page_content for d in docs)
    assert "Current fee 123" in text and "Delivery fee?" in text and "ডেলিভারি ফি কত?" in text
    assert "999" not in text and "৯৯৯" not in text


def test_draft_exclusion_repeat_import_and_enrichment(client, admin_headers):
    def upload(rows):
        return client.post("/api/admin/knowledge/data/upload", headers=admin_headers,
                           json={"files": [{"name": "products.json", "content": json.dumps(rows)}]})

    draft = {"product_id": "DRAFT_TEST", "name": "Example jacket", "import_mode": "draft"}
    for _ in range(2):
        assert upload([draft]).json()["imported"]
    with database.transaction() as db:
        assert db.get(Product, ("shop_01", "DRAFT_TEST")).price is None
        assert not db.get(CatalogEntry, ("shop_01", "DRAFT_TEST")).active
        assert not db.query(Product).filter_by(shop_id="shop_01", product_id="DRAFT_TEST").filter(active_product()).count()
    assert not any(d.metadata["id"] == "product:DRAFT_TEST" for d in retriever.documents("shop_01", "product"))
    # Ordinary uploads must not silently publish a draft or archived product.
    assert upload([{**draft, "import_mode": "upsert"}]).json()["imported"]
    with database.transaction() as db:
        assert not db.get(CatalogEntry, ("shop_01", "DRAFT_TEST")).active

    live = {"product_id": "LIVE_TEST", "name": "Shirt", "price": 900,
            "stock_count": 7, "sizes": ["M"], "colors": ["Blue"]}
    assert upload([live]).json()["imported"]
    assert upload([{**live, "import_mode": "enrich", "name": "Blue shirt", "price": 1,
                    "stock_count": 0, "sizes": [], "colors": []}]).json()["imported"]
    with database.transaction() as db:
        row = db.get(Product, ("shop_01", "LIVE_TEST"))
        assert row.name == "Blue shirt"
        assert float(row.price) == 900 and row.stock_count == 7
        assert row.sizes == ["M"] and row.colors == ["Blue"]
    assert upload([{**draft, "product_id": "LIVE_TEST"}]).status_code == 422
    assert upload([{**draft, "product_id": "MISSING_TEST", "import_mode": "enrich"}]).status_code == 422


def wait_for(client, headers, job_id):
    for _ in range(100):
        job = client.get(f"/api/admin/knowledge/data/jobs/{job_id}", headers=headers).json()
        if job["state"] not in ("queued", "running"):
            return job
        time.sleep(0.05)
    raise AssertionError("embedding job did not finish")


def test_every_bundled_file_is_recognised_by_content():
    parsed, errors = data_import.parse_files(data_import.bundled_files())
    assert not errors
    kinds = {item.name: item.kind for item in parsed}
    assert kinds == {
        "products.json": "products", "policies.json": "policies",
        "policy_translations.json": "policy_translations", "policy_faqs.json": "policy_faqs",
        "edgecase.json": "edgecases", "product_image_catalog.json": "image_catalog",
        "product_image_rag.json": "image_rag",
    }


def test_one_click_bundled_import_keeps_all_117_products_and_is_idempotent(client, admin_headers):
    response = client.post("/api/admin/knowledge/data/import-bundled", headers=admin_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["imported"] and body["report"]["image_products"] == 17
    assert body["report"]["edgecases"] == 24 and body["report"]["policies"] == 50
    # Dense search is disabled in tests: data is still imported and searchable.
    assert wait_for(client, admin_headers, body["job"]["job_id"])["state"] == "skipped"

    def counts():
        with database.transaction() as db:
            return (db.query(Product).filter_by(shop_id="shop_01").filter(active_product()).count(),
                    db.query(Policy).filter_by(shop_id="shop_01").count(),
                    db.query(PolicySource).filter_by(shop_id="shop_01").count(),
                    db.query(EdgeCaseQA).filter_by(shop_id="shop_01").count(),
                    db.query(CatalogEntry).filter_by(shop_id="shop_01", active=False).count())
    first = counts()
    assert first == (117, 50, 50, 24, 0)  # both catalogues live, no duplicate policies, none archived
    client.post("/api/admin/knowledge/data/import-bundled", headers=admin_headers)
    assert counts() == first

    status = client.get("/api/admin/knowledge/data/status", headers=admin_headers).json()
    assert status["counts"]["products"] == 117 and status["counts"]["edgecases"] == 24
    # Bangla policy text and edge cases reach retrieval.
    assert retriever.search("ডেলিভারি চার্জ কত?", "shop_01", "policy")


def test_one_bad_file_means_nothing_is_written(client, admin_headers):
    files = [{"name": "new.json", "content": json.dumps([{"product_id": "NEW_1", "name": "Blue Kurti", "price": 900}])},
             {"name": "broken.json", "content": "{not json"}]
    body = client.post("/api/admin/knowledge/data/upload", json={"files": files}, headers=admin_headers).json()
    assert not body["imported"] and body["errors"][0]["file"] == "broken.json"
    with database.transaction() as db:
        assert db.get(Product, ("shop_01", "NEW_1")) is None


def test_csv_products_and_text_documents_upload_and_become_searchable(client, admin_headers):
    csv_text = ("product_id,name,category,price,discounted_price,sizes,colors,stock_count,description\n"
                "KURTI_1,Nil Cotton Kurti,Apparel,1250,990,M|L|XL,Blue|White,8,Soft handloom cotton kurti\n")
    manual = "Gift wrapping\n\nWe gift-wrap any order for 50 taka. Choose gift wrap at checkout."
    files = [{"name": "kurtis.csv", "content": csv_text}, {"name": "gift-wrapping.md", "content": manual}]
    preview = client.post("/api/admin/knowledge/data/upload", json={"files": files, "dry_run": True}, headers=admin_headers).json()
    assert [f["kind"] for f in preview["files"]] == ["products", "knowledge"] and not preview["imported"]
    body = client.post("/api/admin/knowledge/data/upload", json={"files": files}, headers=admin_headers).json()
    assert body["imported"] and body["report"]["products_created"] == 1 and body["report"]["knowledge_documents"] == 1
    with database.transaction() as db:
        product = db.get(Product, ("shop_01", "KURTI_1"))
        assert product.sizes == ["M", "L", "XL"] and float(product.discounted_price) == 990
        document = db.query(KnowledgeDocument).filter_by(shop_id="shop_01", title="gift wrapping").one()
        assert document.published_version == 1
    assert any("gift" in s["content"].lower() for s in retriever.search("gift wrapping charge", "shop_01", "policy"))
    # Same file again: no new version, still published.
    client.post("/api/admin/knowledge/data/upload", json={"files": files}, headers=admin_headers)
    with database.transaction() as db:
        assert db.query(KnowledgeDocument).filter_by(shop_id="shop_01").one().published_version == 1


def test_invalid_rows_are_reported_clearly(client, admin_headers):
    files = [{"name": "p.json", "content": json.dumps([{"product_id": "X1", "name": "Shirt", "price": -5}])},
             {"name": "photo.png", "content": "x"}]
    body = client.post("/api/admin/knowledge/data/upload", json={"files": files}, headers=admin_headers).json()
    errors = {e["file"]: e["error"] for e in body["errors"]}
    assert "negative" in errors["p.json"] and "Unsupported" in errors["photo.png"]


class FakeEmbeddings:
    batch_size = 16

    def __init__(self):
        self.calls = 0

    def embed_documents(self, texts):
        self.calls += len(texts)
        return [[1.0, (len(t) % 97) / 97.0, 0.5] for t in texts]

    def embed_query(self, text):
        return [1.0, 0.1, 0.5]


def test_embedding_chunks_persist_and_are_reused_after_restart(client, admin_headers, monkeypatch):
    client.post("/api/admin/knowledge/data/import-bundled", headers=admin_headers)
    first = HybridRetriever(True)
    first.embedding = FakeEmbeddings()
    seen = []
    stats = first.reindex("shop_01", progress=lambda done, total: seen.append((done, total)))
    assert stats["embedded"] == stats["chunks"] > stats["documents"]  # image products have per-section chunks
    assert seen[-1] == (stats["chunks"], stats["chunks"])
    image_doc = next(d for d in first.documents("shop_01", "product") if d.metadata["id"] == "product:IMG_001")
    assert len(embedding_chunks(image_doc)) > 1
    with database.transaction() as db:
        assert db.query(EmbeddingVector).count() == stats["chunks"]

    # A "restarted" process reuses every stored vector: no new embedding calls.
    second = HybridRetriever(True)
    second.embedding = FakeEmbeddings()
    again = second.reindex("shop_01")
    assert again["embedded"] == 0 and again["reused"] == stats["chunks"] and second.embedding.calls == 0
    assert second.dense_status == "ready"
    # force=True re-embeds everything (e.g. after replacing the Space model).
    assert second.reindex("shop_01", force=True)["embedded"] == stats["chunks"]


def test_embedding_job_reports_progress_through_the_api(client, admin_headers, monkeypatch):
    fake = HybridRetriever(True)
    fake.embedding = FakeEmbeddings()
    monkeypatch.setattr(retriever, "dense_enabled", True)
    monkeypatch.setattr(retriever, "embedding", fake.embedding)
    job = client.post("/api/admin/knowledge/data/reindex", json={}, headers=admin_headers).json()
    done = wait_for(client, admin_headers, job["job_id"])
    assert done["state"] == "done" and done["done"] == done["total"] == done["stats"]["chunks"]


def test_first_start_bootstrap_fills_an_empty_database(tmp_path, monkeypatch):
    engine = database.make_engine(f"sqlite:///{(tmp_path / 'fresh.db').as_posix()}")
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    import backend.records  # noqa: F401
    Base.metadata.create_all(engine)
    monkeypatch.setattr(data_import, "settings", dataclasses.replace(
        data_import.settings, data_auto_import=True, shop_name="Test Bazar",
        admin_bootstrap_email="owner@example.com", admin_bootstrap_password="a-very-long-password"))
    data_import.bootstrap_on_startup()
    with database.transaction() as db:
        assert db.get(Shop, "shop_01").shop_name == "Test Bazar"
        assert db.query(Admin).filter_by(email="owner@example.com").one().role == "Manager"
        assert db.query(Product).count() == 117 and db.query(EdgeCaseQA).count() == 24
    data_import.bootstrap_on_startup()  # second start: nothing duplicated
    with database.transaction() as db:
        assert db.query(Admin).count() == 1 and db.query(Product).count() == 117


def test_postgres_schema_isolation_sql_and_validation():
    import pytest
    from backend.database import make_engine, use_schema, valid_schema

    class Cursor:
        def __init__(self, exists):
            self.exists, self.sql = exists, []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            self.sql.append(sql)

        def fetchone(self):
            return (1,) if self.exists else None

    class Connection:
        def __init__(self, exists):
            self.cur, self.committed = Cursor(exists), False

        def cursor(self):
            return self.cur

        def commit(self):
            self.committed = True

    fresh = Connection(exists=False)
    use_schema(fresh, "omnicart")
    assert fresh.cur.sql[1:] == ['CREATE SCHEMA "omnicart"', 'SET search_path TO "omnicart", public'] and fresh.committed
    existing = Connection(exists=True)
    use_schema(existing, "omnicart")
    assert not any(sql.startswith("CREATE") for sql in existing.cur.sql)  # no CREATE privilege needed
    with pytest.raises(RuntimeError):
        valid_schema('omnicart"; DROP TABLE orders; --')
    # SQLite ignores the setting; building a PostgreSQL engine never connects.
    make_engine("sqlite://", "omnicart")
    try:
        import psycopg  # noqa: F401  (its C library can be blocked on locked-down PCs)
    except ImportError:
        return
    make_engine("postgresql://u:p@db.invalid:5432/x", "omnicart")
