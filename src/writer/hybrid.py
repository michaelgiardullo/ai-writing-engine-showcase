"""Read-only retrieval shared by the production writer and the scene coach."""
from itertools import zip_longest
from urllib.error import URLError

from src.embedding.ollama import EmbeddingConfig, OllamaEmbedder
from src.knowledge.retrieval import DualRetriever, SearchRequest
from src.writer.compose_ai import ComposeSearch, PostgresPassageSearch


class SearchUnavailable(RuntimeError):
    pass


def interleave(groups):
    for rows in zip_longest(*groups):
        for row in rows:
            if row is not None:
                yield row


class HybridSearch:
    """Keep precise phrase matches and semantic analogues in independent ranked groups."""

    def __init__(self, craft, screenplays):
        self.lexical = PostgresPassageSearch(craft, screenplays)
        self.semantic = DualRetriever(
            self.lexical.databases["craft"], self.lexical.databases["screenplays"],
            OllamaEmbedder(EmbeddingConfig(context_tokens=4096, keep_alive_seconds=60)))

    def discover(self, searches, limit, *, drafting=False):
        # A long outline generates many adjacent word pairs. Embed its underlying
        # sections once, never each of those pairs or a PostgreSQL OR expression.
        concepts = {}
        for item in searches:
            if drafting and item.query == item.purpose:
                continue
            query = item.purpose.strip()
            if len(query) >= 3:
                concepts.setdefault((item.collection, query), None)
        vectors = {}
        groups = []
        for collection, query in concepts:
            if query not in vectors:
                try:
                    vectors[query] = self.semantic.embedder.embed_query(query)
                except (URLError, OSError, ValueError) as exc:
                    raise SearchUnavailable(
                        "Cannot embed searches. Check that Ollama is running with "
                        "qwen3-embedding:0.6b available, then retry.") from exc
            request = SearchRequest(collection=collection, query=query, mode="combined", limit=10)
            hits = self.semantic.search_vector(request, vectors[query], require_both=True)
            if not hits:
                raise SearchUnavailable(f"No semantic results in {collection}. Check the embedding indexes.")
            rows = []
            for hit in hits:
                row = hit.model_dump(exclude={"labels"})
                row["taxonomy_labels"] = [
                    label.category_name + " / " + label.subcategory_name for label in hit.labels]
                rows.append(row)
            groups.append((ComposeSearch(collection=collection, query=query, purpose=query),
                           rows, "dual_vector"))
        if {item.collection for item, _, _ in groups} != {"craft", "screenplays"}:
            raise SearchUnavailable("Both collections need a semantic query. Check the scene outline.")
        lexical = self.lexical.search_many(searches, limit=limit)
        if len(lexical) != len(searches):
            raise ValueError("Incomplete full-text results.")
        return groups + [(item, rows, "full_text") for item, rows in zip(searches, lexical)]
