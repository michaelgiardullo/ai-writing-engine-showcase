import json
import hashlib

from pypdf import PdfReader
from collections import Counter
from pathlib import Path


class ExtractionValidator:
    """Check saved extraction records without modifying their contents."""

    def validate_document(self, directory: str | Path) -> dict:
        """Return coverage, integrity and text-quality indicators for one PDF."""

        directory = Path(directory)

        manifest = json.loads(
            (directory / "manifest.json").read_text(encoding="utf-8")
        )

        if not isinstance(manifest, dict) or not isinstance(manifest.get("source"), str) or not manifest["source"].strip():
            raise ValueError("Invalid source in manifest")

        total = manifest.get("total_pages")

        if type(total) is not int or total < 1:
            raise ValueError("Invalid total_pages in manifest")

        # Generate all filenames that should exist.
        expected = {
            f"page_{number:04d}.json"
            for number in range(1, total + 1)
        }

        # Discover the filenames that actually exist.
        actual = {
            file.name for file in directory.glob("page_*.json")
        }

        unexpected = sorted(actual - expected)  # Set difference

        missing = []
        invalid = []
        empty = []
        review = []

        methods = Counter()  # Count occurrences of each extraction method
        words = 0
        valid = 0

        for number in range(1, total + 1):  # Check every expected page

            file = directory / f"page_{number:04d}.json"

            if not file.exists():
                missing.append(number)
                continue  # Skip to the next page

            try:
                record = json.loads(file.read_text(encoding="utf-8"))

            except (ValueError, OSError):  # Catch invalid JSON or unreadable files
                invalid.append(number)
                continue

            # Validate the structure and data types of the saved record.
            if (
                not isinstance(record, dict)
                or type(record.get("page_number")) is not int
                or record["page_number"] != number
                or not isinstance(record.get("text"), str)
                or record.get("method") not in ("text", "ocr")
                or type(record.get("needs_review")) is not bool
            ):
                invalid.append(number)
                continue

            valid += 1
            text = record["text"]

            methods[record["method"]] += 1
            words += len(text.split())

            if not text.strip():
                empty.append(number)

            if record["needs_review"] or not text.strip():
                review.append(number)

        return {
            "source": manifest["source"],
            "expected_pages": total,
            "valid_pages": valid,
            "missing_pages": missing,
            "invalid_pages": invalid,
            "unexpected_files": unexpected,
            "empty_pages": empty,
            "needs_review": review,
            "extraction_methods": dict(methods),
            "total_words": words,
            "coverage_percent": round(valid / total * 100, 2),
            "complete": valid == total and not unexpected
        }

    def validate_directory(self, directory: str | Path) -> list[dict]:
        """Find all extracted documents recursively and validate each one."""

        manifests = sorted(
            Path(directory).rglob("manifest.json")  # Search subdirectories
        )

        if not manifests:
            raise FileNotFoundError(
                f"No extraction manifests found in {directory}"
            )

        reports = []

        for manifest in manifests:
            reports.append(
                self.validate_document(manifest.parent)
            )

        return reports

    def validate_source(self, directory: str | Path, pdf: str | Path) -> dict:
        """Compare saved coverage and fingerprint against the actual source PDF."""

        report = self.validate_document(directory)
        manifest = json.loads((Path(directory) / "manifest.json").read_text(encoding="utf-8"))
        pdf = Path(pdf)

        with pdf.open("rb") as stream:
            fingerprint = hashlib.file_digest(stream, "sha256").hexdigest()
            stream.seek(0)  # Rewind after hashing so the PDF reader starts at the beginning
            page_count = len(PdfReader(stream).pages)

        report["source_name_matches"] = pdf.name == manifest["source"]
        report["source_hash_matches"] = fingerprint == manifest.get("sha256")
        report["source_page_count_matches"] = page_count == report["expected_pages"]
        report["source_verified"] = all(
            report[key] for key in (
                "source_name_matches", "source_hash_matches", "source_page_count_matches"
            )
        )  # All three checks must succeed
        report["complete"] = report["complete"] and report["source_verified"]
        return report
