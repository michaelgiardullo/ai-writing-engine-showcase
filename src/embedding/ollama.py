"""Batch text embeddings through a replaceable local Ollama HTTP adapter."""
import json
import math
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from pydantic import BaseModel, ConfigDict, Field


class EmbeddingConfig(BaseModel):
    """Validate the model settings independently of application settings."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    model: str = Field(default="qwen3-embedding:0.6b", min_length=1)
    host: str = "http://127.0.0.1:11434"
    dimensions: int = Field(default=1024, gt=0)
    context_tokens: int = Field(default=32768, gt=0)
    batch_size: int = Field(default=4, gt=0, le=64)
    timeout: float = Field(default=180, gt=0)
    keep_alive_seconds: int | None = Field(default=None, ge=0, le=3600)


class OllamaEmbedder:
    """Produce vectors in input order without silently dropping source text."""

    def __init__(self, config: EmbeddingConfig | None = None):
        self.config = config or EmbeddingConfig()

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        """Call the embedding endpoint and validate its entire response."""
        c = self.config
        payload = {
            "model": c.model, "input": texts, "truncate": False,
            "options": {"num_ctx": c.context_tokens},
        }
        if c.keep_alive_seconds is not None:
            payload["keep_alive"] = c.keep_alive_seconds
        request = Request(c.host.rstrip("/") + "/api/embed",
                          data=json.dumps(payload).encode("utf-8"),
                          headers={"Content-Type": "application/json"},
                          method="POST")
        try:
            with urlopen(request, timeout=c.timeout) as response:
                raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError("Embedding response exceeds the bounded response size")
            data = json.loads(raw)
        except HTTPError as error:
            error.close()
            raise
        if not isinstance(data, dict) or data.get("model") != c.model:
            raise ValueError("Embedding response model mismatch")
        vectors = data.get("embeddings")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise ValueError("Embedding response count mismatch")
        result = []
        for vector in vectors:
            if not isinstance(vector, list) or len(vector) != c.dimensions:
                raise ValueError("Embedding dimension mismatch")
            if any(type(x) not in (int, float) or not math.isfinite(x) for x in vector):
                raise ValueError("Embedding contains invalid coordinates")
            if not any(vector):
                raise ValueError("Zero vector cannot support cosine similarity")
            result.append([float(x) for x in vector])
        return result

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Batch document text without adding a query instruction."""
        if not isinstance(texts, list) or any(
            not isinstance(t, str) or not t.strip() for t in texts
        ):
            raise ValueError("Expected a list of nonblank text strings")
        result = []
        for start in range(0, len(texts), self.config.batch_size):
            result.extend(self._embed_batch(texts[start:start + self.config.batch_size]))
        return result

    def embed_query(self, text: str) -> list[float]:
        """Apply Qwen3's retrieval instruction to a search query only."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Query must be nonblank text")
        instruction = (
            "Instruct: Given a creative writing question or scene brief, "
            "retrieve relevant writing techniques and screenplay examples.\n"
            "Query: " + text
        )
        return self.embed_documents([instruction])[0]
