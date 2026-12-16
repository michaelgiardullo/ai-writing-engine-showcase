"""Synthetic database tests: never access the live Writer database."""
import json
import sqlite3
from uuid import uuid4
import pytest
from src.writer_mcp.reader import WriterReader, RecordUnavailable

@pytest.fixture
def sample(tmp_path):
    path = tmp_path / "writer.sqlite3"
    pid, other, scene, run, newer, foreign = [str(uuid4()) for _ in range(6)]
    db = sqlite3.connect(path)
    try:
        db.executescript("""
        CREATE TABLE writer_projects(id TEXT PRIMARY KEY);
        CREATE TABLE writer_writing_jobs(id TEXT,project_id TEXT,scene_id TEXT,status TEXT,created_at TEXT,record_json TEXT);
        CREATE TABLE writer_draft_versions(job_id TEXT,number INTEGER,record_json TEXT,metadata_json TEXT);
        CREATE TABLE writer_director_reviews(job_id TEXT,number INTEGER,record_json TEXT,metadata_json TEXT);
        CREATE TABLE writer_research_snapshots(job_id TEXT,number INTEGER,record_json TEXT,metadata_json TEXT);
        CREATE TABLE writer_input_snapshots(job_id TEXT,attempt INTEGER,record_json TEXT);
        """)
        db.executemany("INSERT INTO writer_projects VALUES(?)", [(pid,), (other,)])
        for job, project, date, status, stage in ((run,pid,"2026-01-01","ready","complete"),
                (newer,pid,"2026-01-02","paused","reviewing"), (foreign,other,"2026-01-03","ready","complete")):
            record = {"id":job,"project_id":project,"scene_id":scene,"status":status,"stage":stage}
            db.execute("INSERT INTO writer_writing_jobs VALUES(?,?,?,?,?,?)",(job,project,scene,status,date,json.dumps(record)))
        for number, line in [(0,"SYNTHETIC ORIGINAL"),(1,"SYNTHETIC REVISION")]:
            record = {"number":number,"screenplay":line,"attempt":2}
            db.execute("INSERT INTO writer_draft_versions VALUES(?,?,?,?)",
                       (run,number,json.dumps(record),json.dumps({"number":number})))
        db.execute("INSERT INTO writer_draft_versions VALUES(?,?,?,?)",
                   (foreign,0,json.dumps({"screenplay":"OTHER PROJECT"}),"{}"))
        db.execute("INSERT INTO writer_director_reviews VALUES(?,?,?,?)",
                   (run,1,json.dumps({"summary":"Synthetic review","next_action":"rewrite"}),"{}"))
        research = {"trace":{"references":[{"passage":"SOURCE","application":"Test"}]},
                    "effective_references":[{"passage":"SOURCE"}]}
        db.execute("INSERT INTO writer_research_snapshots VALUES(?,?,?,?)",
                   (run,0,json.dumps(research),json.dumps({"number":0})))
        for attempt in (1,2,3):
            db.execute("INSERT INTO writer_input_snapshots VALUES(?,?,?)",
                       (run,attempt,json.dumps({"attempt":attempt,"initial_writer_prompt":"PRIVATE PROMPT",
                                               "author_context":{"notes":["Synthetic character"]}})))
        db.commit()
    finally:
        db.close()
    return path,pid,run,newer,foreign

def test_latest_and_completed_and_scope(sample):
    path,pid,run,newer,foreign = sample
    reader = WriterReader(path,pid)
    assert reader.latest_run()["id"] == newer
    assert reader.latest_run(completed_only=True)["id"] == run
    assert [r["id"] for r in reader.list_runs()] == [newer,run]
    with pytest.raises(RecordUnavailable):
        reader.draft(foreign)
    with pytest.raises(RecordUnavailable):
        reader.version_index(foreign)
    with pytest.raises(RecordUnavailable):
        reader.list_runs(21)

def test_exact_drafts_review_and_no_database_change(sample):
    path,pid,run,_,_ = sample
    before = path.read_bytes()
    reader = WriterReader(path,pid)
    assert reader.draft(run,0)["screenplay"] == "SYNTHETIC ORIGINAL"
    assert reader.draft(run)["screenplay"] == "SYNTHETIC REVISION"
    assert reader.review(run,1)["summary"] == "Synthetic review"
    assert reader.version_index(run)["drafts"] == [{"number":0},{"number":1}]
    assert path.read_bytes() == before
    with reader._read() as db:
        with pytest.raises(sqlite3.OperationalError):
            db.execute("DELETE FROM writer_projects")

def test_captured_attempt_and_explicit_source_opt_in(sample):
    path,pid,run,_,_ = sample
    reader = WriterReader(path,pid)
    inputs = reader.captured_inputs(run)
    assert inputs["attempt"] == 2
    assert "initial_writer_prompt" not in inputs
    assert reader.captured_inputs(run,True)["initial_writer_prompt"] == "PRIVATE PROMPT"
    assert "passage" not in reader.research(run,0)["trace"]["references"][0]
    assert reader.research(run,0,True)["trace"]["references"][0]["passage"] == "SOURCE"

def test_missing_database_never_created(tmp_path):
    path = tmp_path / "missing.sqlite3"
    with pytest.raises(RecordUnavailable):
        WriterReader(path,uuid4()).latest_run()
    assert not path.exists()

def test_mcp_stdio_discovery_and_read_call(sample):
    pytest.importorskip("mcp")
    import asyncio
    import sys
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    path,pid,run,newer,foreign = sample
    async def exercise():
        parameters = StdioServerParameters(command=sys.executable,
            args=["-m","src.writer_mcp.server","--project-id",pid,"--database",str(path)])
        async with stdio_client(parameters) as (read,write):
            async with ClientSession(read,write) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert len(tools) == 7
                assert all(t.annotations.readOnlyHint and not t.annotations.destructiveHint for t in tools)
                result = await session.call_tool("get_screenplay_version",{"run_id":run,"version":0})
                assert not result.isError
                assert "SYNTHETIC ORIGINAL" in str(result)
                refused = await session.call_tool("get_screenplay_version",{"run_id":foreign})
                assert refused.isError and "OTHER PROJECT" not in str(refused)
    asyncio.run(exercise())
