import json

from pathlib import Path
from contextlib import ExitStack
from PIL import Image
from pypdf import PdfReader
import pypdfium2 as pdfium

from src.extraction.fingerprint import fingerprint
from src.extraction.pdf import PDFExtractor
from src.extraction.ocr import OCRProcessor
from src.extraction.pipeline import ExtractionPipeline


class DocumentScanner:
    """Process complete PDF documents with resumable page checkpoints."""

    def __init__(
        self,
        processor: OCRProcessor,
        min_characters: int = 100
    ) -> None:
        """Initialize the OCR processor and extraction selection pipeline."""

        self.processor = processor
        self.pipeline = ExtractionPipeline(processor, min_characters)

    def file_hash(self, file: Path) -> str:
        """Calculate a SHA-256 fingerprint of the original document."""

        with file.open("rb") as stream:
            return fingerprint(stream)

    def save_json(self, file: Path, data: dict) -> None:
        """Save JSON without leaving a partially written destination file."""

        temporary = file.with_suffix(".tmp")

        temporary.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8"
        )

        temporary.replace(file)  # Atomically replace the destination

    def render_page(
        self,
        document: pdfium.PdfDocument,
        number: int,
        dpi: int
    ) -> Image.Image:
        """Render a page from an already opened PDF document."""

        page = document[number - 1]

        try:
            bitmap = page.render(scale=dpi / 72)

            try:
                return bitmap.to_pil().copy()
            finally:
                bitmap.close()

        finally:
            page.close()

    def scan(
        self,
        file: str | Path,
        output: str | Path,
        dpi: int = 300,
        mode: str = "auto",
        preserve_layout: bool = True,
        progress_callback=None
    ) -> Path:
        """Extract every page, save checkpoints and resume interrupted scans."""

        file = Path(file)
        output = Path(output)

        if dpi <= 0:
            raise ValueError("DPI must be positive")

        if mode not in ("auto", "text", "ocr"):
            raise ValueError(f"Invalid extraction mode: {mode}")

        extractor = PDFExtractor(file.parent)

        output.mkdir(parents=True, exist_ok=True)
        manifest = output / "manifest.json"

        with ExitStack() as stack:  # Manage multiple open resources together

            reader = None
            document = None

            if mode != "ocr":
                stream = stack.enter_context(file.open("rb"))
                reader = PdfReader(stream)

            if mode != "text":
                document = stack.enter_context(pdfium.PdfDocument(file))

            total_pages = (
                len(reader.pages) if reader is not None
                else len(document)
            )

            if document is not None and len(document) != total_pages:
                raise ValueError("PDF readers disagree on page count")

            metadata = {
                "source": file.name,
                "sha256": self.file_hash(file),
                "total_pages": total_pages,
                "dpi": dpi,
                "mode": mode,
                "preserve_layout": preserve_layout,
                "min_characters": self.pipeline.min_characters,
                "hardware": self.processor.get_hardware()
            }

            if manifest.exists():

                previous = json.loads(manifest.read_text())

                if previous != metadata:
                    raise ValueError("Checkpoint configuration mismatch")

            else:
                self.save_json(manifest, metadata)

            # Process every physical page, including blank pages.
            for number in range(1, total_pages + 1):

                checkpoint = output / f"page_{number:04d}.json"

                if checkpoint.exists():

                    record = json.loads(checkpoint.read_text())

                    if (
                        record.get("page_number") != number
                        or not isinstance(record.get("text"), str)
                    ):
                        raise ValueError("Invalid page checkpoint")

                    if progress_callback:
                        progress_callback(number, total_pages)
                    continue  # Skip pages that have already been saved

                embedded_text = ""

                if reader is not None:
                    embedded_text = extractor.extract_page_text(
                        reader.pages[number - 1],
                        preserve_layout
                    )

                # Pass a rendering function without executing it yet.
                render_image = (
                    lambda: self.render_page(document, number, dpi)
                ) if document is not None else None

                record = self.pipeline.extract_page(
                    file,
                    number,
                    embedded_text,
                    mode=mode,
                    dpi=dpi,
                    render_image=render_image
                )

                self.save_json(checkpoint, record)
                if progress_callback:
                    progress_callback(number, total_pages)

                print(
                    f"{file.name}: {number}/{total_pages} "
                    f"[{record['method']}]",
                    flush=True
                )

        return output

    def scan_directory(
        self,
        directory: str | Path,
        output: str | Path,
        mode: str = "auto",
        dpi: int = 300,
        preserve_layout: bool = True
    ) -> list[Path]:
        """Discover and process every PDF in a directory."""

        extractor = PDFExtractor(directory)
        results = []

        for file in extractor.find_pdfs():

            destination = Path(output) / file.name

            result = self.scan(
                file,
                destination,
                dpi=dpi,
                mode=mode,
                preserve_layout=preserve_layout
            )

            results.append(result)

        return results
