"""Read-only dual-vector retrieval over the existing two knowledge databases."""
from typing import Literal
import re
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from typing import Annotated
from psycopg import sql
from src.knowledge.database import vector_literal

Collection = Literal["craft", "screenplays"]
SearchMode = Literal["explanation", "passage", "combined"]


class SearchRequest(BaseModel):
    """Gemma selects a collection, semantic query and optional real taxonomy IDs."""
    model_config = ConfigDict(extra="forbid")
    collection: Collection
    mode: SearchMode
    query: Annotated[str, StringConstraints(strip_whitespace=True,min_length=3,max_length=2000)]
    subcategory_ids: list[str] = Field(default_factory=list,max_length=20)
    limit: int = Field(default=5,ge=1,le=10,strict=True)


class TaxonomyEntry(BaseModel):
    category_id: str
    category_name: str
    subcategory_id: str
    subcategory_name: str


class PassageLabel(BaseModel):
    subcategory_id: str
    subcategory_name: str
    category_name: str
    explanation: str


class SearchHit(BaseModel):
    collection: Collection
    passage_id: str
    filename: str
    start_line: int
    end_exclusive: int
    original_text: str
    passage_explanation: str
    labels: list[PassageLabel]
    explanation_rank: int | None = None
    passage_rank: int | None = None
    explanation_similarity: float | None = None
    passage_similarity: float | None = None
    rank_score: float


def reciprocal_rank_fusion(explanation, passage, limit):
    """Combine ranks, not incomparable raw similarity scores; deduplicate passage IDs."""
    hits = {}
    for channel, rows in (("explanation",explanation),("passage",passage)):
        for rank,row in enumerate(rows,1):
            key=row["passage_id"]
            item=hits.setdefault(key,{"passage_id":key,"rank_score":0.0})
            if channel+"_rank" in item:
                continue
            item[channel+"_rank"]=rank
            item[channel+"_similarity"]=float(row["similarity"])
            item["rank_score"]+=1/(60+rank)
    return sorted(hits.values(),key=lambda r:(-r["rank_score"],r["passage_id"]))[:limit]


class DualRetriever:
    def __init__(self, craft, screenplays, embedder):
        self.databases={"craft":craft,"screenplays":screenplays}
        self.embedder=embedder

    def taxonomy(self, collection: Collection):
        with self.databases[collection].connect() as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            return [TaxonomyEntry.model_validate(r) for r in conn.execute(
                "SELECT * FROM taxonomy ORDER BY category_id,subcategory_id")]

    @staticmethod
    def _check_source(source_sha256):
        if source_sha256 is not None and (
            not isinstance(source_sha256, str)
            or re.fullmatch(r"[a-f0-9]{64}", source_sha256) is None
        ):
            raise ValueError("Invalid source fingerprint")

    def search(self, request: SearchRequest, *, source_sha256: str | None = None):
        """Search the collection, optionally restricting both channels to one source.

        The optional source restriction is used by Builder verification. Writer
        research keeps its existing request contract and searches the collection.
        """
        self._check_source(source_sha256)
        valid={t.subcategory_id for t in self.taxonomy(request.collection)}
        if set(request.subcategory_ids)-valid:
            raise ValueError("Unknown taxonomy IDs in research request")
        vector=self.embedder.embed_query(request.query)
        return self.search_vector(request,vector,source_sha256=source_sha256)

    def search_vector(self, request, vector, *, source_sha256: str | None = None, require_both=False):
        """Rank all eligible distinct passages, then fetch text only for selected hits."""
        self._check_source(source_sha256)
        prefix="craft" if request.collection=="craft" else "screenplay"
        knowledge=sql.Identifier(prefix+"_knowledge")
        vectors=sql.Identifier(prefix+"_passage_vectors")
        docs=sql.Identifier(prefix+"_documents")
        model=self.embedder.config.model
        labels=request.subcategory_ids
        depth=max(20,request.limit*4)
        literal=vector_literal(vector)
        with self.databases[request.collection].connect() as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            approved={r["subcategory_id"] for r in conn.execute("SELECT subcategory_id FROM taxonomy")}
            if set(labels)-approved:
                raise ValueError("Unknown taxonomy IDs")
            explanation=[]
            passage=[]
            source_params = () if source_sha256 is None else (source_sha256,)
            explanation_source = sql.SQL("") if source_sha256 is None else sql.SQL(
                "AND k.document_id IN (SELECT document_id FROM {} WHERE source_sha256=%s)"
            ).format(docs)
            passage_source = sql.SQL("") if source_sha256 is None else sql.SQL(
                "AND v.document_id IN (SELECT document_id FROM {} WHERE source_sha256=%s)"
            ).format(docs)
            if request.mode in ("explanation","combined"):
                explanation=conn.execute(sql.SQL("""
                    SELECT k.passage_id, max(1-(k.embedding <=> %s::vector)) AS similarity
                    FROM {} k WHERE k.embedding_model=%s AND k.embedding IS NOT NULL
                    AND (cardinality(%s::text[])=0 OR k.subcategory_id=ANY(%s::text[]))
                    {}
                    GROUP BY k.passage_id ORDER BY similarity DESC,k.passage_id LIMIT %s
                """).format(knowledge,explanation_source),
                    (literal,model,labels,labels,*source_params,depth)).fetchall()
            if request.mode in ("passage","combined"):
                passage=conn.execute(sql.SQL("""
                    SELECT v.passage_id,1-(v.embedding <=> %s::vector) AS similarity
                    FROM {} v WHERE v.embedding_model=%s AND EXISTS (
                        SELECT 1 FROM {} k WHERE k.passage_id=v.passage_id
                        AND k.document_id=v.document_id AND k.text_sha256=v.text_sha256
                        AND (cardinality(%s::text[])=0 OR k.subcategory_id=ANY(%s::text[])))
                    {}
                    ORDER BY similarity DESC,v.passage_id LIMIT %s
                """).format(vectors,knowledge,passage_source),
                    (literal,model,labels,labels,*source_params,depth)).fetchall()
            if require_both and (not explanation or not passage):
                raise RuntimeError(f"Missing {request.collection} explanation or original vectors for {model}.")
            ranking=reciprocal_rank_fusion(explanation,passage,request.limit)
            results=[]
            for ranked in ranking:
                row=conn.execute(sql.SQL("""SELECT k.passage_id,d.filename,k.start_line,
                    k.end_exclusive,k.original_text,k.passage_explanation
                    FROM {} k JOIN {} d USING(document_id)
                    WHERE k.passage_id=%s ORDER BY k.subcategory_rank LIMIT 1
                """).format(knowledge,docs),(ranked["passage_id"],)).fetchone()
                if row is None:
                    raise RuntimeError("Retrieved passage no longer exists")
                row["original_text"]=bytes(row["original_text"]).decode("utf-8")
                label_rows=conn.execute(sql.SQL("""SELECT k.subcategory_id,t.subcategory_name,
                    t.category_name,k.subcategory_explanation AS explanation
                    FROM {} k JOIN taxonomy t USING(subcategory_id)
                    WHERE k.passage_id=%s ORDER BY k.subcategory_rank
                """).format(knowledge),(ranked["passage_id"],)).fetchall()
                results.append(SearchHit.model_validate(dict(row)|ranked|{
                    "collection":request.collection,"labels":label_rows}))
            return results
