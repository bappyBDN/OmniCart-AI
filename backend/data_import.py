"""Bulk data import for the admin "Data upload" section.

Every uploaded file is classified by its *content* (not just its name),
validated, and written in ONE transaction: a single bad file means nothing is
written. Imports are idempotent upserts keyed by stable IDs, so re-uploading
the same files is safe. Products are never deleted; customers and orders are
never touched. Free text (.txt/.md) becomes a published knowledge document.

After a successful import a background job chunks every product, policy,
edge case and knowledge document and embeds them through the configured
embedding service (only new/changed chunks are sent; stored vectors are reused).
"""
from __future__ import annotations

import csv
import io
import json
import logging
import math
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import text

from backend.config import ROOT, settings
from backend.database import transaction
from backend.language import is_bangla

log = logging.getLogger(__name__)

MAX_FILES = 30
MAX_FILE_CHARS = 6_000_000
MAX_TOTAL_CHARS = 30_000_000
TEXT_SUFFIXES = {".txt", ".md", ".markdown"}
BUNDLED_FILES = ("products.json", "policies.json", "policy_translations.json", "policy_faqs.json",
                 "edgecase.json", "product_image_catalog.json", "product_image_rag.json")
KIND_LABELS = {
    "products": "Products", "policies": "Policies", "policy_translations": "Policy translations",
    "policy_faqs": "Policy FAQs", "edgecases": "Edge-case Q&A", "image_catalog": "Image catalogue",
    "image_rag": "Image catalogue RAG export", "knowledge": "Knowledge document",
}
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-.]{0,63}$")


class DataImportError(ValueError):
    """A validation problem the admin can fix; the message is shown verbatim."""


@dataclass
class ParsedFile:
    name: str
    kind: str
    payload: object
    rows: int
    notes: list[str] = field(default_factory=list)


# --------------------------------------------------------------- parsing

def _split_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    value = str(value).strip()
    if not value:
        return []
    if value.startswith("["):
        try:
            return _split_list(json.loads(value))
        except ValueError:
            pass
    return [part.strip() for part in re.split(r"[|;,]", value) if part.strip()]


def _number(value, field_name, product_id, allow_none=True):
    if value is None or (isinstance(value, str) and not value.strip()):
        if allow_none:
            return None
        raise DataImportError(f"{product_id}: {field_name} is required")
    try:
        number = float(str(value).replace(",", "").replace("৳", "").replace("$", "").strip())
    except ValueError:
        raise DataImportError(f"{product_id}: {field_name} must be a number") from None
    if not math.isfinite(number):
        raise DataImportError(f"{product_id}: {field_name} must be finite")
    if number < 0:
        raise DataImportError(f"{product_id}: {field_name} cannot be negative")
    return round(number, 2)


