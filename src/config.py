from pathlib import Path
from src.extraction.ocr import OCRBackend
from pydantic import DirectoryPath, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Load and validate environment-specific application settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"  # Legacy .env settings are ignored; no cloud integration.
    )

    data_root: DirectoryPath
    ocr_backend: OCRBackend = OCRBackend.AUTO
    # Keep active SQLite state on the local machine.
    job_database: Path = Field(default_factory=lambda: Path(__file__).resolve().parent.parent / "data" / "jobs.sqlite3")

    def get_collection_path(self, collection: str) -> Path:
        """Return the directory of an existing collection."""

        # Only accept a single directory name, not a filesystem path.
        if not collection or not collection.replace("_", "").replace("-", "").isalnum():
            raise ValueError(f"Invalid collection name: {collection}")

        # Construct a platform-independent filesystem path.
        directory = self.data_root / collection

        if not directory.is_dir():
            raise NotADirectoryError(
                f"Collection directory not found: {directory}"
            )

        return directory
