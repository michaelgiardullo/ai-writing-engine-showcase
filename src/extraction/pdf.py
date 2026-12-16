from pathlib import Path
from pypdf import PdfReader, PageObject


class PDFExtractor:
    """Discover PDF documents and extract their embedded text."""

    def __init__(self, directory: str | Path) -> None:
        """Initialize the extractor and validate the source directory."""

        self.directory = Path(directory)

        if not self.directory.exists():
            raise FileNotFoundError(f"Directory not found: {self.directory}")

        if not self.directory.is_dir():
            raise NotADirectoryError(f"Not a directory: {self.directory}")

    def find_pdfs(self) -> list[Path]:
        """Return a sorted list of PDF files in the source directory."""

        files = []

        for file in self.directory.iterdir():
            if file.is_file() and file.suffix.lower() == ".pdf":
                files.append(file)

        return sorted(files)

    def extract_page_text(
        self,
        page: PageObject,
        preserve_layout: bool = True
    ) -> str:
        """Extract embedded text from an individual PDF page."""

        if page.get("/Contents") is None:
            return ""  # A page without a content stream is empty

        mode = "layout" if preserve_layout else "plain"

        return page.extract_text(extraction_mode=mode)

    def extract_pages(
        self,
        file: str | Path,
        preserve_layout: bool = True
    ) -> list[dict]:
        """Extract every page and retain its original page number."""

        pages = []

        with Path(file).open("rb") as stream:
            reader = PdfReader(stream)

            for number, page in enumerate(reader.pages, start=1):

                pages.append({
                    "page_number": number,
                    "text": self.extract_page_text(page, preserve_layout)
                })

        return pages