def normalize_product(raw: dict) -> dict:
    row = {str(k).strip().lower(): v for k, v in raw.items()}
    product_id = str(row.get("product_id") or row.get("sku") or "").strip()
    if not _ID.fullmatch(product_id):
        raise DataImportError(f"Invalid product_id {product_id!r} (letters, digits, _ - . only)")
    name = str(row.get("name") or "").strip()
    if not name:
        raise DataImportError(f"{product_id}: name is required")
    mode = str(row.get("import_mode") or "upsert").strip().lower()
    if mode not in {"upsert", "draft", "enrich"}:
        raise DataImportError(f"{product_id}: import_mode must be upsert, draft or enrich")
    metadata = {}
    if "multilingual" in row:
        localized = row["multilingual"]
        if not isinstance(localized, dict) or set(localized) != {"en", "bn", "banglish"}:
            raise DataImportError(f"{product_id}: multilingual needs en, bn and banglish")
        for locale, fields in localized.items():
            if not isinstance(fields, dict) or set(fields) != {"name", "description", "details", "use_case"}:
                raise DataImportError(f"{product_id}: {locale} needs name, description, details and use_case")
            if any(not isinstance(v, str) or not v.strip() or len(v) > 4000 for v in fields.values()):
                raise DataImportError(f"{product_id}: multilingual fields must be nonempty text (max 4000)")
        metadata["multilingual"] = localized
    for key in ("provenance", "image_references"):
        if key in row:
            if mode != "draft":
                raise DataImportError(f"{product_id}: external provenance and image references require draft mode")
            value = row[key]
            if key == "provenance" and not isinstance(value, dict):
                raise DataImportError(f"{product_id}: provenance must be an object")
            if key == "image_references" and (not isinstance(value, list) or any(
                    not isinstance(url, str) or not url.startswith("https://") for url in value)):
                raise DataImportError(f"{product_id}: image_references must be HTTPS URLs")
            metadata[key] = value
    price = _number(row.get("price"), "price", product_id)
    discounted = _number(row.get("discounted_price"), "discounted_price", product_id)
    if discounted is not None and price is not None and discounted > price:
        raise DataImportError(f"{product_id}: discounted_price is higher than price")
    stock = row.get("stock_count", row.get("stock"))
    if stock is None or (isinstance(stock, str) and not stock.strip()):
        stock = None
    else:
        try:
            number = float(str(stock).strip())
            if not math.isfinite(number) or not number.is_integer():
                raise ValueError
            stock = int(number)
        except (ValueError, OverflowError):
            raise DataImportError(f"{product_id}: stock_count must be a whole number") from None
        if stock < 0:
            raise DataImportError(f"{product_id}: stock_count cannot be negative")
    status = str(row.get("status") or "").strip() or (
        "Needs confirmation" if stock is None else "In Stock" if stock > 0 else "Out of Stock")
    return {"product_id": product_id, "name": name[:300], "import_mode": mode, "metadata": metadata,
            "category": str(row.get("category") or "General").strip()[:120],
            "price": price, "discounted_price": discounted, "stock_count": stock,
            "sizes": _split_list(row.get("sizes")), "colors": _split_list(row.get("colors")),
            "status": status[:40], "description": str(row.get("description") or "").strip()}


def normalize_policy(raw: dict, index: int) -> dict:
    row = {str(k).strip().lower(): v for k, v in raw.items()}
    topic = str(row.get("topic") or row.get("policy_type") or row.get("title") or "").strip()
    content = str(row.get("content") or row.get("policy_text") or row.get("text") or "").strip()
    if not topic or not content:
        raise DataImportError(f"Policy #{index + 1} needs a topic and content")
    source_id = str(row.get("id") or row.get("source_id") or "").strip()
    if not source_id:
        source_id = "POL_" + re.sub(r"[^A-Za-z0-9]+", "_", topic).strip("_").upper()[:50]
    if not _ID.fullmatch(source_id):
        raise DataImportError(f"Invalid policy id {source_id!r}")
    return {"id": source_id, "topic": topic[:200], "content": content}


