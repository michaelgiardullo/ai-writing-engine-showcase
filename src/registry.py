import shutil
from pathlib import Path, PureWindowsPath
from threading import Lock
from typing import BinaryIO

from src.extraction.fingerprint import fingerprint
from src.config import Settings
from src.extraction.pdf import PDFExtractor


class DocumentRegistry:
    """Provide access to registered document collections."""

    def __init__(self, settings: Settings) -> None:
        """Initialize the registry with application settings."""

        self.settings = settings
        self._upload_lock = Lock()  # Serialize duplicate checks and writes in this process.

    def count_documents(self, collection: str) -> int:
        """Return the number of PDF documents in a collection."""

        directory = self.settings.get_collection_path(collection)

        extractor = PDFExtractor(directory)

        return len(extractor.find_pdfs())

    def find_duplicate(self, collection: str, sha256: str) -> Path | None:
        """Return an existing PDF with identical bytes in the target collection."""
        directory = self.settings.get_collection_path(collection)

        for path in PDFExtractor(directory).find_pdfs():
            with path.open("rb") as stream:
                if fingerprint(stream) == sha256:
                    return path

        return None

    def save_document(
        self, collection: str, filename: str, stream: BinaryIO, sha256: str
    ) -> Path:
        """Save a validated PDF without overwriting or duplicating a source file.

        The caller supplies the fingerprint of the same validated binary stream.
        Raise FileExistsError for duplicate content or an occupied filename.
        """
        # Reject path separators and Windows-invalid filenames on every platform.
        if (
            not filename or filename != filename.strip()
            or any(char in '<>:"/\\|?*' or ord(char) < 32 for char in filename)
            or PureWindowsPath(filename).is_reserved()
            or Path(filename).suffix.lower() != ".pdf"
        ):
            raise ValueError("Invalid PDF filename")

        directory = self.settings.get_collection_path(collection)
        destination = directory / filename

        # Keep the duplicate check and write together for concurrent API requests.
        with self._upload_lock:
            duplicate = self.find_duplicate(collection, sha256)
            if duplicate is not None:
                raise FileExistsError(f"Duplicate document: {duplicate.name}")

            position = stream.tell()
            created = False
            try:
                stream.seek(0)
                # Exclusive binary creation refuses to overwrite an existing file.
                with destination.open("xb") as output:
                    created = True
                    shutil.copyfileobj(stream, output, length=1024 * 1024)
            except FileExistsError as error:
                if created:
                    destination.unlink(missing_ok=True)
                    raise
                raise FileExistsError(f"Filename already exists: {filename}") from error
            except Exception:
                # Remove only the incomplete file created by this request.
                if created:
                    destination.unlink(missing_ok=True)
                raise
            finally:
                stream.seek(position)

        return destination
