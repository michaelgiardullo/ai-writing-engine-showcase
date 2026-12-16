"""Validate the HTTP adapter without requiring a running model."""
import io
import json
from unittest.mock import patch

import pytest

from src.embedding.ollama import EmbeddingConfig, OllamaEmbedder


def test_batches_preserve_order_and_disable_truncation():
    engine = OllamaEmbedder(EmbeddingConfig(dimensions=2, batch_size=2))
    payloads = []

    def fake(request, timeout):
        body = json.loads(request.data)
        payloads.append(body)
        assert request.full_url.endswith("/api/embed")
        assert body["truncate"] is False
        assert body["options"]["num_ctx"] == 32768
        return io.BytesIO(json.dumps({"model": body["model"], "embeddings":
            [[float(t), 1.0] for t in body["input"]]}).encode())

    with patch("src.embedding.ollama.urlopen", fake):
        assert engine.embed_documents(["1", "2", "3"]) == [[1, 1], [2, 1], [3, 1]]
    assert len(payloads) == 2


@pytest.mark.parametrize("vectors", [[], [[1]], [[0, 0]], [[float("nan"), 1]], [[True, 1]], [[1, 2], [2, 3]]])
def test_invalid_vectors_rejected(vectors):
    engine = OllamaEmbedder(EmbeddingConfig(dimensions=2))
    response = {"model": engine.config.model, "embeddings": vectors}
    with patch("src.embedding.ollama.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
        with pytest.raises(ValueError):
            engine.embed_documents(["test"])


def test_wrong_model_rejected():
    engine = OllamaEmbedder(EmbeddingConfig(dimensions=2))
    with patch("src.embedding.ollama.urlopen", return_value=io.BytesIO(b'{"model":"wrong","embeddings":[[1,2]]}')):
        with pytest.raises(ValueError, match="model mismatch"):
            engine.embed_documents(["test"])


def test_query_instruction():
    engine = OllamaEmbedder(EmbeddingConfig(dimensions=2))
    with patch.object(engine, "_embed_batch", return_value=[[1, 2]]) as call:
        assert engine.embed_query("subtext") == [1, 2]
        assert call.call_args.args[0][0].endswith("\nQuery: subtext")
        assert call.call_args.args[0][0].startswith("Instruct:")


def test_empty_and_blank_inputs():
    engine = OllamaEmbedder()
    with patch.object(engine, "_embed_batch") as call:
        assert engine.embed_documents([]) == []
        with pytest.raises(ValueError):
            engine.embed_documents(["valid", " "])
        with pytest.raises(ValueError):
            engine.embed_query("")
        call.assert_not_called()


def test_invalid_config():
    with pytest.raises(ValueError):
        EmbeddingConfig(dimensions=0)


def test_writer_embedding_release_and_bounded_response_cleanup():
    engine = OllamaEmbedder(EmbeddingConfig(dimensions=2, context_tokens=4096, keep_alive_seconds=0))
    response = io.BytesIO(json.dumps({"model": engine.config.model, "embeddings": [[1, 2]]}).encode())

    def fake(request, timeout):
        payload = json.loads(request.data)
        assert payload["keep_alive"] == 0
        assert payload["options"]["num_ctx"] == 4096
        return response

    with patch("src.embedding.ollama.urlopen", side_effect=fake):
        assert engine.embed_query("character conceals a fact") == [1, 2]
    assert response.closed
    oversized = io.BytesIO(b" " * (4 * 1024 * 1024 + 1))
    with patch("src.embedding.ollama.urlopen", return_value=oversized):
        with pytest.raises(ValueError, match="bounded response size"):
            engine.embed_query("subtext")
    assert oversized.closed