def classify(name: str, content: str) -> ParsedFile:
    """Recognise a file by its structure and return validated, normalised rows."""
    suffix = Path(name).suffix.lower()
    if len(content) > MAX_FILE_CHARS:
        raise DataImportError(f"File is larger than {MAX_FILE_CHARS // 1_000_000} MB")
    content = content.lstrip("﻿")
    if suffix in TEXT_SUFFIXES:
        body = content.strip()
        if len(body) < 20:
            raise DataImportError("Text document is too short to be useful (min 20 characters)")
        title = re.sub(r"[_\-]+", " ", Path(name).stem).strip()[:200] or "Uploaded document"
        return ParsedFile(name, "knowledge", {"title": title, "content": body,
                                              "locale": "bn" if is_bangla(body) else "en"}, 1)
    if suffix == ".csv":
        reader = csv.DictReader(io.StringIO(content))
        headers = {h.strip().lower() for h in (reader.fieldnames or [])}
        rows = [r for r in reader if any((v or "").strip() for v in r.values() if isinstance(v, str))]
        if {"product_id", "name"} <= headers or {"sku", "name"} <= headers:
            products = [normalize_product(r) for r in rows]
            return ParsedFile(name, "products", products, len(products))
        if (headers & {"topic", "policy_type", "title"}) and (headers & {"content", "policy_text", "text"}):
            policies = [normalize_policy(r, i) for i, r in enumerate(rows)]
            return ParsedFile(name, "policies", policies, len(policies))
        raise DataImportError("CSV not recognised: use product columns (product_id, name, price, ...) "
                           "or policy columns (topic, content)")
    if suffix != ".json":
        raise DataImportError("Unsupported file type: upload .json, .csv, .txt or .md")
    try:
        data = json.loads(content)
    except ValueError as exc:
        raise DataImportError(f"Invalid JSON: {exc}") from None
    if isinstance(data, dict):
        if isinstance(data.get("documents"), list) and "artifact_type" in data:
            return ParsedFile(name, "image_rag", data, len(data["documents"]))
        if isinstance(data.get("products"), list) and "image_count" in data:
            return ParsedFile(name, "image_catalog", data, len(data["products"]))
        if data and all(isinstance(v, dict) and ({"bn", "banglish"} & set(v)) for v in data.values()):
            return ParsedFile(name, "policy_translations", data, len(data))
        raise DataImportError("JSON object not recognised (expected an image catalogue, RAG export or policy translations)")
    if not isinstance(data, list) or not data:
        raise DataImportError("JSON must be a non-empty list or a recognised object")
    if not all(isinstance(item, dict) for item in data):
        raise DataImportError("Every JSON list item must be an object")
    keys = set(data[0])
    if {"product_id", "name"} <= keys:
        products = [normalize_product(r) for r in data]
        return ParsedFile(name, "products", products, len(products))
    if {"id", "category", "intent", "queries", "responses"} <= keys:
        from backend.edgecases import validate_edgecases
        try:
            validate_edgecases(data)
        except ValueError as exc:
            raise DataImportError(str(exc)) from None
        return ParsedFile(name, "edgecases", data, len(data))
    if {"source_id", "en"} <= keys:
        for faq in data:
            if not faq.get("source_id") or not faq.get("en"):
                raise DataImportError("Every FAQ needs source_id and en")
        return ParsedFile(name, "policy_faqs", data, len(data))
    if keys & {"topic", "policy_type"}:
        policies = [normalize_policy(r, i) for i, r in enumerate(data)]
        return ParsedFile(name, "policies", policies, len(policies))
    raise DataImportError("JSON list not recognised (expected products, policies, FAQs or edge cases)")


# --------------------------------------------------------------- import

def _unique(items, key, label):
    seen = {}
    for item in items:
        if item[key] in seen:
            raise DataImportError(f"Duplicate {label} {item[key]!r} across uploaded files")
        seen[item[key]] = item
    return list(seen.values())


def _upsert_products(db, shop_id, products):
    from backend.records import CatalogEntry
    from models import Product
    if products and db.bind.dialect.name == "postgresql":
        # Unconfirmed prices are stored as NULL ("needs confirmation"), never 0.
        db.execute(text("ALTER TABLE products ALTER COLUMN price DROP NOT NULL"))
    created = 0
    for item in products:
        row = db.get(Product, (shop_id, item["product_id"]))
        entry = db.get(CatalogEntry, (shop_id, item["product_id"]))
        mode = item.get("import_mode", "upsert")
        if mode == "enrich" and row is None:
            raise DataImportError(f"{item['product_id']}: enrichment requires an existing product")
        if mode == "draft" and row is not None and (entry is None or entry.active or
                (entry.payload or {}).get("import_mode") != "draft"):
            raise DataImportError(f"{item['product_id']}: draft ID conflicts with an existing product")
        if not row:
            row = Product(shop_id=shop_id, product_id=item["product_id"])
            db.add(row)
            created += 1
        fields = ("name", "category", "description") if mode == "enrich" else (
            "name", "category", "price", "discounted_price", "stock_count", "sizes",
            "colors", "status", "description")
        for key in fields:
            setattr(row, key, item[key])
        db.flush()
        if mode == "draft":
            if entry is None:
                entry = CatalogEntry(shop_id=shop_id, product_id=item["product_id"], active=False)
                db.add(entry)
            entry.payload = {**(entry.payload or {}), "import_mode": "draft"}
            entry.active = False
        metadata = item.get("metadata") or {}
        if metadata:
            if entry is None:
                entry = CatalogEntry(shop_id=shop_id, product_id=item["product_id"], active=True,
                                     currency="BDT")  # preserve legacy product_dict currency
                db.add(entry)
            entry.payload = {**(entry.payload or {}), **metadata}
            if "multilingual" in metadata:
                # Replace only sections managed by this importer; preserve photo sections.
                documents = [doc for doc in (entry.documents or [])
                             if not str(doc.get("id", "")).startswith("localized:")]
                for locale, fields in metadata["multilingual"].items():
                    documents.append({"id": f"localized:{locale}", "text": " ".join(fields.values())})
                entry.documents = documents
    return created


