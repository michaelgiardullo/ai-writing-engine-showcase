from unittest.mock import patch

from src.extraction.ocr import OCRProcessor


def test_mac_detection():

    """Simulate macOS hardware and verify that it is identified correctly."""
    with patch("platform.system", return_value="Darwin"):
        with patch("platform.machine", return_value="arm64"):
            with patch("shutil.which", return_value=None):
                processor = OCRProcessor()

    assert processor.os == "Darwin"
    assert processor.architecture == "arm64"
    assert processor.nvidia_gpus is None


def test_nvidia_detection():

    """Simulate NVIDIA command output and verify GPU name detection."""
    with patch("shutil.which", return_value="/usr/bin/nvidia-smi"):
        with patch("subprocess.run") as command:

            command.return_value.stdout = "NVIDIA RTX 5090\n"

            processor = OCRProcessor()

    assert processor.nvidia_gpus == ["NVIDIA RTX 5090"]


def test_nvidia_unavailable():

    """Verify that missing NVIDIA utilities are handled gracefully."""
    with patch("shutil.which", return_value=None):
        processor = OCRProcessor()

    assert processor.nvidia_gpus is None
