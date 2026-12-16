"""Explicit, read-only retrieval checks from the Knowledge Builder."""
import logging
from typing import Annotated
from urllib.error import URLError

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from src.embedding.ollama import OllamaEmbedder
from src.config import Settings
from src.knowledge.craft import CraftDatabase
from src.knowledge.retrieval import Collection, DualRetriever, SearchHit, SearchMode, SearchRequest
from src.knowledge.screenplay import ScreenplayDatabase


router = APIRouter(prefix="/builder", tags=["builder"])
logger = logging.getLogger(__name__)


class BuilderSearchRequest(SearchRequest):
    """Keep the Writer's collection-wide research contract unchanged."""
    mode: SearchMode = "combined"
    source_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class BuilderSearchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    collection: Collection
    mode: SearchMode
    query: str
    source_sha256: str | None
    hits: list[SearchHit]


def get_builder_retriever() -> DualRetriever:
    """Use configured collections without creating tables or changing DB settings."""
    from src.builder.runtime import configured_environment

    configured = configured_environment(Settings())
    craft = configured.get("CRAFT_DSN")
    screenplays = configured.get("SCREENPLAY_DSN")
    if not craft or not screenplays:
        raise HTTPException(503, "Knowledge collection connections are not configured.")
    return DualRetriever(CraftDatabase(craft), ScreenplayDatabase(screenplays), OllamaEmbedder())


@router.post("/search", response_model=BuilderSearchResponse)
def search_knowledge(
    request: BuilderSearchRequest,
    retriever: Annotated[DualRetriever, Depends(get_builder_retriever)],
) -> BuilderSearchResponse:
    """Embed a user query locally, then retrieve complete saved passages.

    This endpoint never starts ingestion, calls a writing model, or mutates a
    collection. A source filter is applied before ranking in both vector channels.
    """
    query = SearchRequest.model_validate(request.model_dump(exclude={"source_sha256"}))
    try:
        hits = retriever.search(query, source_sha256=request.source_sha256)
    except ValueError as error:
        if str(error).startswith("Unknown taxonomy IDs"):
            raise HTTPException(422, "Unknown writing category in the retrieval request.") from error
        logger.warning("Builder retrieval failed: %s", type(error).__name__)
        raise HTTPException(503, "Retrieval could not complete. Check the collection and local embedding model.") from error
    except (OSError, URLError, psycopg.Error, RuntimeError) as error:
        logger.warning("Builder retrieval unavailable: %s", type(error).__name__)
        raise HTTPException(503, "Retrieval is unavailable. Check the database and local embedding service.") from error
    return BuilderSearchResponse(
        collection=request.collection, mode=request.mode, query=request.query,
        source_sha256=request.source_sha256, hits=hits,
    )
