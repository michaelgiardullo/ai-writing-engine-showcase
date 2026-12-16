"""Coordinate one registered document using existing extraction and knowledge components."""
import json
import os
import subprocess
from pathlib import Path

from src.classification.document import classify_document
from src.classification.frontier import write_json
from src.extraction.validator import ExtractionValidator
from src.knowledge.incremental import IngestionDocument
from src.knowledge.records import KnowledgePassage
from src.jobs.schemas import ProcessingStage, ReviewSummary
from src.extraction.fingerprint import fingerprint


class IngestionPipeline:
    def __init__(self, settings, scanner, classifier_factory, ingestor_factory, backup):
        self.settings = settings
        self.scanner = scanner
        self.classifier_factory = classifier_factory
        self.ingestor_factory = ingestor_factory
        self.backup = backup

    def process(self, job, report):
        """Run or resume the same document; report measured stage progress."""
        ref = job.document
        source = self.settings.get_collection_path(ref.collection) / ref.filename
        if source.is_symlink() or not source.is_file():
            raise ValueError("Source PDF unavailable")
        with source.open("rb") as stream:
            if fingerprint(stream) != ref.sha256:
                raise ValueError("Source PDF changed")
        root = self.settings.job_database.parent / "ingestion" / str(job.job_id)
        root.mkdir(parents=True, exist_ok=True)
        report(ProcessingStage.EXTRACTION, 0, 0)
        def extraction_progress(done, total):
            report(ProcessingStage.EXTRACTION, done, total)
        self.scanner.scan(source, root / "extraction", mode="auto",
                          preserve_layout=ref.collection == "screenplays",
                          progress_callback=extraction_progress)
        report(ProcessingStage.VALIDATION, 0, 1)
        audit = ExtractionValidator().validate_source(root / "extraction", source)
        write_json(root / "extraction-report.json", audit)
        if not audit["complete"] or not audit["total_words"]:
            raise ValueError("Incomplete or empty extraction")
        report(ProcessingStage.VALIDATION, 1, 1)
        rows = []
        for page in range(1, audit["expected_pages"] + 1):
            record = json.loads((root / "extraction" / f"page_{page:04d}.json").read_text())
            rows.extend((page, line, value) for line, value in enumerate(record["text"].splitlines(), 1))
        report(ProcessingStage.CLASSIFICATION, 0, len(rows))
        classifier = self.classifier_factory(root)
        records = classify_document(classifier, ref.collection, ref.filename, ref.sha256, rows,
            root / "classification",
            progress_callback=lambda source, done, total, count: report(ProcessingStage.CLASSIFICATION, done, total))
        write_json(root / "classification" / "records.json", {"records": records})
        summary = ReviewSummary.from_records(records)
        if summary.total_lines != len(rows):
            raise ValueError("Classification does not cover all extracted lines")
        write_json(root / "review-summary.json", summary.model_dump())
        if summary.flagged_lines:
            print("CLASSIFICATION_REVIEW_WARNING", summary.model_dump_json(), flush=True)
        passages = [KnowledgePassage.from_classified(r, classifier.labels)
                    for r in records if r["kind"] == "passage"]
        if not passages:
            raise ValueError("No valid instructional passages to ingest")
        document = IngestionDocument(collection=ref.collection, filename=ref.filename,
            source_sha256=ref.sha256, page_count=audit["expected_pages"], film=job.film)
        ingestor = self.ingestor_factory(ref.collection)
        report(ProcessingStage.EMBEDDING, 0, 0)
        result = ingestor.ingest(document, passages,
            progress=lambda done,total: report(ProcessingStage.EMBEDDING, done,total))
        report(ProcessingStage.INDEXING, 0, 1)
        write_json(root / "ingestion-result.json", result.model_dump())
        self.backup(ref.collection)
        report(ProcessingStage.INDEXING, 1, 1)
        return result
