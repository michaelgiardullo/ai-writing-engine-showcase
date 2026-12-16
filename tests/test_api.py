import hashlib
from io import BytesIO

from pypdf import PdfWriter
from fastapi.testclient import TestClient

from src.config import Settings
from src.registry import DocumentRegistry


def test_health(tmp_path, monkeypatch):
    """Verify that the health endpoint returns HTTP 200."""

    monkeypatch.setenv("DATA_ROOT", str(tmp_path))

    from main import app

    client = TestClient(app)
    response = client.get("/")

    assert response.status_code == 200
    assert response.json() == {"status": "healthy"}


def test_document_counts(tmp_path, monkeypatch):
    """Verify that the API returns actual PDF counts."""

    craft = tmp_path / "craft"
    screenplays = tmp_path / "screenplays"

    craft.mkdir()
    screenplays.mkdir()

    (craft / "book1.pdf").touch()
    (screenplays / "script1.pdf").touch()
    (screenplays / "script2.pdf").touch()

    monkeypatch.setenv("DATA_ROOT", str(tmp_path))

    import main

    # Replace the production registry with an isolated test registry.
    registry = DocumentRegistry(Settings(data_root=tmp_path))
    monkeypatch.setattr(main, "registry", registry)

    client = TestClient(main.app)
    response = client.get("/documents")

    assert response.status_code == 200
    assert response.json() == {
        "craft_books": 1,
        "screenplays": 2
    }


def pdf_bytes(width=100):
    """Generate a readable PDF without accessing the private corpus."""
    stream = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=width, height=100)
    writer.write(stream)
    return stream.getvalue()


def test_upload_valid_collection(tmp_path, monkeypatch):
    """Verify that uploads accept a supported collection."""

    (tmp_path / "craft").mkdir()
    (tmp_path / "screenplays").mkdir()
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))

    import main
    monkeypatch.setattr(main, "registry", DocumentRegistry(Settings(data_root=tmp_path)))

    client = TestClient(main.app)
    payload = pdf_bytes()

    response = client.post(
        "/documents/upload",
        files={
            "file": ("sample.pdf", payload, "application/pdf")
        },
        data={"collection": "craft"}
    )

    assert response.status_code == 201
    assert response.json()["collection"] == "craft"
    assert response.json()["page_count"] == 1
    assert response.json()["sha256"] == hashlib.sha256(payload).hexdigest()
    assert (tmp_path / "craft" / "sample.pdf").read_bytes() == payload
    assert client.get("/documents").json() == {"craft_books": 1, "screenplays": 0}
    second = client.post("/documents/upload", files={"file": ("sample.pdf", payload, "application/pdf")}, data={"collection": "craft"})
    assert second.status_code == 409


def test_upload_invalid_collection(tmp_path, monkeypatch):
    """Verify that unsupported collections are rejected."""

    monkeypatch.setenv("DATA_ROOT", str(tmp_path))

    from main import app

    client = TestClient(app)

    response = client.post(
        "/documents/upload",
        files={
            "file": ("sample.pdf", b"%PDF-1.7", "application/pdf")
        },
        data={"collection": "finance"}
    )

    assert response.status_code == 422


def test_upload_invalid_pdf(tmp_path, monkeypatch):
    """Reject a misleading PDF filename and MIME type when content is invalid."""
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    from main import app

    with TestClient(app) as client:
        response = client.post(
            "/documents/upload",
            files={"file": ("fake.pdf", b"not a PDF", "application/pdf")},
            data={"collection": "craft"}
        )

    assert response.status_code == 422
    assert response.json()["detail"] == "Invalid PDF signature"


def test_upload_duplicate(tmp_path, monkeypatch):
    """Reject identical PDFs even if the incoming filename differs."""
    (tmp_path / "craft").mkdir()
    payload = pdf_bytes()
    (tmp_path / "craft" / "original.pdf").write_bytes(payload)
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    import main
    monkeypatch.setattr(main, "registry", DocumentRegistry(Settings(data_root=tmp_path)))

    with TestClient(main.app) as client:
        response = client.post(
            "/documents/upload",
            files={"file": ("renamed.pdf", payload, "application/pdf")},
            data={"collection": "craft"}
        )

    assert response.status_code == 409
    assert response.json()["detail"] == "Duplicate document: original.pdf"


def test_upload_filename_conflict(tmp_path, monkeypatch):
    """Never overwrite an existing PDF with different content."""
    collection = tmp_path / "craft"
    collection.mkdir()
    original = pdf_bytes()
    (collection / "sample.pdf").write_bytes(original)
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    import main
    monkeypatch.setattr(main, "registry", DocumentRegistry(Settings(data_root=tmp_path)))
    with TestClient(main.app) as client:
        response = client.post(
            "/documents/upload",
            files={"file": ("sample.pdf", pdf_bytes(width=200), "application/pdf")},
            data={"collection": "craft"}
        )
    assert response.status_code == 409
    assert response.json()["detail"] == "Filename already exists: sample.pdf"
    assert (collection / "sample.pdf").read_bytes() == original


def test_upload_unsafe_filename(tmp_path, monkeypatch):
    """Reject filenames that could escape the target collection."""
    collection = tmp_path / "craft"
    collection.mkdir()
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    import main
    monkeypatch.setattr(main, "registry", DocumentRegistry(Settings(data_root=tmp_path)))
    with TestClient(main.app) as client:
        response = client.post(
            "/documents/upload",
            files={"file": ("../outside.pdf", pdf_bytes(), "application/pdf")},
            data={"collection": "craft"}
        )
    assert response.status_code == 422
    assert not (tmp_path / "outside.pdf").exists()
    assert not list(collection.iterdir())
