"""Resilience tests for the main app's embedding HTTP client."""
import json

import httpx
import pytest

from backend.embedding_client import EmbeddingBatch, EmbeddingClient, EmbeddingFallback


def transport(handler):
    return httpx.MockTransport(handler)


def test_successful_text_embedding_parses_vectors_and_headers():
    seen = {}

    def handler(request):
        seen["key"] = request.headers.get("x-api-key")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "vectors": [[0.6, 0.8]], "dimension": 2, "kind": "query",
            "model_name": "BAAI/bge-m3", "model_version": "main",
        })

    client = EmbeddingClient("http://embed", "secret", transport=transport(handler))
    result = client.embed_text(["nil kurti"])
    assert isinstance(result, EmbeddingBatch) and result.available
    assert result.vectors == [[0.6, 0.8]]
    assert result.dimension == 2 and result.model_name == "BAAI/bge-m3"
    assert seen["key"] == "secret" and seen["body"]["kind"] == "query"
    client.close()


def test_http_500_is_retried_and_then_degrades_to_keyword_search():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(500, json={"detail": "down"})

    client = EmbeddingClient("http://embed", "secret", max_retries=2,
                             failure_threshold=5, transport=transport(handler))
    result = client.embed_text(["nil kurti"])
    assert isinstance(result, EmbeddingFallback) and not result.available
    assert result.reason == "http_500"
    assert len(calls) == 3
    assert "http_500" in client.last_error
    client.close()


def test_circuit_breaker_stops_calling_a_dead_service():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503)

    client = EmbeddingClient("http://embed", "secret", max_retries=0,
                             failure_threshold=1, cooldown=60, transport=transport(handler))
    first = client.embed_text(["nil kurti"])
    second = client.embed_text(["nil kurti"])
    assert isinstance(first, EmbeddingFallback) and first.reason == "http_503"
    assert isinstance(second, EmbeddingFallback) and second.reason == "circuit_open"
    assert len(calls) == 1
    client.reset()
    assert client.available is True
    client.close()


def test_timeout_never_escapes_as_an_exception():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    client = EmbeddingClient("http://embed", "secret", max_retries=0,
                             failure_threshold=5, transport=transport(handler))
    result = client.embed_text(["nil kurti"])
    assert isinstance(result, EmbeddingFallback) and result.reason == "timeout"
    client.close()


def test_invalid_vector_dimension_is_rejected():
    def handler(request):
        return httpx.Response(200, json={
            "vectors": [[1.0, 2.0, 3.0]], "dimension": 2, "model_name": "x", "model_version": "1",
        })

    client = EmbeddingClient("http://embed", "secret", failure_threshold=5, transport=transport(handler))
    result = client.embed_text(["nil kurti"])
    assert isinstance(result, EmbeddingFallback) and result.reason == "invalid_dimension"
    client.close()


def test_image_embedding_and_size_validation():
    seen = {}

    def handler(request):
        seen["type"] = request.headers.get("content-type")
        seen["bytes"] = request.content
        return httpx.Response(200, json={
            "vector": [0.0, 1.0], "dimension": 2, "model_name": "siglip", "model_version": "main",
        })

    client = EmbeddingClient("http://embed", "secret", max_image_bytes=4, transport=transport(handler))
    result = client.embed_image(b"abcd", "image/png")
    assert isinstance(result, EmbeddingBatch)
    assert result.vectors == [[0.0, 1.0]]
    assert seen == {"type": "image/png", "bytes": b"abcd"}
    too_big = client.embed_image(b"abcde", "image/png")
    assert isinstance(too_big, EmbeddingFallback) and too_big.reason == "image_too_large"
    client.close()


def test_disabled_or_unconfigured_client_returns_a_fallback():
    disabled = EmbeddingClient("http://embed", "secret", enabled=False)
    assert disabled.embed_text(["x"]).reason == "disabled"
    unconfigured = EmbeddingClient("", "")
    assert unconfigured.embed_text(["x"]).reason == "not_configured"
    disabled.close()
    unconfigured.close()


def test_http_health_uses_get():
    def handler(request):
        assert request.method == "GET"
        return httpx.Response(200, json={"status": "ready"})
    client = EmbeddingClient("http://embed", "secret", transport=transport(handler))
    assert client.health()["status"] == "ready"
    client.close()


@pytest.mark.parametrize("operation", ["text", "image", "health"])
def test_gradio_call_protocol_and_auth(operation):
    calls = []
    payload = {"status": "ready", "vectors": [[0.0, 1.0]], "vector": [0.0, 1.0],
               "dimension": 2, "model_name": "test", "model_version": "fixed"}
    def handler(request):
        calls.append(request)
        assert request.headers["x-api-key"] == "shared"
        assert request.headers["authorization"] == "Bearer hf-test"
        if request.method == "POST":
            data = json.loads(request.content)["data"]
            assert data == {"text": [["নীল শাড়ি"], "query"],
                            "image": ["YWJj"], "health": []}[operation]
            return httpx.Response(200, json={"event_id": "abc123"})
        return httpx.Response(200, text="event: heartbeat\ndata: null\n\nevent: complete\ndata: "
                              + json.dumps([payload]) + "\n\n")
    client = EmbeddingClient("http://embed", "shared", provider="gradio", hf_token="hf-test",
                             transport=transport(handler))
    result = (client.embed_text(["নীল শাড়ি"]) if operation == "text" else
              client.embed_image(b"abc") if operation == "image" else client.health())
    assert result == payload if operation == "health" else isinstance(result, EmbeddingBatch)
    assert len(calls) == 2
    client.close()


@pytest.mark.parametrize("failure", ["quota", "timeout", "malformed", "invalid_vector"])
def test_gradio_failure_is_fallback_without_job_resubmission(failure):
    posts = []
    def handler(request):
        if request.method == "POST":
            posts.append(1)
            return httpx.Response(200, json={"event_id": "abc"})
        if failure == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        body = {"quota": 'event: error\ndata: "quota exceeded"\n\n',
                "malformed": 'event: complete\ndata: null\n\n',
                "invalid_vector": 'event: complete\ndata: [{"vectors": [[1]], "dimension": 2}]\n\n'}
        return httpx.Response(200, text=body[failure])
    client = EmbeddingClient("http://embed", "shared", provider="gradio",
                             transport=transport(handler), failure_threshold=1)
    assert isinstance(client.embed_text(["hello"]), EmbeddingFallback)
    assert client.embed_text(["again"]).reason == "circuit_open"
    assert len(posts) == 1
    client.close()


def test_query_uses_its_own_short_timeout_budget():
    seen = []

    def handler(request):
        seen.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={"vectors": [[1.0, 0.0]], "dimension": 2})

    client = EmbeddingClient("http://embed", "secret", timeout=30, query_timeout=4,
                             transport=transport(handler))
    client.embed_text(["blue saree"], kind="query")
    client.embed_text(["blue saree"], kind="document")
    assert seen[0] <= 4 and seen[1] > 4
    client.close()


def test_adapter_rejects_vectors_from_a_different_model_dimension():
    from backend.embedding_adapter import ServiceEmbeddings

    def handler(request):
        return httpx.Response(200, json={"vectors": [[0.6, 0.8]], "dimension": 2})

    client = EmbeddingClient("http://embed", "secret", transport=transport(handler))
    with pytest.raises(RuntimeError, match="dimension"):
        ServiceEmbeddings(client, expected_dim=1024).embed_query("নীল শাড়ি")
    assert ServiceEmbeddings(client, expected_dim=2).embed_query("নীল শাড়ি") == [0.6, 0.8]
    client.close()
