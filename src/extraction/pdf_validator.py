from typing import BinaryIO

from pypdf import PdfReader
from pypdf.errors import PdfReadError


class PDFValidator:
    """Validate PDF files before document registration and processing."""

    def validate(self, stream: BinaryIO) -> int:
        """Return the page count of a readable, unencrypted PDF.

        Raise ValueError if the file is not a supported PDF.
        Restore the original stream position even when validation fails.
        """
        position = stream.tell()

        try:
            stream.seek(0)

            # Inspect the actual binary signature, not the filename or MIME type.
            if stream.read(5) != b"%PDF-":
                raise ValueError("Invalid PDF signature")

            # Rewind so the parser receives the complete document.
            stream.seek(0)
            reader = PdfReader(stream, strict=False)

            if reader.is_encrypted:
                raise ValueError("Encrypted PDFs are not supported")

            page_count = len(reader.pages)

            if page_count == 0:
                raise ValueError("PDF contains no pages")

            return page_count

        except (PdfReadError, EOFError, OSError, KeyError, TypeError, RecursionError) as error:
            raise ValueError("Unable to read PDF structure") from error

        finally:
            # The caller can reuse the stream for hashing or permanent storage.
            stream.seek(position)
