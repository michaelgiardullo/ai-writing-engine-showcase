"""Deterministic ranking and isolated PostgreSQL tests; no model calls."""
from types import SimpleNamespace
import os
import pytest
from src.knowledge.retrieval import DualRetriever,SearchRequest,reciprocal_rank_fusion
from src.knowledge.craft import CraftDatabase,CraftRow
from src.knowledge.screenplay import ScreenplayDatabase,ScreenplayRow
from src.knowledge.records import KnowledgePassage,digest
from src.knowledge.passage_vectors import PassageVectors


def test_rrf_deduplicates_and_rewards_overlap():
    a=[{"passage_id":"a","similarity":.9},{"passage_id":"b","similarity":.8}]
    b=[{"passage_id":"c","similarity":.99},{"passage_id":"b","similarity":.1}]
    result=reciprocal_rank_fusion(a,b,3)
    assert [x["passage_id"] for x in result]==["b","a","c"]
    assert result[0]["explanation_rank"]==result[0]["passage_rank"]==2


@pytest.mark.parametrize("collection",["craft","screenplays"])
@pytest.mark.skipif(not os.environ.get("KNOWLEDGE_TEST_DSN"),reason="Needs isolated PostgreSQL")
def test_dual_retrieval_real_sql(collection):
    from psycopg.conninfo import make_conninfo
    from uuid import uuid4
    cls,row_cls=(CraftDatabase,CraftRow) if collection=="craft" else (ScreenplayDatabase,ScreenplayRow)
    base=cls(os.environ["KNOWLEDGE_TEST_DSN"])
    schema="dual_"+uuid4().hex
    with base.connect() as conn:
        conn.execute("CREATE SCHEMA "+schema)
    db=cls(make_conninfo(base.dsn,options="-c search_path="+schema+",public"))
    db.initialize()
    taxonomy=[("a","A","a.1","One"),("a","A","a.2","Two")]
    x=[1.0]+[0.0]*1023
    y=[0.0,1.0]+[0.0]*1022
    class Embed:
        config=SimpleNamespace(model="qwen3-embedding:0.6b",batch_size=2)
        def embed_query(self,text): return x
        def embed_documents(self,texts): return [x if "festival" in t else y for t in texts]
    embed=Embed()
    ids={}
    for index,text in enumerate(["festival preparation","unrelated discussion"]):
        name=f"source{index}.pdf"
        p=KnowledgePassage(collection=collection,source=name,source_sha256=str(index+1)*64,
            start=1,end_exclusive=2,start_page_line=(1,1),end_exclusive_page_line=None,
            text=text,text_sha256=digest(text),reason="Overall",labels=[
                {"id":"a.1","reason":"First"},{"id":"a.2","reason":"Second"}] if index==0 else
                [{"id":"a.2","reason":"Other"}])
        rows=row_cls.from_passage(p)
        doc=(p.document_id,name,1,p.source_sha256) if collection=="craft" else (
            p.document_id,name,name,["Drama"],2000,1,p.source_sha256)
        db.ingest(doc,taxonomy,rows)
        db.store_embeddings(rows,[y if index==0 else x]*len(rows),embed.config.model)
        ids[text]=p.passage_id
    PassageVectors(db,collection).backfill(embed)
    engine=DualRetriever(db,db,embed)
    def search(mode,labels=[]):
        return engine.search(SearchRequest(collection=collection,mode=mode,query="festival",subcategory_ids=labels,limit=5))
    assert search("passage")[0].passage_id==ids["festival preparation"]
    assert search("explanation")[0].passage_id==ids["unrelated discussion"]
    assert len(search("combined"))==2
    assert search("passage",["a.1"])[0].original_text=="festival preparation"
    assert len(search("combined",["a.1"]))==1
    # Restrict before both rankings: the globally best explanation belongs to
    # the other document, so filtering results after a top-k search is incorrect.
    for mode in ("explanation", "passage", "combined"):
        request=SearchRequest(collection=collection,mode=mode,query="festival",limit=1)
        first=engine.search(request,source_sha256="1"*64)
        second=engine.search(request,source_sha256="2"*64)
        assert [hit.passage_id for hit in first]==[ids["festival preparation"]]
        assert [hit.passage_id for hit in second]==[ids["unrelated discussion"]]
        assert engine.search(request,source_sha256="3"*64)==[]
    with pytest.raises(ValueError,match="Unknown taxonomy"):
        search("combined",["fake"])
