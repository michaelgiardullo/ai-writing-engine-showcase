from types import SimpleNamespace
from pathlib import Path
import json
import os
import re
import pytest
from pypdf import PdfWriter
from src.jobs.schemas import JobCreate, DocumentReference, JobStatus
from src.jobs.store import JobStore
from src.jobs.worker import Worker
from src.ingestion import IngestionPipeline
from src.classification.classifier import Classifier
from src.classification.frontier import write_json
from src.extraction.fingerprint import fingerprint
from src.knowledge.incremental import IncrementalIngestor
from src.knowledge.craft import CraftDatabase
from src.knowledge.screenplay import ScreenplayDatabase
from src.knowledge.screenplay_metadata import FilmMetadata


@pytest.mark.parametrize("collection", ["craft","screenplays"])
@pytest.mark.parametrize("flagged", [False, True])
@pytest.mark.skipif(not os.environ.get("KNOWLEDGE_TEST_DSN"),reason="Needs isolated PostgreSQL")
def test_pipeline(collection,tmp_path,flagged):
    from psycopg.conninfo import make_conninfo
    import uuid
    directory=tmp_path/collection
    directory.mkdir()
    source=directory/"test.pdf"
    pdf=PdfWriter()
    pdf.add_blank_page(width=612,height=792)
    pdf.write(source)
    with source.open("rb") as stream:
        sha=fingerprint(stream)
    settings=SimpleNamespace(job_database=tmp_path/"jobs.sqlite3",get_collection_path=lambda c:directory)
    store=JobStore(settings.job_database)
    film=FilmMetadata(title="Test",genre=["Drama"],release_year=2000) if collection=="screenplays" else None
    job=store.create(JobCreate(document=DocumentReference(collection=collection,filename=source.name,sha256=sha),film=film))
    class Scanner:
        def scan(self,source,output,**kwargs):
            output.mkdir(parents=True, exist_ok=True)
            write_json(output/"manifest.json",{"source":source.name,"sha256":sha,"total_pages":1})
            write_json(output/"page_0001.json",{"page_number":1,"text":"A scene with hidden motives."+("\nUnreadable OCR" if flagged else ""),"method":"text","needs_review":False})
            kwargs["progress_callback"](1,1)
    calls=[]
    def frontier(prompt,schema):
        calls.append(prompt)
        return {"units":[{"start":1,"end_exclusive":2,"kind":"passage","labels":[{"id":"dialogue.01","reason":"Hidden motive"}],"reason":"Example"}]+([{"start":2,"end_exclusive":3,"kind":"needs_review","labels":[],"reason":"OCR damage"}] if flagged else []),"review_notes":""}
    class Embed:
        config=SimpleNamespace(model="qwen3-embedding:0.6b",batch_size=1)
        def embed_documents(self,texts):
            return [[1.0]+[0.0]*1023 for _ in texts]
    db_type=CraftDatabase if collection=="craft" else ScreenplayDatabase
    base=db_type(os.environ["KNOWLEDGE_TEST_DSN"])
    schema="pipeline_"+uuid.uuid4().hex
    with base.connect() as conn:
        conn.execute("CREATE SCHEMA "+schema)
    db=db_type(make_conninfo(base.dsn,options="-c search_path="+schema+",public"))
    db.initialize()
    backed=[]
    pipeline=IngestionPipeline(settings,Scanner(),lambda root:Classifier({"dialogue.01":"Dialogue / Voice"},frontier),
        lambda c:IncrementalIngestor(db,Embed(),[("dialogue","Dialogue","dialogue.01","Voice")]),backed.append)
    worker=Worker(store,pipeline)
    assert worker.run_once()
    saved=store.get(job.job_id)
    assert saved.status==JobStatus.COMPLETE, saved.error
    assert saved.stage_done==saved.stage_total==1
    assert saved.review_summary.flagged_lines == int(flagged)
    assert saved.review_summary.total_lines == 1+int(flagged)
    assert len(calls)==2
    assert backed==[collection]
    result=db.search(["dialogue.01"],[1.0]+[0.0]*1023)
    assert len(result)==1
    assert db.get_passage(result[0]["knowledge_id"])["original_text"]=="A scene with hidden motives."
    assert not worker.run_once()


def test_claim_recovery(tmp_path):
    store=JobStore(tmp_path/"jobs.sqlite3")
    job=store.create(JobCreate(document=DocumentReference(collection="craft",filename="test.pdf",sha256="a"*64)))
    assert store.claim_next().job_id==job.job_id
    assert store.claim_next() is None
    store.recover_interrupted()
    assert store.claim_next().job_id==job.job_id
    store.finish(job.job_id,JobStatus.PAUSED,"budget")
    assert store.resume(job.job_id).status==JobStatus.QUEUED
