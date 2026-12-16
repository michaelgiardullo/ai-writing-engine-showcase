from pathlib import Path
from typing import Callable
from PIL import Image
from src.extraction.ocr import OCRProcessor


class ExtractionPipeline:
    """Coordinate standard text extraction and OCR."""

    def __init__(
        self,
        processor: OCRProcessor,
        min_characters: int = 100
    ) -> None:
        """Initialize the pipeline with an OCR processor and text threshold."""

        if min_characters < 1:
            raise ValueError("Minimum characters must be positive")

        self.processor = processor
        self.min_characters = min_characters

    def count_characters(self, text: str) -> int:
        """Count characters while excluding whitespace."""

        return len("".join(text.split()))  # Remove whitespace before counting

    def select_method(
        self,
        text: str,
        mode: str = "auto"
    ) -> str:
        """Determine whether a page requires standard extraction or OCR."""

        if mode not in ("auto", "text", "ocr"):
            raise ValueError(f"Invalid extraction mode: {mode}")

        if mode != "auto":
            return mode  # Respect the user's explicit selection

        if self.count_characters(text) < self.min_characters:
            return "ocr"

        return "text"

    def extract_page(
        self,
        file: str | Path,
        page_number: int,
        embedded_text: str,
        mode: str = "auto",
        dpi: int = 300,
        render_image: Callable[[], Image.Image] | None = None
    ) -> dict:
        """Extract a page using the selected method and retain source evidence."""

        method = self.select_method(embedded_text, mode)

        text = embedded_text
        blocks = []
        ocr_attempted = method == "ocr"

        if ocr_attempted:

            # Reuse an open document when a rendering function is supplied.
            image = (
                render_image() if render_image is not None
                else self.processor.render_page(file, page_number, dpi)
            )

            with image:
                blocks = self.processor.recognize_image(image)

            ocr_text = "\n".join(
                block["text"] for block in blocks
            )  # Combine recognized blocks into one string

            if mode == "auto" and not ocr_text.strip() and embedded_text.strip():
                method = "text"  # Retain embedded text if OCR finds nothing
            else:
                text = ocr_text

        return {
            "page_number": page_number,
            "method": method,
            "text": text,
            "embedded_text": embedded_text,
            "ocr_attempted": ocr_attempted,
            "ocr_blocks": blocks,
            "needs_review": self.count_characters(text) < self.min_characters
        }
