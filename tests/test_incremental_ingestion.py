import os
from types import SimpleNamespace
import pytest
from src.knowledge.incremental import IncrementalIngestor, IngestionDocument
from src.knowledge.records import KnowledgePassage, digest
from src.knowledge.craft import CraftDatabase
from src.knowledge.screenplay import ScreenplayDatabase
from src.knowledge.screenplay_metadata import FilmMetadata


class FakeEmbedder:
    config = SimpleNamespace(model="qwen3-embedding:0.6b", batch_size=1)

    def __init__(self):
        self.calls = 0
        self.fail_after = None

    def embed_documents(self, texts):
        if self.fail_after == self.calls:
            raise RuntimeError("interrupted")
        self.calls += len(texts)
        return [[1.0] + [0.0]*1023 for _ in texts]


@pytest.mark.parametrize("collection", ["craft","screenplays"])
@pytest.mark.skipif(not os.environ.get("KNOWLEDGE_TEST_DSN"), reason="Needs isolated PostgreSQL")
def test_incremental_append_and_resume(collection):
    # Separate schema for each test; no mutation of existing test data.
    import uuid
    from psycopg.conninfo import make_conninfo
    db_type = CraftDatabase if collection == "craft" else ScreenplayDatabase
    base = db_type(os.environ["KNOWLEDGE_TEST_DSN"])
    schema = "incremental_" + uuid.uuid4().hex
    with base.connect() as conn:
        conn.execute("CREATE SCHEMA " + schema)
    db = db_type(make_conninfo(base.dsn, options="-c search_path=" + schema + ",public"))
    db.initialize()
    taxonomy = [("dialogue","Dialogue","dialogue.01","Voice"),("dialogue","Dialogue","dialogue.02","Rhythm")]
    engine = FakeEmbedder()
    ingestor = IncrementalIngestor(db,engine,taxonomy)
    def source(name, sha):
        doc = IngestionDocument(collection=collection,filename=name,source_sha256=sha,page_count=1,
            film=None if collection=="craft" else FilmMetadata(title=name,genre=["Drama"],release_year=2000))
        text="Original\x00" + name
        p=KnowledgePassage(collection=collection,source=name,source_sha256=sha,start=1,end_exclusive=2,
            start_page_line=(1,1),end_exclusive_page_line=None,text=text,text_sha256=digest(text),
            reason="Reason",labels=[{"id":"dialogue.01","reason":"Voice example"},
                                    {"id":"dialogue.02","reason":"Rhythm example"}])
        return doc,[p]
    a,pa=source("first.pdf","a"*64)
    b,pb=source("second.pdf","b"*64)
    first=ingestor.ingest(a,pa)
    assert first.new_embeddings==2
    assert first.new_passage_embeddings==1
    engine.fail_after=4
    with pytest.raises(RuntimeError):
        ingestor.ingest(b,pb)
    engine.fail_after=None
    second=ingestor.ingest(b,pb)
    assert (second.new_embeddings,second.reused_embeddings)==(1,1)
    assert ingestor.ingest(a,pa).new_embeddings==0
    assert ingestor.ingest(b,pb).new_embeddings==0
    assert engine.calls==6
    assert second.new_passage_embeddings==1
    from src.knowledge.passage_vectors import PassageVectors
    vectors=PassageVectors(db,collection)
    assert vectors.backfill(engine)==(0,2)
    assert engine.calls==6
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM "+vectors.prefix+"_passage_vectors").fetchone()["n"]==2
    rows=db.search(["dialogue.01"],[1]+[0]*1023)
    assert len(rows)==2
    assert {db.get_passage(r["knowledge_id"])["original_text"] for r in rows}=={pa[0].text,pb[0].text}
    c,pc=source("renamed.pdf","a"*64)
    with pytest.raises(ValueError,match="already exists"):
        ingestor.ingest(c,pc)
