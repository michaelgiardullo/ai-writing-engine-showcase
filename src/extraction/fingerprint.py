import hashlib
from typing import BinaryIO


def fingerprint(stream: BinaryIO) -> str:
    """Hash the complete binary file and restore its original stream position."""
    position = stream.tell()
    try:
        stream.seek(0)
        # Hash incrementally rather than loading the entire document into memory.
        return hashlib.file_digest(stream, "sha256").hexdigest()
    finally:
        stream.seek(position)
