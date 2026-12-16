"""Resumable semantic classification with the original V2 audit and window growth."""
import hashlib
import json
from pathlib import Path

from src.classification.classifier import Classifier, SourceLine
from src.classification.frontier import write_json
from src.classification.schemas import ClassificationAnswer, Collection


def reviewed_call(classifier: Classifier, collection: Collection, source: str,
                  digest: str, rows: list[SourceLine], cursor: int, end: int,
                  prompt: str) -> tuple[dict, list[dict], int]:
    """Validate model output and repair an invalid partition up to three times."""
    original = prompt
    for _ in range(3):
        answer = classifier.frontier(prompt, ClassificationAnswer.model_json_schema())
        try:
            records, at = classifier.validate_answer(collection, source, digest, rows, cursor, end, answer)
            return answer, records, at
        except (ValueError, KeyError, TypeError) as error:
            prompt = original + "\nVALIDATION FAILED: " + str(error) + (
                "\nCorrect the prior partition without omitting lines or inventing labels.\n"
                + json.dumps(answer, ensure_ascii=False)
            )
    raise RuntimeError("Three invalid partitions; checkpoint preserved")


def classify_document(classifier: Classifier, collection: Collection, source: str,
                      digest: str, rows: list[SourceLine], output: Path, progress_callback=None) -> list[dict]:
    """Classify a single document, recovering validated windows and expanding 8–32 pages."""
    if not rows:
        raise ValueError("Empty extracted document")
    output.mkdir(parents=True, exist_ok=True)
    identity = hashlib.sha256(json.dumps(
        [collection, source, digest, rows, classifier.labels, "v2-verbatim-audit-1"],
        ensure_ascii=False, sort_keys=True
    ).encode()).hexdigest()
    manifest = output / "manifest.json"
    if manifest.exists():
        if json.loads(manifest.read_text(encoding="utf-8")) != {"identity": identity}:
            raise ValueError("Classification checkpoint identity changed")
    else:
        write_json(manifest, {"identity": identity})

    cursor = 1
    result = []
    while cursor <= len(rows):
        checkpoint = output / f"cursor-{cursor:08}.json"
        if checkpoint.exists():
            saved = json.loads(checkpoint.read_text(encoding="utf-8"))
            records, at = classifier.validate_answer(
                collection, source, digest, rows, cursor, saved["end"], saved["answer"]
            )
        else:
            window_pages = 8
            while True:
                first_page = rows[cursor - 1][0]
                end = next((index for index, (page, _, _) in enumerate(rows, 1)
                            if page >= first_page + window_pages), len(rows) + 1)
                prompt = classifier.make_prompt(collection, source, rows, cursor, end)
                proposal, _, _ = reviewed_call(classifier, collection, source, digest, rows, cursor, end, prompt)
                audit_prompt = classifier.make_prompt(collection, source, rows, cursor, end, proposal)
                audited, records, at = reviewed_call(classifier, collection, source, digest, rows, cursor, end, audit_prompt)
                if at > cursor:
                    write_json(checkpoint, {"end": end, "answer": audited})
                    break
                if end == len(rows) + 1 or window_pages >= 32:
                    raise RuntimeError("No complete semantic boundary; manual review needed")
                window_pages *= 2
        if at <= cursor:
            raise ValueError("Checkpoint failed to advance")
        result.extend(records)
        cursor = at
        print("CLASSIFIER_PROGRESS", json.dumps({"source": source, "covered_lines": cursor - 1,
              "total_lines": len(rows), "records": len(result)}), flush=True)
        if progress_callback is not None:
            progress_callback(source, cursor - 1, len(rows), len(result))
    return result
