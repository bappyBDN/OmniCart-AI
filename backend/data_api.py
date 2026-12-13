"""Admin "Data upload" API: bulk import, one-click embedding and live status.

Routes live under /api/admin/knowledge/data so catalogue managers (who may
edit knowledge) can use them as well as owners/managers.
"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func

from backend import data_import
from backend.auth import admin_session
from backend.config import settings
from backend.database import transaction
from backend.retrieval import retriever

router = APIRouter(prefix="/api/admin/knowledge/data")


class UploadFile(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    content: str = Field(max_length=data_import.MAX_FILE_CHARS)


class UploadInput(BaseModel):
    files: list[UploadFile] = Field(min_length=1, max_length=data_import.MAX_FILES)
    reason: str = Field(default="Bulk data upload", max_length=500)
    dry_run: bool = False
    embed: bool = True


class ReindexInput(BaseModel):
    force: bool = False


def _counts(shop_id):
    from backend.records import CatalogEntry, EdgeCaseQA, EmbeddingVector, KnowledgeDocument
    from backend.catalog_state import active_product
    from models import Policy, Product
    with transaction() as db:
        return {
            "products": db.query(func.count()).select_from(Product).filter(Product.shop_id == shop_id).filter(active_product()).scalar(),
            "archived_products": db.query(func.count()).select_from(CatalogEntry).filter_by(shop_id=shop_id, active=False).scalar(),
            "image_products": db.query(func.count()).select_from(CatalogEntry).filter_by(shop_id=shop_id, active=True).scalar(),
            "policies": db.query(func.count()).select_from(Policy).filter_by(shop_id=shop_id).scalar(),
            "edgecases": db.query(func.count()).select_from(EdgeCaseQA).filter_by(shop_id=shop_id).scalar(),
            "knowledge_documents": db.query(func.count()).select_from(KnowledgeDocument).filter(
                KnowledgeDocument.shop_id == shop_id, KnowledgeDocument.published_version.is_not(None)).scalar(),
            "stored_vectors": db.query(func.count()).select_from(EmbeddingVector).filter_by(model=retriever.model_key()).scalar(),
        }


def _run(fn):
    try:
        return fn()
    except data_import.DataImportError as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("/status")
def data_status(session=Depends(admin_session)):
    stats = retriever.stats.get(session.shop_id)
    return {
        "counts": _counts(session.shop_id),
        "dense_status": retriever.dense_status,
        "index": stats,
        "embedding": {"enabled": settings.embedding_service_enabled, "provider": settings.embedding_service_provider,
                      "url": settings.embedding_service_url, "model": retriever.model_key(),
                      "configured": bool(settings.embedding_service_url and settings.embedding_service_api_key)},
        "database_schema": settings.database_schema or "public",
        "job": data_import.latest_job(session.shop_id),
        "bundled_files": [f for f in data_import.BUNDLED_FILES if (data_import.ROOT / "Data" / f).exists()],
        "unfilled_edgecases": _unfilled_edgecases(session.shop_id),
    }


def _unfilled_edgecases(shop_id):
    """Edge-case answers still holding template text like "[120/150]": the bot
    escalates these to a person instead of sending them, until they are filled."""
    from backend.agent import unfilled_placeholder
    from backend.records import EdgeCaseQA
    with transaction() as db:
        rows = db.query(EdgeCaseQA).filter_by(shop_id=shop_id).all()
        return sorted(row.source_id for row in rows
                      if any(unfilled_placeholder(text) for text in (row.responses or {}).values()))


@router.get("/embedding-health")
def embedding_health(session=Depends(admin_session)):
    """Explicit check (one small request to the Space), never run on page polls."""
    if not settings.embedding_service_enabled:
        return {"status": "disabled"}
    from backend.embedding_client import get_embedding_client
    client = get_embedding_client()
    result = client.health(timeout=min(15.0, max(3.0, settings.embedding_service_timeout)))
    if getattr(result, "available", True) is False:
        return {"status": "unreachable", "reason": result.reason}
    return {"status": "ready", "models": result.get("models")}


@router.post("/upload")
def upload(payload: UploadInput, session=Depends(admin_session)):
    def work():
        files = [f.model_dump() for f in payload.files]
        parsed, errors = data_import.parse_files(files)
        summary = data_import.file_summary(parsed)
        if errors or payload.dry_run:
            return {"imported": False, "files": summary, "errors": errors, "report": None, "job": None}
        report = data_import.apply_import(session.shop_id, session.admin_id, parsed, payload.reason)
        retriever.invalidate(session.shop_id)
        job = data_import.start_embedding_job(session.shop_id) if payload.embed else None
        return {"imported": True, "files": summary, "errors": [], "report": report, "job": job}
    return _run(work)


@router.post("/import-bundled")
def import_bundled(session=Depends(admin_session)):
    def work():
        parsed, errors = data_import.parse_files(data_import.bundled_files())
        if errors:
            return {"imported": False, "files": data_import.file_summary(parsed), "errors": errors}
        report = data_import.apply_import(session.shop_id, session.admin_id, parsed,
                                          "Imported the bundled Data folder")
        retriever.invalidate(session.shop_id)
        return {"imported": True, "files": data_import.file_summary(parsed), "errors": [], "report": report,
                "job": data_import.start_embedding_job(session.shop_id)}
    return _run(work)


@router.post("/reindex")
def reindex(payload: ReindexInput, session=Depends(admin_session)):
    return data_import.start_embedding_job(session.shop_id, force=payload.force)


@router.get("/jobs/{job_id}")
def job_status(job_id: str, session=Depends(admin_session)):
    job = data_import.job(job_id)
    if not job or job["shop_id"] != session.shop_id:
        raise HTTPException(404, "Job not found")
    return job
