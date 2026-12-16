"""Source-specific Builder retrieval stays read-only and returns source evidence."""
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.builder.search import get_builder_retriever, router
from src.knowledge.retrieval import DualRetriever, SearchHit, SearchRequest


@pytest.fixture
def search_client():
    class Retriever:
        calls = []
        error = None

        def search(self, request, *, source_sha256=None):
            self.calls.append((request, source_sha256))
            if self.error is not None:
                raise self.error
            return [SearchHit(
                collection=request.collection, passage_id="one", filename="new-source.pdf",
                start_line=12, end_exclusive=16,
                original_text="  First line.\n\nSecond line remains intact.  ",
                passage_explanation="A full source passage.",
                labels=[{"subcategory_id":"a.1", "subcategory_name":"Visual action",
                         "category_name":"Scene craft", "explanation":"Specific physical behavior."}],
                passage_rank=1, rank_score=1/61,
            )]

    retriever = Retriever()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_builder_retriever] = lambda: retriever
    with TestClient(app) as client:
        yield client, retriever


@pytest.mark.parametrize("collection", ["craft", "screenplays"])
def test_source_filter_preserves_full_text_and_provenance(search_client, collection):
    client, retriever = search_client
    response = client.post("/builder/search", json={
        "collection":collection, "query":"  visual action  ", "source_sha256":"a"*64,
    })
    assert response.status_code == 200
    result = response.json()
    assert result["collection"] == collection
    assert result["mode"] == "combined"
    assert result["query"] == "visual action"
    assert result["source_sha256"] == "a"*64
    assert result["hits"][0]["original_text"] == "  First line.\n\nSecond line remains intact.  "
    assert result["hits"][0]["filename"] == "new-source.pdf"
    assert result["hits"][0]["start_line"] == 12
    assert result["hits"][0]["labels"][0]["subcategory_id"] == "a.1"
    request, source = retriever.calls[0]
    assert type(request) is SearchRequest
    assert source == "a"*64
    assert "source_sha256" not in request.model_dump()


@pytest.mark.parametrize("patch", [
    {"collection":"any_database"}, {"mode":"generate"}, {"query":" "},
    {"source_sha256":"../../outside.pdf"}, {"source_sha256":"a"*63},
    {"limit":0}, {"limit":1000}, {"prompt":"write dialogue"},
])
def test_invalid_search_does_not_embed_or_access_data(search_client, patch):
    client, retriever = search_client
    response = client.post("/builder/search", json={"collection":"craft", "query":"action", **patch})
    assert response.status_code == 422
    assert retriever.calls == []


@pytest.mark.parametrize("mode", ["explanation", "passage", "combined"])
def test_search_mode_and_unfiltered_search_are_explicit(search_client, mode):
    client, retriever = search_client
    result = client.post("/builder/search", json={"collection":"craft", "mode":mode, "query":"action"})
    assert result.status_code == 200
    assert retriever.calls[0][0].mode == mode
    assert retriever.calls[0][1] is None


@pytest.mark.parametrize("error", [
    OSError("host=private-server password=secret"), ValueError("Embedding dimension mismatch"),
])
def test_dependency_failure_is_actionable_without_exposing_connection_details(search_client, error):
    client, retriever = search_client
    retriever.error = error
    response = client.post("/builder/search", json={"collection":"craft", "query":"action"})
    assert response.status_code == 503
    assert "embedding" in response.json()["detail"]
    assert "secret" not in response.text
    assert "private-server" not in response.text


def test_unknown_category_does_not_look_like_a_successful_empty_search(search_client):
    client, retriever = search_client
    retriever.error = ValueError("Unknown taxonomy IDs in research request")
    response = client.post("/builder/search", json={
        "collection":"craft", "query":"action", "subcategory_ids":["invalid"],
    })
    assert response.status_code == 422


def test_source_validation_happens_before_embedding():
    class Embedder:
        def embed_query(self, query):
            pytest.fail("Invalid source must not trigger local inference")

    engine = DualRetriever(SimpleNamespace(), SimpleNamespace(), Embedder())
    with pytest.raises(ValueError, match="source fingerprint"):
        engine.search(SearchRequest(collection="craft", mode="combined", query="action"), source_sha256="bad")
