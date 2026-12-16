import csv
import os
from enum import Enum
import io
import platform
import tempfile
import warnings
import shutil
import subprocess

from pathlib import Path
from PIL import Image
import pypdfium2 as pdfium


class OCRBackend(str, Enum):
    """Supported OCR engines and automatic selection."""

    AUTO = "auto"
    VISION = "vision"
    CUDA = "cuda"
    TESSERACT = "tesseract"


class OCRProcessor:

    def __init__(self, backend: OCRBackend | str | None = None) -> None:
        """Detect hardware and validate an optional OCR backend override."""
        self.backend = OCRBackend(backend if backend is not None else os.getenv("OCR_BACKEND", "auto"))
        self._selected_backend = None
        self.os = platform.system()
        self.architecture = platform.machine()
        self.nvidia_gpus = self.detect_nvidia()
        self._gpu_reader = None  # Cache the OCR model instead of loading it for each page
        self._gpu_checked = False

    def detect_nvidia(self) -> list[str] | None:

        """Return detected NVIDIA GPU names, or None if detection is unavailable."""
        executable = shutil.which("nvidia-smi")  # Locate NVIDIA utility

        if executable is None:
            return None

        try:
            result = subprocess.run(
                [
                    executable,
                    "--query-gpu=name",
                    "--format=csv,noheader"
                ],
                capture_output=True,  # Capture command output
                text=True,  # Decode output into a string
                check=True,  # Raise an exception on failure
                timeout=5
            )

        except (subprocess.SubprocessError, OSError):
            return None

        gpus = []

        for line in result.stdout.splitlines():
            if line.strip():
                gpus.append(line.strip())

        return gpus

    def get_hardware(self) -> dict:
        """Return the detected hardware and operating system as a dictionary."""
        return {
            "os": self.os,
            "architecture": self.architecture,
            "nvidia_gpus": self.nvidia_gpus,
            "ocr_backend": self.backend.value
        }

    def render_page(
        self, file: str | Path, page_number: int, dpi: int = 300
    ) -> Image.Image:

        """Convert a numbered PDF page into a PIL image at the requested resolution."""
        if dpi <= 0:
            raise ValueError("DPI must be positive")

        with pdfium.PdfDocument(file) as document:  # Automatically close PDF

            if not 1 <= page_number <= len(document):
                raise ValueError(f"Invalid page number: {page_number}")

            page = document[page_number - 1]  # Convert to zero-based index

            try:
                bitmap = page.render(scale=dpi / 72)  # Convert PDF units to pixels

                try:
                    image = bitmap.to_pil().copy()  # Preserve image independently
                finally:
                    bitmap.close()  # Release bitmap memory
            finally:
                page.close()  # Release PDF page resources

        return image

    def resolve_backend(self) -> OCRBackend:
        """Select and cache an available backend; explicit requests never fall back."""
        if self._selected_backend is not None:
            return self._selected_backend

        requested = self.backend
        if requested == OCRBackend.VISION:
            if self.os != "Darwin":
                raise RuntimeError("Apple Vision OCR requires macOS")
            from ocrmac import ocrmac  # Check availability without running inference.
            selected = OCRBackend.VISION
        elif requested == OCRBackend.CUDA:
            if self.os not in ("Linux", "Windows") or self.get_gpu_reader() is None:
                raise RuntimeError("CUDA OCR explicitly requested but unavailable")
            selected = OCRBackend.CUDA
        elif requested == OCRBackend.TESSERACT:
            if not shutil.which("tesseract"):
                raise RuntimeError("Tesseract OCR explicitly requested but unavailable")
            selected = OCRBackend.TESSERACT
        elif self.os == "Darwin":
            try:
                from ocrmac import ocrmac
                selected = OCRBackend.VISION
            except ImportError:
                warnings.warn("Apple Vision unavailable; checking Tesseract", RuntimeWarning)
                selected = OCRBackend.TESSERACT
        elif self.os in ("Linux", "Windows"):
            # PyTorch verifies CUDA even when nvidia-smi is absent from PATH.
            selected = (OCRBackend.CUDA if self.get_gpu_reader() is not None
                        else OCRBackend.TESSERACT)
        else:
            selected = OCRBackend.TESSERACT

        if selected == OCRBackend.TESSERACT and not shutil.which("tesseract"):
            raise RuntimeError("No usable OCR backend; Tesseract executable not found")

        self._selected_backend = selected
        return selected

    def recognize_image(self, image: Image.Image) -> list[dict]:
        """Route a page to the selected engine without changing output format."""
        backend = self.resolve_backend()
        if backend == OCRBackend.VISION:
            return self.recognize_vision(image)
        if backend == OCRBackend.CUDA:
            return self.recognize_gpu(image, self._gpu_reader)
        return self.recognize_tesseract(image)

    def recognize_vision(self, image: Image.Image) -> list[dict]:
        """Use Apple's native OCR and preserve its normalized bounding boxes."""
        from ocrmac import ocrmac  # Import only on macOS
        blocks = []
        for text, confidence, bounds in ocrmac.OCR(
            image, recognition_level="accurate"
        ).recognize():
            blocks.append({"text": text, "confidence": confidence, "bounds": list(bounds)})
        return blocks

    def get_gpu_reader(self):
        """Cache the CUDA model only when PyTorch and EasyOCR confirm GPU execution."""
        if self._gpu_checked:
            return self._gpu_reader
        self._gpu_checked = True
        try:
            import torch
            if torch.cuda.is_available():
                import easyocr
                # No implicit model downloads on a processing runner.
                reader = easyocr.Reader(["en"], gpu=True, download_enabled=False)
                if str(reader.device).startswith("cuda"):
                    self._gpu_reader = reader
        except (ImportError, RuntimeError, OSError) as error:
            warnings.warn(f"CUDA OCR initialization failed: {error}", RuntimeWarning)
        return self._gpu_reader

    def recognize_gpu(self, image: Image.Image, reader) -> list[dict]:
        """Recognize text on CUDA and convert pixel coordinates to the Vision convention."""
        import numpy as np
        with image.convert("RGB") as rgb:
            results = reader.readtext(np.asarray(rgb), detail=1, paragraph=False)
        blocks = []
        for corners, text, confidence in results:
            # EasyOCR supplies four pixel corners; convert to an enclosing rectangle.
            xs = [point[0] for point in corners]
            ys = [point[1] for point in corners]
            bounds = self.normalize_bounds(
                min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys), image.width, image.height
            )
            blocks.append({"text": text, "confidence": float(confidence), "bounds": bounds})
        return blocks

    def normalize_bounds(self, x, y, width, height, image_width, image_height) -> list[float]:
        """Convert top-left pixel coordinates to normalized bottom-left coordinates."""
        return [float(x / image_width), float(1 - (y + height) / image_height),
                float(width / image_width), float(height / image_height)]

    def recognize_tesseract(self, image: Image.Image) -> list[dict]:
        """Run CPU OCR and combine Tesseract TSV words into physical text lines."""
        executable = shutil.which("tesseract")
        if executable is None:
            raise RuntimeError("Tesseract executable is required for CPU OCR")
        # TemporaryDirectory automatically removes the image when the command finishes.
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "page.png"
            image.save(file)
            result = subprocess.run(
                [executable, str(file), "stdout", "-l", "eng", "tsv"],
                capture_output=True, text=True, check=True, timeout=120
            )
        return self.parse_tesseract(result.stdout, image.width, image.height)

    def parse_tesseract(self, text: str, width: int, height: int) -> list[dict]:
        """Group TSV words by block/paragraph/line and normalize confidence and geometry."""
        lines = {}
        for row in csv.DictReader(io.StringIO(text), delimiter="\t"):
            if row["level"] != "5" or not row["text"].strip():
                continue
            # Tuple keys distinguish equal line numbers in different paragraphs or blocks.
            key = (row["page_num"], row["block_num"], row["par_num"], row["line_num"])
            lines.setdefault(key, []).append(row)
        blocks = []
        for words in lines.values():
            x = min(int(word["left"]) for word in words)
            y = min(int(word["top"]) for word in words)
            right = max(int(word["left"]) + int(word["width"]) for word in words)
            bottom = max(int(word["top"]) + int(word["height"]) for word in words)
            confidence = sum(float(word["conf"]) for word in words) / (100 * len(words))
            blocks.append({
                "text": " ".join(word["text"] for word in words),
                "confidence": max(0.0, min(1.0, confidence)),
                "bounds": self.normalize_bounds(x, y, right - x, bottom - y, width, height)
            })
        return blocks