def apply_import(shop_id: str, actor_id: int | None, parsed: list[ParsedFile], reason: str) -> dict:
    """Validate across files, then write everything in one transaction."""
    from backend.catalog_import import import_image_products, import_policies
    from backend.edgecases import import_edgecases
    from backend.records import PolicySource
    from backend.support import audit
    from models import Policy, Shop

    by_kind: dict[str, list[ParsedFile]] = {}
    for item in parsed:
        by_kind.setdefault(item.kind, []).append(item)
    for kind in ("image_catalog", "image_rag"):
        if len(by_kind.get(kind, [])) > 1:
            raise DataImportError(f"Upload only one {KIND_LABELS[kind]} at a time")
    products = _unique([p for f in by_kind.get("products", []) for p in f.payload], "product_id", "product_id")
    policies = _unique([p for f in by_kind.get("policies", []) for p in f.payload], "id", "policy id")
    edgecases = _unique([e for f in by_kind.get("edgecases", []) for e in f.payload], "id", "edge case id")
    translations = {k: v for f in by_kind.get("policy_translations", []) for k, v in f.payload.items()}
    faqs = [q for f in by_kind.get("policy_faqs", []) for q in f.payload]
    catalog = by_kind["image_catalog"][0].payload if by_kind.get("image_catalog") else None
    rag = by_kind["image_rag"][0].payload if by_kind.get("image_rag") else None
    notes: list[str] = []

    if rag is not None and catalog is None:
        raise DataImportError("Upload product_image_catalog.json together with its RAG export")
    if catalog is not None:
        from scripts.build_product_image_rag import build_export, validate_catalog
        try:
            validate_catalog(catalog, ROOT)
        except ValueError as exc:
            raise DataImportError(f"Image catalogue: {exc}") from None
        export = build_export(catalog)
        if rag is not None and rag != export:
            notes.append("The uploaded RAG export was out of date; it was rebuilt from the catalogue.")
        rag = export
        clash = {p["product_id"] for p in products} & {p["product_id"] for p in catalog["products"]}
        if clash:
            raise DataImportError(f"Product IDs appear in both products and the image catalogue: {sorted(clash)[:5]}")

    report = {"products_created": 0, "products_updated": 0, "image_products": 0, "policies": 0,
              "faqs": 0, "edgecases": 0}
    with transaction() as db:
        if not db.get(Shop, shop_id):
            raise DataImportError("The target shop does not exist")
        if db.bind.dialect.name == "postgresql":
            db.execute(text("SELECT pg_advisory_xact_lock(88174213)"))
        if products:
            created = _upsert_products(db, shop_id, products)
            report["products_created"], report["products_updated"] = created, len(products) - created
        if catalog is not None:
            report["image_products"] = import_image_products(db, shop_id, catalog, rag, archive_missing=False)["active_products"]
        if policies or translations or faqs:
            known = {p["id"]: p for p in policies}
            # Translations/FAQs may target policies imported earlier.
            for source_id in (set(translations) | {f["source_id"] for f in faqs}) - set(known):
                mapping = db.get(PolicySource, (shop_id, source_id))
                existing = db.get(Policy, mapping.policy_id) if mapping else None
                if not existing:
                    raise DataImportError(f"Translation/FAQ refers to unknown policy {source_id}; upload policies.json too")
                known[source_id] = {"id": source_id, "topic": existing.policy_type, "content": existing.policy_text}
            for source_id, value in translations.items():
                if not isinstance(value.get("bn"), str) or not isinstance(value.get("banglish"), str):
                    raise DataImportError(f"Policy translation {source_id} needs bn and banglish text")
            for source_id in known:
                if source_id not in translations:
                    mapping = db.get(PolicySource, (shop_id, source_id))
                    previous = (mapping.translations or {}) if mapping else {}
                    if previous.get("bn") and previous.get("banglish"):
                        translations[source_id] = {"bn": previous["bn"].split("\nFAQ: ")[0],
                                                   "banglish": previous["banglish"].split("\nFAQ: ")[0]}
            for faq in faqs:
                if faq["source_id"] not in translations and (faq.get("bn") or faq.get("banglish")):
                    notes.append(f"FAQ for {faq['source_id']} has no policy translation; only English was indexed.")
            result = import_policies(db, shop_id, list(known.values()), translations, faqs)
            report["policies"], report["faqs"] = len(policies), result["derived_faqs"]
        if edgecases:
            report["edgecases"] = import_edgecases(db, shop_id, edgecases)
        audit(db, shop_id, actor_id, "data.imported", "bulk", reason[:500],
              {"files": [f.name for f in parsed], **report}, target_type="knowledge")

    knowledge = by_kind.get("knowledge", [])
    report["knowledge_documents"] = 0
    if knowledge:
        if actor_id is None:
            raise DataImportError("Text documents can only be uploaded by a signed-in admin")
        for item in knowledge:
            publish_text_document(shop_id, actor_id, item.payload, reason)
            report["knowledge_documents"] += 1
    report["notes"] = notes
    return report


