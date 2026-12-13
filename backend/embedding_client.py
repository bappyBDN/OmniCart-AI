"""Resilient client for the free embedding service.

Retrieval treats an `EmbeddingFallback` as a clean signal to stay on keyword
search. No exception escapes a network failure, so a stopped embedding VM can
never take the shop offline. Query timeout defaults to 3 seconds.
"""
from __future__ import annotations

import logging
import base64
import json
import math
import threading
import time
from dataclasses import dataclass
from functools import lru_cache

import httpx

from backend.config import settings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class EmbeddingBatch:
    available: bool
    vectors: list[list[float]]
    model_name: str
    model_version: str
    dimension: int


@dataclass(frozen=True)
class EmbeddingFallback:
    available: bool
    reason: str


class _RemoteError(Exception):
    """Internal: carry a Gradio SSE error payload without leaking stack noise."""
    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class EmbeddingClient:
    def __init__(self, base_url: str = "", api_key: str = "", *, enabled: bool = True,
                 timeout: float = 3.0, max_retries: int = 2, failure_threshold: int = 3,
                 cooldown: float = 30.0, max_batch: int = 64,
                 max_image_bytes: int = 8_000_000, transport: httpx.BaseTransport | None = None,
                 provider: str = "http", hf_token: str = "", query_timeout: float | None = None):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.enabled = enabled
        self.provider = provider
        self.hf_token = hf_token
        self.timeout = max(0.1, float(timeout))
        # Interactive queries get a shorter budget than indexing batches.
        self.query_timeout = max(0.1, float(query_timeout)) if query_timeout else self.timeout
        self.max_retries = max(0, int(max_retries))
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown = max(1.0, float(cooldown))
        self.max_batch = min(16, max(1, int(max_batch))) if provider == "gradio" else max(1, int(max_batch))
        self.max_image_bytes = max(1, int(max_image_bytes))
        self._lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0
        self._last_error = ""
        self._client = httpx.Client(
            base_url=self.base_url or "http://127.0.0.1:1",
            timeout=self.timeout,
            transport=transport,
            headers={"X-API-Key": self.api_key} if self.api_key else {},
        )

    @property
    def available(self) -> bool:
        if not self.enabled or not self.base_url or not self.api_key:
            return False
        with self._lock:
            return time.monotonic() >= self._open_until

    @property
    def last_error(self) -> str:
        return self._last_error

    def close(self):
        self._client.close()

    def reset(self):
        with self._lock:
            self._failures = 0
            self._open_until = 0.0
            self._last_error = ""

    def _fallback(self, reason: str) -> EmbeddingFallback:
        self._last_error = reason
        return EmbeddingFallback(available=False, reason=reason)

    def _record_failure(self, reason: str):
        with self._lock:
            self._failures += 1
            self._last_error = reason
            if self._failures >= self.failure_threshold:
                self._open_until = time.monotonic() + self.cooldown
                log.warning("embedding circuit opened after %s failures", self._failures)

    def _record_success(self):
        with self._lock:
            self._failures = 0
            self._open_until = 0.0
            self._last_error = ""

    def _request(self, path: str, *, json_body=None, content=None, content_type=None,
                 timeout: float | None = None):
        if not self.enabled:
            return self._fallback("disabled")
        if not self.base_url or not self.api_key:
            return self._fallback("not_configured")
        with self._lock:
            if time.monotonic() < self._open_until:
                return self._fallback("circuit_open")

        budget = max(0.1, float(timeout)) if timeout else self.timeout
        if self.provider == "gradio":
            return self._gradio_request(path, json_body, content, budget)
        if self.provider != "http":
            return self._fallback("invalid_provider")

        deadline = time.monotonic() + budget
        last = "unknown"
        headers = {"Content-Type": content_type} if content_type else None
        for attempt in range(self.max_retries + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                response = self._client.request(
                    "GET" if path == "/health" else "POST",
                    path, json=json_body, content=content, headers=headers,
                    timeout=max(0.05, remaining),
                )
            except httpx.TimeoutException:
                last = "timeout"
            except httpx.HTTPError:
                last = "transport_error"
            else:
                if response.status_code == 429 or response.status_code >= 500:
                    last = f"http_{response.status_code}"
                elif response.status_code >= 400:
                    last = f"http_{response.status_code}"
                    self._record_failure(last)
                    return self._fallback(last)
                else:
                    try:
                        payload = response.json()
                        if not isinstance(payload, dict):
                            raise ValueError("Expected object")
                        return payload
                    except ValueError:
                        last = "invalid_json"
                        self._record_failure(last)
                        return self._fallback(last)
            if attempt < self.max_retries:
                pause = min(0.05 * (2 ** attempt), max(0.0, deadline - time.monotonic()))
                if pause:
                    time.sleep(pause)
        self._record_failure(last)
        return self._fallback(last)

    def _gradio_request(self, path, json_body, content, budget=None):
        """Gradio's named call API; never resubmit quota-consuming jobs."""
        name = {"/health": "health", "/embed/text": "embed_text",
                "/embed/image": "embed_image"}[path]
        data = ([] if name == "health" else
                [json_body["texts"], json_body["kind"]] if name == "embed_text" else
                [base64.b64encode(content).decode("ascii")])
        # The Space's authorize() reads x-api-key and compares it with the shared
        # EMBEDDING_API_KEY secret. Sending only Authorization made every call fail
        # with an unserialised gr.Error (hidden by show_error=False -> data: null).
        headers = {"X-API-Key": self.api_key} if self.api_key else {}
        if self.hf_token:
            headers["Authorization"] = f"Bearer {self.hf_token}"
        budget = budget or self.timeout
        deadline = time.monotonic() + budget
        try:
            response = self._client.post(f"/gradio_api/call/{name}",
                                         json={"data": data}, headers=headers,
                                         timeout=budget)
            response.raise_for_status()
            event_id = response.json()["event_id"]
            if not isinstance(event_id, str) or not event_id.isalnum():
                raise ValueError("Invalid event ID")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            with self._client.stream("GET", f"/gradio_api/call/{name}/{event_id}",
                                     headers=headers, timeout=remaining) as stream:
                stream.raise_for_status()
                event = ""
                for line in stream.iter_lines():
                    if time.monotonic() >= deadline:
                        raise TimeoutError
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        if event == "error":
                            detail = line[5:].strip()
                            raise _RemoteError(detail)
                        if event == "complete":
                            result = json.loads(line[5:])
                            if not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict):
                                raise ValueError("Invalid result")
                            return result[0]
            reason = "incomplete_response"
        except _RemoteError as exc:
            reason = f"remote_error:{exc.detail[:80]}"
        except (httpx.TimeoutException, TimeoutError):
            reason = "timeout"
        except httpx.HTTPError:
            reason = "gradio_unavailable"
        except (ValueError, KeyError, TypeError):
            reason = "invalid_gradio_response"
        self._record_failure(reason)
        return self._fallback(reason)

    def health(self, timeout: float | None = None):
        payload = self._request("/health", timeout=timeout)
        if isinstance(payload, EmbeddingFallback):
            return payload
        if payload.get("status") != "ready":
            return self._fallback("not_ready")
        self._record_success()
        return payload

    def embed_text(self, texts: list[str], kind: str = "query"):
        if not isinstance(texts, list) or not texts or len(texts) > self.max_batch:
            return self._fallback("invalid_batch")
        if kind not in ("query", "document"):
            return self._fallback("invalid_kind")
        if any(not isinstance(text, str) or not text.strip() for text in texts):
            return self._fallback("blank_text")
        payload = self._request("/embed/text", json_body={"texts": texts, "kind": kind},
                                timeout=self.query_timeout if kind == "query" else None)
        if isinstance(payload, EmbeddingFallback):
            return payload
        vectors = payload.get("vectors")
        dimension = payload.get("dimension")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            self._record_failure("invalid_vectors")
            return self._fallback("invalid_vectors")
        if not isinstance(dimension, int) or dimension <= 0:
            self._record_failure("invalid_dimension")
            return self._fallback("invalid_dimension")
        cleaned = []
        for vector in vectors:
            if not isinstance(vector, list) or len(vector) != dimension:
                self._record_failure("invalid_dimension")
                return self._fallback("invalid_dimension")
            if any(not isinstance(value, (int, float)) or not math.isfinite(float(value)) for value in vector):
                self._record_failure("invalid_vector_value")
                return self._fallback("invalid_vector_value")
            cleaned.append([float(value) for value in vector])
        self._record_success()
        return EmbeddingBatch(available=True, vectors=cleaned,
                              model_name=str(payload.get("model_name", "")),
                              model_version=str(payload.get("model_version", "")),
                              dimension=dimension)

    def embed_image(self, data: bytes, mime: str = "image/jpeg"):
        if not isinstance(data, (bytes, bytearray)) or not data:
            return self._fallback("empty_image")
        if len(data) > self.max_image_bytes:
            return self._fallback("image_too_large")
        if not isinstance(mime, str) or not mime.startswith("image/"):
            return self._fallback("invalid_mime")
        payload = self._request("/embed/image", content=bytes(data), content_type=mime)
        if isinstance(payload, EmbeddingFallback):
            return payload
        vector = payload.get("vector")
        dimension = payload.get("dimension")
        if not isinstance(vector, list) or not isinstance(dimension, int) or len(vector) != dimension:
            self._record_failure("invalid_dimension")
            return self._fallback("invalid_dimension")
        if any(not isinstance(value, (int, float)) or not math.isfinite(float(value)) for value in vector):
            self._record_failure("invalid_vector_value")
            return self._fallback("invalid_vector_value")
        self._record_success()
        return EmbeddingBatch(available=True, vectors=[[float(value) for value in vector]],
                              model_name=str(payload.get("model_name", "")),
                              model_version=str(payload.get("model_version", "")),
                              dimension=dimension)


@lru_cache(maxsize=1)
def get_embedding_client() -> EmbeddingClient:
    return EmbeddingClient(
        settings.embedding_service_url,
        settings.embedding_service_api_key,
        enabled=settings.embedding_service_enabled,
        timeout=settings.embedding_service_timeout,
        provider=settings.embedding_service_provider,
        hf_token=settings.embedding_hf_token,
        query_timeout=settings.embedding_query_timeout or None,
    )
