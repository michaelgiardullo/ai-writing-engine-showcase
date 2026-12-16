from unittest.mock import Mock, patch
import sys

import pytest
from PIL import Image

from src.extraction.ocr import OCRBackend, OCRProcessor


def processor_for(system, backend="auto"):
    """Build a processor with simulated operating system and hardware."""
    with patch("platform.system", return_value=system), patch.object(OCRProcessor, "detect_nvidia", return_value=None):
        return OCRProcessor(backend)


@pytest.mark.parametrize("system", ["Linux", "Windows"])
def test_auto_cuda_without_nvidia_smi(system):
    """CUDA availability, not a particular GPU name or CLI, controls selection."""
    processor = processor_for(system)
    with patch.object(processor, "get_gpu_reader", return_value=Mock()):
        assert processor.resolve_backend() == OCRBackend.CUDA


def test_auto_vision():
    """Prefer Apple Vision on macOS."""
    processor = processor_for("Darwin")
    with patch.dict(sys.modules, {"ocrmac": Mock()}):
        assert processor.resolve_backend() == OCRBackend.VISION


@pytest.mark.parametrize("system", ["Linux", "Windows"])
def test_auto_cpu(system):
    """Fall back to installed CPU OCR when CUDA initialization is unavailable."""
    processor = processor_for(system)
    with patch.object(processor, "get_gpu_reader", return_value=None), patch("shutil.which", return_value="/bin/tesseract"):
        assert processor.resolve_backend() == OCRBackend.TESSERACT


def test_explicit_cuda_never_falls_back():
    """Explicit GPU requests fail instead of using CPU."""
    processor = processor_for("Linux", "cuda")
    with patch.object(processor, "get_gpu_reader", return_value=None), pytest.raises(RuntimeError, match="explicitly requested"):
        processor.resolve_backend()


def test_explicit_cpu_skips_gpu():
    """CPU selection does not initialize the GPU model."""
    processor = processor_for("Linux", "tesseract")
    with patch.object(processor, "get_gpu_reader") as gpu, patch("shutil.which", return_value="/bin/tesseract"):
        assert processor.resolve_backend() == OCRBackend.TESSERACT
        gpu.assert_not_called()


def test_vision_wrong_platform():
    """Reject Apple Vision on non-Apple operating systems."""
    with pytest.raises(RuntimeError, match="requires macOS"):
        processor_for("Linux", "vision").resolve_backend()


def test_no_backend():
    """Report missing engines without installing anything."""
    processor = processor_for("Linux")
    with patch.object(processor, "get_gpu_reader", return_value=None), patch("shutil.which", return_value=None):
        with pytest.raises(RuntimeError, match="No usable"):
            processor.resolve_backend()


def test_invalid_backend():
    """Reject unrecognized configuration."""
    with pytest.raises(ValueError):
        OCRProcessor("unknown")


def test_environment_override(monkeypatch):
    """Allow a standalone caller to configure the backend via environment."""
    monkeypatch.setenv("OCR_BACKEND", "tesseract")
    assert OCRProcessor().backend == OCRBackend.TESSERACT


def test_selection_cached():
    """Do not switch engines mid-document."""
    processor = processor_for("Linux")
    with patch.object(processor, "get_gpu_reader", return_value=Mock()) as gpu:
        assert processor.resolve_backend() == OCRBackend.CUDA
        assert processor.resolve_backend() == OCRBackend.CUDA
        gpu.assert_called_once()


def test_inference_failure_propagates():
    """Do not silently retry a failed GPU page on CPU."""
    processor = processor_for("Linux")
    processor._gpu_reader = Mock()
    with patch.object(processor, "get_gpu_reader", return_value=processor._gpu_reader), patch.object(processor, "recognize_gpu", side_effect=RuntimeError("inference failed")), patch.object(processor, "recognize_tesseract") as cpu:
        with Image.new("RGB", (10, 10)) as image:
            with pytest.raises(RuntimeError, match="inference failed"):
                processor.recognize_image(image)
        cpu.assert_not_called()
