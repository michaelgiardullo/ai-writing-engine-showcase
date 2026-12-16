import os
import pytest
from src.knowledge.craft import CraftRow,CraftDatabase
from src.knowledge.records import KnowledgePassage,digest


def sample():
    text="Original\x00passage"
    return KnowledgePassage(collection="craft",source="book.pdf",source_sha256="a"*64,
        start=1,end_exclusive=2,start_page_line=(1,1),end_exclusive_page_line=None,
        text=text,text_sha256=digest(text),reason="Overall explanation",
        labels=[{"id":"dialogue.01","reason":"First specific explanation"},
                {"id":"dialogue.02","reason":"Second specific explanation"}])


def test_flatten():
    p=sample()
    a,b=CraftRow.from_passage(p)
    assert a.passage_id==b.passage_id
    assert a.knowledge_id!=b.knowledge_id
    assert a.original_text==b.original_text==p.text
    assert a.subcategory_explanation!=b.subcategory_explanation
    assert (a.subcategory_rank,b.subcategory_rank)==(1,2)
    with pytest.raises(ValueError):
        CraftRow.from_passage(p.model_copy(update={"collection":"screenplays"}))


@pytest.mark.skipif(not os.environ.get("KNOWLEDGE_TEST_DSN"),reason="Needs isolated PostgreSQL")
def test_craft_live():
    p=sample()
    a,b=CraftRow.from_passage(p)
    db=CraftDatabase(os.environ["KNOWLEDGE_TEST_DSN"])
    db.initialize()
    taxonomy=[("dialogue","Dialogue","dialogue.01","First"),("dialogue","Dialogue","dialogue.02","Second")]
    doc=(p.document_id,p.source,1,p.source_sha256)
    db.ingest(doc,taxonomy,[a,b])
    x,y=[1]+[0]*1023,[0,1]+[0]*1022
    db.store_embeddings([a,b],[x,y],"qwen3-embedding:0.6b")
    db.ingest(doc,taxonomy,[a,b])
    assert db.search(["dialogue.01"],x)[0]["knowledge_id"]==a.knowledge_id
    assert db.search(["dialogue.02"],x)[0]["similarity"]==pytest.approx(0)
    assert db.get_passage(a.knowledge_id)["original_text"]==p.text
    assert db.search(["dialogue.01","dialogue.02"],x,excluded_passage_ids=[p.passage_id])==[]
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM craft_knowledge").fetchone()["n"]==2
