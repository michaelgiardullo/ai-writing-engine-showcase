# OCR backends

All OCR adapters return text, confidence (0–1), and normalized bottom-left bounding boxes. Hardware detection does not prove CUDA works; the GPU reader checks PyTorch separately.

- macOS: install the base requirements, which include ocrmac only on Darwin.
- Linux CPU (Debian/Ubuntu): install system packages `tesseract-ocr tesseract-ocr-eng`, then the base Python requirements.
- Linux NVIDIA: install compatible CUDA-enabled PyTorch and torchvision using the official PyTorch selector, then `python -m pip install easyocr`. Prepare the English EasyOCR models explicitly with `python -c 'import easyocr; easyocr.Reader(["en"], gpu=True)'`. This preparation downloads models. During normal processing downloads are disabled. Tesseract remains the fallback when CUDA or optional libraries are unavailable. A recognition failure after successful initialization is propagated, not silently treated as a blank page.
- The current OCR adapters use English; other OCR languages need an explicit configuration extension.
- Start a new output directory after changing OCR hardware/backend or model files. The old manifest tracks hardware, not the exact backend/model version.
- Actual CUDA quality and speed must be tested on NVIDIA hardware; mocked tests only validate dispatch and format conversion.

References: https://www.jaided.ai/easyocr/documentation/ and https://tesseract-ocr.github.io/tessdoc/Command-Line-Usage.html

## Backend configuration

Set OCR_BACKEND=auto (default), vision, cuda or tesseract in the application .env. Application callers should pass Settings.ocr_backend into OCRProcessor; standalone callers may pass the backend directly or set the shell environment variable. Automatic mode prefers Apple Vision on macOS and CUDA on Linux/Windows, then Tesseract if initialization is unavailable. Explicit requests fail rather than silently switching engines. No automatic installations or model downloads. Once selected, the engine stays fixed for that processor instance; inference failures propagate. Changing configuration requires a new extraction checkpoint directory. Native Windows and macOS routing are unit-tested, not verified on real hardware in the automated suite.
