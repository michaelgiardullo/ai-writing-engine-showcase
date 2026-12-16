import os
import pytest

from src.knowledge.database import KnowledgeDatabase, vector_literal
from src.knowledge.records import KnowledgePassage, digest

def test_vector_literal():
    assert vector_literal([1]+[0]*1023).startswith("[1.0,")
    for bad in ([0]*1024, [1], [float("nan")]+[0]*1023):
        with pytest.raises(ValueError):
            vector_literal(bad)

@pytest.mark.skipif(not os.environ.get("KNOWLEDGE_TEST_DSN"), reason="Requires isolated PostgreSQL test database")
def test_real_database():
    db=KnowledgeDatabase(os.environ["KNOWLEDGE_TEST_DSN"])
    taxonomy={"scene.01":"Purpose","scene.02":"Conflict"}
    def passage(n,collection,label):
        return KnowledgePassage.from_classified({
            "kind":"passage","collection":collection,"source":f"test{n}.pdf","source_sha256":"a"*64,
            "start":1,"end_exclusive":2,"start_page_line":[1,1],"end_exclusive_page_line":None,
            "text":f"Original {n}","text_sha256":digest(f"Original {n}"),
            "reason":"Reason","labels":[{"id":label,"reason":"Specific explanation"}]
        },taxonomy)
    a,b,c,d=passage(1,"craft","scene.01"),passage(2,"craft","scene.01"),passage(3,"screenplays","scene.01"),passage(4,"craft","scene.02")
    db.initialize()
    db.initialize()
    db.ingest(taxonomy,[a,b,c,d])
    x=[1]+[0]*1023
    y=[0,1]+[0]*1022
    for p,v in [(a,x),(b,y),(c,x),(d,x)]:
        db.store_embedding(p,v,"qwen3-embedding:0.6b")
    db.ingest(taxonomy,[a,b,c,d])
    results=db.search("craft",["scene.01"],x)
    assert [r["passage_id"] for r in results]==[a.passage_id,b.passage_id]
    assert results[0]["similarity"]==pytest.approx(1)
    assert "original_text" not in results[0]
    assert db.get_passage(a.passage_id)["original_text"]=="Original 1"
    assert len(db.search("craft",["scene.01"],excluded_ids=[a.passage_id]))==1
    assert db.search("craft",["scene.01"],x,limit=1,offset=1)[0]["passage_id"]==b.passage_id
    changed=a.model_copy(update={"reason":"New explanation"})
    db.ingest(taxonomy,[changed])
    assert [r["passage_id"] for r in db.search("craft",["scene.01"],x)]==[b.passage_id]
    with db.connect() as conn:
        assert conn.execute("SELECT extversion FROM pg_extension WHERE extname='vector'").fetchone()
        assert not conn.execute("SELECT column_name FROM information_schema.columns WHERE table_name LIKE 'knowledge_%' AND column_name LIKE '%summary%'").fetchall()

    # PostgreSQL bytea must preserve source NUL characters exactly.
    raw="Source\x00text"
    nul=d.model_copy(update={"source":"nul.pdf","text":raw,"text_sha256":digest(raw)})
    db.ingest(taxonomy,[nul])
    assert db.get_passage(nul.passage_id)["original_text"]==raw