def publish_text_document(shop_id, actor_id, payload, reason):
    """Create or version a knowledge document by title, then publish it."""
    from backend.knowledge import publish, save_version
    from backend.records import KnowledgeDocument
    with transaction() as db:
        existing = db.query(KnowledgeDocument).filter_by(shop_id=shop_id, title=payload["title"],
                                                         category="uploaded", locale=payload["locale"]).first()
        document_id = existing.document_id if existing else None
    values = {"title": payload["title"], "category": "uploaded", "locale": payload["locale"],
              "content": payload["content"], "reason": reason[:500] or "Bulk upload"}
    saved = save_version(shop_id, actor_id, values, document_id)
    latest = saved["versions"][0]["version"]
    if saved["published_version"] != latest:
        publish(shop_id, actor_id, saved["document_id"], latest, reason[:500] or "Bulk upload")


def parse_files(files: list[dict]) -> tuple[list[ParsedFile], list[dict]]:
    if not files:
        raise DataImportError("Choose at least one file")
    if len(files) > MAX_FILES:
        raise DataImportError(f"Upload at most {MAX_FILES} files at once")
    if sum(len(f.get("content") or "") for f in files) > MAX_TOTAL_CHARS:
        raise DataImportError("The upload is too large in total (max 30 MB)")
    parsed, errors = [], []
    for item in files:
        name = Path(str(item.get("name") or "upload")).name[:200]
        try:
            parsed.append(classify(name, item.get("content") or ""))
        except DataImportError as exc:
            errors.append({"file": name, "error": str(exc)})
    return parsed, errors


def file_summary(parsed: list[ParsedFile]) -> list[dict]:
    return [{"file": f.name, "kind": f.kind, "label": KIND_LABELS[f.kind], "rows": f.rows} for f in parsed]


def bundled_files(root: Path = ROOT) -> list[dict]:
    return [{"name": name, "content": (root / "Data" / name).read_text(encoding="utf-8")}
            for name in BUNDLED_FILES if (root / "Data" / name).exists()]


# --------------------------------------------------------------- embedding jobs

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def job(job_id: str) -> dict | None:
    with _jobs_lock:
        return dict(_jobs[job_id]) if job_id in _jobs else None


