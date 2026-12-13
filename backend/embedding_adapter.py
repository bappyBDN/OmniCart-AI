"""Adapt the resilient embedding HTTP client to the retrieval interface.

`HybridRetriever` expects an object with `embed_query(text)` and
`embed_documents(texts)`. This adapter keeps that contract while routing the
actual vectors through the standalone service (Hugging Face ZeroGPU Space or the
local Docker service). Every failure is raised so the caller's existing
exception handling can degrade to lexical retrieval instead of crashing.
"""
from __future__ import annotations

from backend.embedding_client import EmbeddingBatch, EmbeddingClient, EmbeddingFallback


class ServiceEmbeddings:
    """Thin adapter over :class:`EmbeddingClient` for the dense RAG path."""

    def __init__(self, client: EmbeddingClient, expected_dim: int | None = None):
        self.client = client
        self.expected_dim = expected_dim

    def _check(self, batch: EmbeddingBatch) -> EmbeddingBatch:
        # Vectors from a different model (e.g. the Space was redeployed with
        # another checkpoint) must never be mixed into the same index.
        if self.expected_dim and batch.dimension != self.expected_dim:
            raise RuntimeError(f"embedding dimension {batch.dimension} != configured {self.expected_dim}")
        return batch

    @property
    def batch_size(self) -> int:
        return max(1, int(self.client.max_batch))

    def embed_query(self, text: str) -> list[float]:
        result = self.client.embed_text([text], kind="query")
        if isinstance(result, EmbeddingFallback) or not result.vectors:
            raise RuntimeError(f"query embedding unavailable: {getattr(result, 'reason', 'empty')}")
        return self._check(result).vectors[0]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        size = self.batch_size
        for start in range(0, len(texts), size):
            batch = texts[start:start + size]
            result = self.client.embed_text(batch, kind="document")
            if isinstance(result, EmbeddingFallback):
                raise RuntimeError(f"document embedding unavailable: {result.reason}")
            vectors.extend(self._check(result).vectors)
        return vectors
