"""Document-scoped ingestion shared by both knowledge collections."""
from collections.abc import Callable
from pydantic import BaseModel, ConfigDict, Field
from psycopg import sql

from src.knowledge.records import KnowledgePassage, digest, identity
from src.knowledge.craft import CraftDatabase, CraftRow
from src.knowledge.screenplay import ScreenplayDatabase, ScreenplayRow
from src.knowledge.screenplay_metadata import FilmMetadata
from src.classification.schemas import Collection
from src.knowledge.passage_vectors import PassageVectors


class IngestionDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    collection: Collection
    filename: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    page_count: int = Field(gt=0)
    film: FilmMetadata | None = None


class IngestionResult(BaseModel):
    document_id: str
    passages: int
    knowledge_rows: int
    new_embeddings: int
    reused_embeddings: int
    new_passage_embeddings: int = 0
    reused_passage_embeddings: int = 0


class IncrementalIngestor:
    """Accept validated passages, preserve prior documents, resume missing vectors."""

    def __init__(self, database, embedder, taxonomy):
        self.database = database
        self.embedder = embedder
        self.taxonomy = list(taxonomy)

    def ingest(self, document: IngestionDocument, passages: list[KnowledgePassage],
               progress: Callable[[int, int], None] | None = None) -> IngestionResult:
        craft = document.collection == "craft"
        expected_type = CraftDatabase if craft else ScreenplayDatabase
        if not isinstance(self.database, expected_type):
            raise ValueError("Wrong collection database")
        if craft == (document.film is not None):
            raise ValueError("Film metadata required only for screenplays")
        document_id = identity([document.collection, document.filename, document.source_sha256])
        if not passages or any(p.document_id != document_id for p in passages):
            raise ValueError("Missing passages or mismatched document")
        if any(p.start_page_line[0] > document.page_count for p in passages):
            raise ValueError("Passage outside source pages")
        ids = {t[2] for t in self.taxonomy}
        if any(label.id not in ids for p in passages for label in p.labels):
            raise ValueError("Unknown taxonomy label")
        row_type = CraftRow if craft else ScreenplayRow
        rows = [r for p in passages for r in row_type.from_passage(p)]
        expected = {r.knowledge_id: r for r in rows}
        if len(expected) != len(rows):
            raise ValueError("Duplicate knowledge identity")
        prefix = "craft" if craft else "screenplay"
        docs = sql.Identifier(prefix + "_documents")
        knowledge = sql.Identifier(prefix + "_knowledge")
        model = self.embedder.config.model
        if craft:
            doc = (document_id, document.filename, document.page_count, document.source_sha256)
        else:
            f = document.film
            doc = (document_id, document.filename, f.title, f.genre, f.release_year,
                   document.page_count, document.source_sha256)

        # Serialize this collection's imports across worker processes. A crash releases the lock.
        # Existing schemas must already have been initialized by the application.
        with self.database.connect() as lock:
            lock.execute("SELECT pg_advisory_lock(hashtext(%s))", (prefix + "_incremental",))
            with self.database.connect() as conn:
                duplicates = conn.execute(sql.SQL(
                    "SELECT document_id FROM {} WHERE source_sha256=%s AND document_id<>%s"
                ).format(docs), (document.source_sha256, document_id)).fetchall()
                if duplicates:
                    raise ValueError("Source content already exists under another filename")
                current = conn.execute(sql.SQL(
                    "SELECT * FROM {} WHERE document_id=%s"
                ).format(docs), (document_id,)).fetchone()
                if current:
                    fields = ("document_id","filename","page_count","source_sha256") if craft else (
                        "document_id","filename","title","genre","release_year","page_count","source_sha256")
                    if tuple(current[k] for k in fields) != doc:
                        raise ValueError("Existing document metadata differs")
                existing_taxonomy = conn.execute("SELECT * FROM taxonomy").fetchall()
                approved = {t[2]: tuple(t) for t in self.taxonomy}
                for t in existing_taxonomy:
                    if approved.get(t["subcategory_id"]) != tuple(t[k] for k in
                        ("category_id","category_name","subcategory_id","subcategory_name")):
                        raise ValueError("Existing taxonomy differs")
            def read_rows():
                with self.database.connect() as conn:
                    return conn.execute(sql.SQL(
                        "SELECT *, embedding IS NOT NULL AS has_vector FROM {} WHERE document_id=%s"
                    ).format(knowledge), (document_id,)).fetchall()

            def check(saved, require_complete=False):
                for r in saved:
                    item = expected.get(r["knowledge_id"])
                    if item is None:
                        raise ValueError("Existing document has unexpected knowledge rows")
                    if bytes(r["original_text"]).decode("utf-8") != item.original_text or any(
                        r[k] != getattr(item,k) for k in (
                            "passage_id","document_id","subcategory_id","subcategory_rank",
                            "subcategory_explanation","passage_explanation","start_line",
                            "end_exclusive","text_sha256")):
                        raise ValueError("Existing classification differs; explicit migration required")
                if require_complete and {r["knowledge_id"] for r in saved} != expected.keys():
                    raise ValueError("Incomplete document")

            saved = read_rows()
            check(saved)
            if len(saved) != len(rows):
                self.database.ingest(doc, self.taxonomy, rows)
            saved = read_rows()
            check(saved, True)
            done = {r["knowledge_id"] for r in saved if r["has_vector"] and
                    r["embedding_model"] == model and
                    r["embedding_input_sha256"] == digest(expected[r["knowledge_id"]].subcategory_explanation)}
            reused = len(done)
            passage_count = len({r.passage_id for r in rows})
            total_vectors = len(rows) + passage_count
            pending = [r for r in rows if r.knowledge_id not in done]
            if progress:
                progress(len(done), total_vectors)
            size = self.embedder.config.batch_size
            for offset in range(0, len(pending), size):
                batch = pending[offset:offset+size]
                vectors = self.embedder.embed_documents([r.subcategory_explanation for r in batch])
                self.database.store_embeddings(batch, vectors, model)
                done.update(r.knowledge_id for r in batch)
                if progress:
                    progress(len(done), total_vectors)
            saved = read_rows()
            check(saved, True)
            if any(not r["has_vector"] or r["embedding_model"] != model or
                   r["embedding_input_sha256"] != digest(expected[r["knowledge_id"]].subcategory_explanation)
                   for r in saved):
                raise ValueError("Embedding verification failed")
            new_passages,reused_passages = PassageVectors(self.database,document.collection).backfill(
                self.embedder, document_id,
                progress=(lambda done,total: progress(len(rows)+done,total_vectors)) if progress else None,
                lock_held=True)
            return IngestionResult(document_id=document_id, passages=passage_count,
                knowledge_rows=len(rows), new_embeddings=len(pending), reused_embeddings=reused,
                new_passage_embeddings=new_passages,reused_passage_embeddings=reused_passages)
