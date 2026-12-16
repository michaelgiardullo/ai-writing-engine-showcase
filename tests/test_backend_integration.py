import json
import platform
import shutil
import sys
from unittest.mock import Mock, patch

import pytest
from PIL import Image, ImageDraw, ImageFont

from src.chunking.ollama import OllamaBoundaryModel
from src.extraction.ocr import OCRProcessor


def test_gpu_result_conversion():
    """Verify EasyOCR pixel boxes become the normalized bottom-left OCR format."""
    reader = Mock()
    reader.readtext.return_value = [
        ([[10, 20], [60, 20], [60, 30], [10, 30]], "Example", 0.95)
    ]
    numpy = Mock()  # Avoid installing the optional GPU stack just to test conversion.
    with patch.dict(sys.modules, {"numpy": numpy}):
        with Image.new("RGB", (100, 100)) as image:
            blocks = OCRProcessor().recognize_gpu(image, reader)
    assert blocks[0]["text"] == "Example"
    assert blocks[0]["confidence"] == pytest.approx(0.95)
    assert blocks[0]["bounds"] == pytest.approx([0.1, 0.7, 0.5, 0.1])
    reader.readtext.assert_called_once_with(numpy.asarray.return_value, detail=1, paragraph=False)


@pytest.mark.skipif(platform.system() != "Linux" or not shutil.which("tesseract"),
                    reason="Real Linux Tesseract installation required")
def test_linux_real_ocr(tmp_path):
    """Render a synthetic scanned PDF and verify actual CPU OCR text recovery."""
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 40)
    except OSError:
        pytest.skip("Synthetic test requires DejaVu Sans")
    pdf = tmp_path / "scan.pdf"
    with Image.new("RGB", (1000, 250), "white") as image:
        draw = ImageDraw.Draw(image)
        draw.text((45, 50), "Every scene has a purpose.", font=font, fill="black")
        draw.text((45, 125), "Characters reveal themselves through action.", font=font, fill="black")
        image.save(pdf, resolution=150)
    processor = OCRProcessor("tesseract")  # Force CPU even on a GPU workstation.
    with processor.render_page(pdf, 1) as page:
        blocks = processor.recognize_image(page)
    assert " ".join(block["text"] for block in blocks) == (
        "Every scene has a purpose. Characters reveal themselves through action."
    )
    assert all(0 <= value <= 1 for block in blocks for value in block["bounds"])


def test_ollama_http_contract():
    """Verify the exact HTTP request and extract the assistant content without inference."""
    model = OllamaBoundaryModel("test-model", timeout=5, context_tokens=4096)
    with patch("src.chunking.ollama.urlopen") as call:
        response = call.return_value.__enter__.return_value
        response.read.return_value = json.dumps({
            "done": True, "done_reason": "stop",
            "message": {"content": '{"units":[]}'}
        }).encode("utf-8")
        assert model("test prompt") == '{"units":[]}'
        request = call.call_args.args[0]  # Access the positional Request passed to urlopen.
        payload = json.loads(request.data)
        assert request.full_url == "http://127.0.0.1:11434/api/chat"
        assert payload["model"] == "test-model"
        assert payload["messages"][0]["content"] == "test prompt"
        assert payload["stream"] is False
        assert payload["options"]["num_ctx"] == 4096
        assert call.call_args.kwargs["timeout"] == 5


def test_ollama_truncated_response():
    """Reject a model response that ended due to its generation limit."""
    model = OllamaBoundaryModel("test-model")
    with patch("src.chunking.ollama.urlopen") as call:
        response = call.return_value.__enter__.return_value
        response.read.return_value = json.dumps({
            "done": True, "done_reason": "length",
            "message": {"content": "{}"}
        }).encode("utf-8")
        with pytest.raises(ValueError, match="Incomplete"):
            model("test prompt")
