# Hugging Face ZeroGPU + Render

This is deployment preparation, not completed deployment or retrieval integration.
The existing Render Dockerfile builds and serves both frontend and backend.
No embedding models need to be installed on Render.

## 1. Create the Space

Use a verified personal HF account older than 30 days. Create a public Gradio
Space and select ZeroGPU hardware. Eligibility and quotas are controlled by HF:
https://huggingface.co/docs/hub/spaces-zerogpu

Add `EMBEDDING_API_KEY` in Space Settings → Secrets (a random shared secret).
Keep the source public but requests authenticated. Do not upload your .env,
customer data, database files, or the entire application repository.

From the application repository root:

```powershell
.\venv\Scripts\python.exe scripts/package_hf_space.py "$env:LOCALAPPDATA\Temp\opencode\omnicart-hf-space.zip"
```

Extract the ZIP locally, then upload its CONTENTS to the Space root using the
Files tab, preserving the embedding_service subdirectory. Do not upload the ZIP
itself as the app. Wait for startup/model downloads. Model dimensions remain
BGE-M3 1024 and SigLIP 768. Model revisions default to main; for reproducible
deployments set EMBEDDING_TEXT_REVISION and EMBEDDING_IMAGE_REVISION to tested
model commit hashes and re-embed when changing versions.

## 2. Configure Render

Use the existing Docker web service (it serves frontend/dist too). In its
Environment settings, add:

```dotenv
EMBEDDING_SERVICE_ENABLED=true
EMBEDDING_SERVICE_PROVIDER=gradio
EMBEDDING_SERVICE_URL=https://YOUR-SPACE-SUBDOMAIN.hf.space
EMBEDDING_SERVICE_API_KEY=THE_SAME_SHARED_SECRET
EMBEDDING_HF_TOKEN=YOUR_HF_USER_TOKEN
EMBEDDING_SERVICE_TIMEOUT=30
EMBEDDING_TEXT_DIM=1024
EMBEDDING_IMAGE_DIM=768
RAG_DENSE_ENABLED=false
EMBEDDING_ALLOW_DOWNLOAD=false
```

Use the actual direct Space URL, not huggingface.co/spaces/.... Store both
tokens only as backend environment secrets. The HF token authenticates to HF;
the shared key authenticates to our app. They are different credentials.
Anonymous calls have a lower quota. All requests using one backend HF identity
share that identity's quota. A 30-second timeout accommodates some queue delay,
but cold starts or long queues may still fail. Requests are not resubmitted
automatically, avoiding duplicate GPU work; timed-out remote jobs may finish.

Retain existing DATABASE_URL, chat-provider credentials, and shop configuration.
Use your existing PostgreSQL/pgvector database; Render's free database offering
is not a permanent storage guarantee. This change does not run migrations.

Deploy this code revision to Render after you push it to your connected Git repo.

## 3. Verify from a configured backend environment

```powershell
python -c "from backend.embedding_client import get_embedding_client; c=get_embedding_client(); print(c.health()); r=c.embed_text(['নীল শাড়ি', 'blue saree']); print(type(r).__name__, getattr(r, 'dimension', None), getattr(r, 'reason', None)); c.close()"
```

Expected: health status ready, EmbeddingBatch, dimension 1024. Also verify a
real JPEG using c.embed_image(image_bytes): dimension 768. These calls consume
quota. The local automated tests use mocked models/network and do not establish
real ZeroGPU compatibility, inference latency, RAM usage or retrieval accuracy.

Free quotas/queueing make this a demo deployment, not guaranteed always-on
production infrastructure. Client errors return EmbeddingFallback. Ingestion
(Phase 4), pgvector retrieval (Phase 5) and image matching (Phase 6) remain to be
implemented: enabling this client alone does not change chatbot retrieval.

## Rollback

Set EMBEDDING_SERVICE_ENABLED=false on Render and redeploy. To use the original
Docker embedding server, restore EMBEDDING_SERVICE_PROVIDER=http and its URL.
No database schema or local secrets are changed by this deployment preparation.
