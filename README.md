# AI Writing Engine

A local-first screenplay development and knowledge-retrieval application. The writer owns the creative direction and dialogue; the AI-assisted workflow plans research, proposes action prose, and reviews revisions without silently replacing the author's words.

This showcase contains the engine's source code, synthetic examples, and offline tests. No personal projects, original private screenplay, reference-book or screenplay corpus, authentication files, or pre-populated databases are included.

## What it demonstrates

- **Human-in-the-loop generation:** structured scene briefs, explicit clarifications, editable screenplay blocks, director-style review and reversible revisions.
- **Retrieval-augmented generation:** separate craft and screenplay collections, PostgreSQL full-text and pgvector retrieval, evidence provenance and context budgets.
- **Data engineering:** PDF ingestion, OCR, semantic segmentation, metadata validation, embedding jobs and resumable processing.
- **Application engineering:** FastAPI and Pydantic contracts, SQLite project/version storage, JavaScript studio, managed background jobs and a read-only MCP interface.
- **Operational safety:** explicit model execution gates, persisted job timestamps, optimistic concurrency, deduplication and non-destructive author edits.

## Architecture

```mermaid
flowchart LR
    UI[Builder / Writer / Jobs UI] --> API[FastAPI]
    API --> STORE[(SQLite projects, versions, jobs)]
    API --> WORK[Background workers]
    PDF[User-supplied permitted documents] --> ING[Extraction / OCR / chunking]
    ING --> WORK
    WORK --> CRAFT[(PostgreSQL craft knowledge)]
    WORK --> REF[(PostgreSQL screenplay knowledge)]
    CRAFT --> RAG[Hybrid evidence retrieval]
    REF --> RAG
    RAG --> MODEL[Optional user-configured model provider]
    MODEL --> WORK
    WORK --> STORE
    STORE --> UI
```

The UI and local writing features work without a model account. Model calls and ingestion are **disabled by default**. The demo uses a new, entirely fictional project rather than production content.

## Quick start

Python 3.12 and a Unix-like shell are recommended. Run from the repo root:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m scripts.seed_demo
./start.sh
```

Open [the Writer tab](http://127.0.0.1:8000/builder#writer). The synthetic demo, **The Lantern Parade**, has a scene brief, an editable action-and-dialogue document and an empty dialogue area. You can create your own project, edit a scene, save versions and export text without making model requests. The seed command refuses to overwrite an existing writer database.

For a blank workspace, skip the seed command. Local files are stored in `data/`, which is ignored by Git. Set `DATA_ROOT` and `JOB_DATABASE` to alternate local paths if needed.

## Optional retrieval and model execution

The engine supports two independently configured PostgreSQL databases with the pgvector extension. Create empty databases you control and set `CRAFT_DSN` and `SCREENPLAY_DSN` privately in your shell environment. Run `python -m scripts.init_knowledge` to initialize their schemas.

The showcase includes its own generic 120-label classification taxonomy; no private taxonomy or catalog is required. Import only reference material you own or have permission to process. No original reference texts are distributed with this repository. Configure your own installed embedding/model provider; the optional frontier adapter uses a separately authenticated local Codex installation and checks its available usage before inference. It never includes or distributes an account credential. Model availability depends on the user's provider/account.

To explicitly enable the configured worker, set both `WRITER_EXECUTION_ENABLED=1` and `WRITER_FRONTIER_ENABLED=1` before launching. Separately set `BUILDER_EXECUTION_ENABLED=1` only if you have configured ingestion, PostgreSQL, required OCR/embedding tools and the intended model provider. The launcher binds to loopback only. This is a local workspace, not an authenticated multi-user internet service; do not expose it directly to the public internet.

The optional read-only MCP server lives in `src/writer_mcp/`; its dependencies are in `requirements-mcp.txt`.

## Tests

```bash
python -m pip install -r requirements.txt -r requirements-mcp.txt
python -m pytest -q
node --test tests/*.cjs
```

The ordinary test suite uses isolated fixtures and mocks instead of a live model account. Selected integration tests require explicitly supplied test PostgreSQL connections and are skipped when those are absent. Do not point integration tests at an existing writing database.

## Project layout

| Path | Responsibility |
| --- | --- |
| `frontend/` | Local studio interface |
| `src/writer/` | Projects, scene briefs, writing, reviews, version history |
| `src/builder/`, `src/jobs/` | Knowledge ingestion and job orchestration |
| `src/extraction/`, `src/chunking/` | Document processing |
| `src/knowledge/`, `src/embedding/` | Knowledge schemas, hybrid retrieval, embeddings |
| `src/classification/` | Validated model interfaces and inference budget guard |
| `src/writer_mcp/` | Read-only MCP access |
| `scripts/` | Portable setup and synthetic demo |
| `tests/` | Generic automated checks |

## Privacy

Keep writing projects, source documents, database exports, local configuration and model authentication outside the tracked tree. The default ignore rules exclude these classes of files. The repository is intentionally initialized from a clean source snapshot with no prior development history. Review staged files before every commit; ignore rules are not a substitute for inspecting what is actually tracked.
