import hashlib
import json

import pytest

from src.config import Settings
from src.inventory import CorpusInventory
from src.jobs.schemas import DocumentReference, JobCreate
from src.jobs.store import JobStore


def make_corpus(tmp_path, status="complete"):
    """Create legacy metadata and minimal evidence for one synthetic source."""
    craft = tmp_path / "craft"
    craft.mkdir()
    original = b"original PDF content"
    (craft / "book.pdf").write_bytes(original)
    digest = hashlib.sha256(original).hexdigest()
    document = DocumentReference(collection="craft", filename="book.pdf", sha256=digest)
    processed = tmp_path / "processed"
    extraction = processed / "stage1-complete-test"
    classification = processed / "stage4-frontier-v2-max8-test"
    evidence = extraction / "craft" / "book" / "pages.jsonl"
    evidence.parent.mkdir(parents=True)
    evidence.write_text("{}\n")
    (extraction / "manifest.json").write_text(json.dumps([{
        "collection": "craft", "source": "book.pdf", "sha256": digest,
        "pages": 12, "path": "craft/book/pages.jsonl"
    }]))
    folder = hashlib.sha256(b"book.pdf").hexdigest()[:20]
    checkpoint = classification / "documents" / folder / "cursor-00000001" / "run-test"
    checkpoint.mkdir(parents=True)
    (checkpoint / "validated.json").write_text("{}")
    (classification / "queue.json").write_text(json.dumps({
        "policy_version": "v2-max8",
        "documents": [{
            "collection": "craft", "source": "book.pdf", "sha256": digest,
            "cursor": 20, "status": status
        }]
    }))
    return document, evidence


def test_reconcile_legacy_and_new(tmp_path):
    """Preserve classified sources and recognize a new PDF without reprocessing."""
    document, _ = make_corpus(tmp_path)
    (tmp_path / "craft" / "new.pdf").write_bytes(b"new PDF content")
    items = CorpusInventory(Settings(data_root=tmp_path)).list_documents("craft")
    assert [item.status for item in items] == ["classified", "unprocessed"]
    assert items[0].document == document
    assert items[0].next_stage.value == "embedding"
    assert items[1].next_stage.value == "extraction"


def test_renamed_source(tmp_path):
    """Match an existing classified PDF by its hash even after a rename."""
    document, _ = make_corpus(tmp_path)
    (tmp_path / "craft" / "book.pdf").rename(tmp_path / "craft" / "renamed.pdf")
    item = CorpusInventory(Settings(data_root=tmp_path)).list_documents("craft")[0]
    assert item.status == "classified"
    assert item.document.sha256 == document.sha256


def test_changed_source(tmp_path):
    """Do not treat a changed original as safe for automatic processing."""
    make_corpus(tmp_path)
    (tmp_path / "craft" / "book.pdf").write_bytes(b"changed")
    assert CorpusInventory(Settings(data_root=tmp_path)).list_documents("craft")[0].status == "review_required"


def test_missing_evidence(tmp_path):
    """Do not accept a completion flag if its extraction evidence is missing."""
    document, evidence = make_corpus(tmp_path)
    evidence.unlink()
    assert CorpusInventory(Settings(data_root=tmp_path)).describe(document).status == "review_required"


def test_partial_classification(tmp_path):
    """Preserve unfinished classification rather than restart extraction."""
    document, _ = make_corpus(tmp_path, status="in_progress")
    item = CorpusInventory(Settings(data_root=tmp_path)).describe(document)
    assert item.status == "classification_incomplete"
    assert item.next_stage.value == "classification"


def test_unavailable_metadata(tmp_path):
    """Fail closed when the processed directory exists but metadata is missing."""
    (tmp_path / "processed").mkdir()
    with pytest.raises(ValueError):
        CorpusInventory(Settings(data_root=tmp_path))


def test_registered_job(tmp_path):
    """Recognize a queued job instead of offering the same PDF again."""
    (tmp_path / "craft").mkdir()
    payload = b"new"
    (tmp_path / "craft" / "new.pdf").write_bytes(payload)
    document = DocumentReference(collection="craft", filename="new.pdf", sha256=hashlib.sha256(payload).hexdigest())
    job = JobStore(tmp_path / "jobs.sqlite3").create(JobCreate(document=document))
    item = CorpusInventory(Settings(data_root=tmp_path)).list_documents("craft", [job])[0]
    assert item.status == "queued"
    assert item.job_id == job.job_id
