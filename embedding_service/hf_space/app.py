"""Copy this file to the Space root, alongside the embedding_service package."""
import base64
import binascii
import hmac
import os

# Import spaces before torch/model libraries to enable ZeroGPU CUDA emulation.
import spaces
import gradio as gr

os.environ.setdefault("EMBEDDING_ALLOW_DOWNLOAD", "true")
from embedding_service.config import ServiceSettings
from embedding_service.runtime import ImageBackend, TextBackend

settings = ServiceSettings()
if not settings.api_key:
    raise RuntimeError("Set the EMBEDDING_API_KEY Space secret before starting")

# ZeroGPU requires CUDA placement at startup, outside decorated functions.
text_backend = TextBackend(settings, device="cuda")
image_backend = ImageBackend(settings, device="cuda")


def authorize(request):
    supplied = request.headers.get("x-api-key", "")
    if not hmac.compare_digest(supplied.encode(), settings.api_key.encode()):
        raise gr.Error("Unauthorized")


@spaces.GPU(duration=20)
def text_gpu(texts, kind):
    return text_backend.embed(texts, kind)


@spaces.GPU(duration=10)
def image_gpu(data):
    return image_backend.embed(data)


def embed_text(texts, kind, request: gr.Request):
    authorize(request)
    if (kind not in ("query", "document") or not isinstance(texts, list)
            or not 1 <= len(texts) <= 16
            or any(not isinstance(t, str) or not t.strip()
                   or len(t) > settings.max_text_chars for t in texts)):
        raise gr.Error("Invalid text batch (maximum 16 items)")
    return {"vectors": text_gpu(texts, kind), "dimension": settings.text_dim,
            "model_name": settings.text_model, "model_version": settings.text_revision}


def embed_image(encoded, request: gr.Request):
    authorize(request)
    if not isinstance(encoded, str) or len(encoded) > 4 * ((settings.max_image_bytes + 2) // 3):
        raise gr.Error("Invalid image size")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise gr.Error("Invalid image encoding") from None
    if not data or len(data) > settings.max_image_bytes:
        raise gr.Error("Invalid image size")
    return {"vector": image_gpu(data), "dimension": settings.image_dim,
            "model_name": settings.image_model, "model_version": settings.image_revision}


def health(request: gr.Request):
    authorize(request)
    return {"status": "ready", "models": settings.model_info()}


with gr.Blocks(analytics_enabled=False) as demo:
    gr.Markdown("# OmniCart embedding service\nAuthenticated backend API; free-tier quotas apply.")
    texts = gr.JSON(visible=False)
    kind = gr.Textbox(value="query", visible=False)
    image = gr.Textbox(visible=False)
    output = gr.JSON(visible=False)
    gr.Button(visible=False).click(embed_text, [texts, kind], output,
                                   api_name="embed_text", concurrency_id="inference")
    gr.Button(visible=False).click(embed_image, image, output,
                                   api_name="embed_image", concurrency_id="inference")
    gr.Button(visible=False).click(health, None, output, api_name="health")

demo.queue(max_size=8, default_concurrency_limit=1)
if __name__ == "__main__":
    demo.launch(show_error=False)