def latest_job(shop_id: str) -> dict | None:
    with _jobs_lock:
        mine = [j for j in _jobs.values() if j["shop_id"] == shop_id]
        return dict(max(mine, key=lambda j: j["created"])) if mine else None


def start_embedding_job(shop_id: str, force: bool = False) -> dict:
    """Chunk + embed the whole shop corpus in the background; one job per shop."""
    from backend.retrieval import retriever
    with _jobs_lock:
        running = next((j for j in _jobs.values() if j["shop_id"] == shop_id and j["state"] in ("queued", "running")), None)
        if running:
            return dict(running)
        job_id = uuid4().hex
        _jobs[job_id] = {"job_id": job_id, "shop_id": shop_id, "state": "queued", "stage": "Queued",
                         "done": 0, "total": 0, "stats": None, "error": None, "created": time.time(),
                         "started_at": _now(), "finished_at": None}
        for old in sorted(_jobs.values(), key=lambda j: j["created"])[:-20]:
            _jobs.pop(old["job_id"], None)

    def update(**values):
        with _jobs_lock:
            _jobs[job_id].update(values)

    def run():
        update(state="running", stage="Chunking documents")
        try:
            if not retriever.dense_enabled:
                update(state="skipped", stage="Keyword search only",
                       error="Embedding service is disabled (EMBEDDING_SERVICE_ENABLED=false). "
                             "Data is imported and searchable by keywords.", finished_at=_now())
                return
            retriever.invalidate(shop_id)

            def progress(done, total):
                update(stage="Embedding chunks", done=done, total=total)
            stats = retriever.reindex(shop_id, progress=progress, force=force)
            update(state="done", stage="Vector index ready", stats=stats, done=stats["chunks"],
                   total=stats["chunks"], finished_at=_now())
        except Exception as exc:
            log.warning("Embedding job failed: %s", exc)
            update(state="failed", stage="Embedding failed",
                   error=f"{exc}. Data is saved and keyword search works; retry when the embedding service is reachable.",
                   finished_at=_now())

    threading.Thread(target=run, daemon=True, name=f"embed-{shop_id}").start()
    return job(job_id)


# --------------------------------------------------------------- first start

def bootstrap_on_startup():
    """Make a brand-new database usable without manual scripts.

    Only acts on what is missing: creates the shop row, an initial admin when
    none exists (ADMIN_BOOTSTRAP_EMAIL/PASSWORD), and imports the bundled Data
    folder when DATA_AUTO_IMPORT=true and the catalogue AND policies are empty.
    """
    import bcrypt
    from models import Admin, Policy, Product, Shop
    try:
        with transaction() as db:
            if not db.get(Shop, settings.shop_id):
                db.add(Shop(shop_id=settings.shop_id, shop_name=settings.shop_name or "OmniCart"))
                log.info("Created shop %s", settings.shop_id)
            db.flush()
            email, password = settings.admin_bootstrap_email, settings.admin_bootstrap_password
            if email and password and not db.query(Admin).filter_by(shop_id=settings.shop_id).first():
                if len(password) < 12 or len(password.encode()) > 72 or "@" not in email:
                    log.warning("ADMIN_BOOTSTRAP_* ignored: need a valid email and a 12-72 byte password")
                else:
                    db.add(Admin(email=email, name="Shop administrator", role="Manager", shop_id=settings.shop_id,
                                 password_hash=bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()))
                    log.info("Created the first admin account")
            empty = (not db.query(Product).filter_by(shop_id=settings.shop_id).first()
                     and not db.query(Policy).filter_by(shop_id=settings.shop_id).first())
        if settings.data_auto_import and empty:
            parsed, errors = parse_files(bundled_files())
            if errors:
                log.warning("Bundled data not imported: %s", errors)
                return
            report = apply_import(settings.shop_id, None, parsed, "Automatic first-start import of the Data folder")
            log.info("Imported bundled data: %s", {k: v for k, v in report.items() if k != "notes"})
    except Exception as exc:
        log.warning("Start-up bootstrap skipped (%s: %s)", type(exc).__name__, exc)
