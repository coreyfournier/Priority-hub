"""Text from a PDF, page by page, for search. No OCR: a scanned PDF (pictures of pages) has no text and gives none.

Used by the folder collector (a PDF in a watched folder) and the indexer (a PDF attached to a note). Needs pypdf; the
work-PC collector reports a missing pypdf instead of failing. Limits keep a huge or hostile file from tying up the
collector or indexer: pages, characters, and bytes.
"""
import io
import logging
from pathlib import Path

MAX_BYTES = 50_000_000
MAX_PAGES = 500
MAX_CHARS = 2_000_000


class PdfError(Exception):
    """The PDF can't be read: encrypted with a password, damaged, too big, or pypdf isn't installed."""


def available() -> bool:
    try:
        import pypdf  # noqa: F401
    except ImportError:
        return False
    return True


def pages(source: Path | bytes) -> list[str]:
    """Each page's text, in order, stripped ("" for a page with no text)."""
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise PdfError("pypdf is not installed (py -m pip install pypdf)") from e
    logging.getLogger("pypdf").setLevel(logging.ERROR)  # a damaged file is reported once, as PdfError
    if isinstance(source, Path):
        if source.stat().st_size > MAX_BYTES:
            raise PdfError(f"larger than {MAX_BYTES // 1_000_000} MB")
        data = source.read_bytes()
    else:
        data = source
        if len(data) > MAX_BYTES:
            raise PdfError(f"larger than {MAX_BYTES // 1_000_000} MB")
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            # many PDFs are "encrypted" with an empty password only to stop editing: those still open
            try:
                ok = reader.decrypt("")
            except Exception:
                ok = 0
            if not ok:
                raise PdfError("encrypted with a password")
        out, total = [], 0
        for page in reader.pages[:MAX_PAGES]:
            text = (page.extract_text() or "").replace("\x00", "").strip()
            if total + len(text) > MAX_CHARS:
                out.append(text[:max(0, MAX_CHARS - total)])
                break
            out.append(text)
            total += len(text)
        return out
    except PdfError:
        raise
    except Exception as e:
        raise PdfError(f"unreadable ({type(e).__name__})") from e


def to_markdown(page_texts: list[str]) -> str:
    """One "## Page N" section per page that has text, so a search result names its page. "" when no page has text
    (a scanned PDF)."""
    parts = [f"## Page {n}\n\n{_no_headings(t)}" for n, t in enumerate(page_texts, 1) if t]
    return "\n\n".join(parts)


def _no_headings(text: str) -> str:
    # a line of the PDF that starts with "#" must not start a new section of its own
    return "\n".join(" " + line if line.startswith("#") else line for line in text.splitlines())
