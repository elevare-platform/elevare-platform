"""Unit tests for Layer 1: PDF text extraction."""

from unittest.mock import MagicMock, patch

from app.core.cv_pipeline.layer1_extraction import extract_text_from_pdf


def make_minimal_pdf() -> bytes:
    return b"%PDF-1.4 fake pdf content for testing purposes and extraction"


def make_long_text() -> str:
    return "A" * 200


# ── pdfplumber path ───────────────────────────────────────────────────────────


@patch("app.core.cv_pipeline.layer1_extraction.pdfplumber")
def test_pdfplumber_success(mock_pdfplumber):
    mock_page = MagicMock()
    mock_page.extract_text.return_value = make_long_text()
    mock_pdf = MagicMock()
    mock_pdf.pages = [mock_page]
    mock_pdfplumber.open.return_value.__enter__ = lambda s: mock_pdf
    mock_pdfplumber.open.return_value.__exit__ = MagicMock(return_value=False)

    result = extract_text_from_pdf(make_minimal_pdf())

    assert result.success is True
    assert result.method_used == "pdfplumber"
    assert result.is_scanned is False
    assert result.ocr_used is False
    assert len(result.text) > 150


@patch("app.core.cv_pipeline.layer1_extraction.pdfplumber")
@patch("app.core.cv_pipeline.layer1_extraction.fitz")
def test_pymupdf_fallback_when_pdfplumber_short(mock_fitz, mock_pdfplumber):
    mock_page_plumber = MagicMock()
    mock_page_plumber.extract_text.return_value = "too short"
    mock_pdf_plumber = MagicMock()
    mock_pdf_plumber.pages = [mock_page_plumber]
    mock_pdfplumber.open.return_value.__enter__ = lambda s: mock_pdf_plumber
    mock_pdfplumber.open.return_value.__exit__ = MagicMock(return_value=False)

    mock_fitz_page = MagicMock()
    mock_fitz_page.get_text.return_value = make_long_text()
    mock_fitz_doc = MagicMock()
    mock_fitz_doc.__iter__ = MagicMock(return_value=iter([mock_fitz_page]))
    mock_fitz_doc.__len__ = MagicMock(return_value=1)
    mock_fitz.open.return_value = mock_fitz_doc

    result = extract_text_from_pdf(make_minimal_pdf())

    assert result.success is True
    assert result.method_used == "pymupdf"


@patch("app.core.cv_pipeline.layer1_extraction.pdfinfo_from_bytes", lambda data: {"Pages": 1})
@patch("app.core.cv_pipeline.layer1_extraction.pdfplumber")
@patch("app.core.cv_pipeline.layer1_extraction.fitz")
@patch("app.core.cv_pipeline.layer1_extraction.convert_from_bytes")
@patch("app.core.cv_pipeline.layer1_extraction.pytesseract")
def test_ocr_fallback_for_scanned_pdf(
    mock_tesseract, mock_convert, mock_fitz, mock_pdfplumber
):
    # Both text extractors return short text
    mock_page = MagicMock()
    mock_page.extract_text.return_value = "x"
    mock_pdf = MagicMock()
    mock_pdf.pages = [mock_page]
    mock_pdfplumber.open.return_value.__enter__ = lambda s: mock_pdf
    mock_pdfplumber.open.return_value.__exit__ = MagicMock(return_value=False)

    mock_fitz_page = MagicMock()
    mock_fitz_page.get_text.return_value = "x"
    mock_doc = MagicMock()
    mock_doc.__iter__ = MagicMock(return_value=iter([mock_fitz_page]))
    mock_doc.__len__ = MagicMock(return_value=1)
    mock_fitz.open.return_value = mock_doc

    mock_convert.return_value = [MagicMock()]
    mock_tesseract.image_to_string.return_value = make_long_text()

    result = extract_text_from_pdf(make_minimal_pdf())

    assert result.success is True
    assert result.method_used == "tesseract"
    assert result.is_scanned is True
    assert result.ocr_used is True


@patch("app.core.cv_pipeline.layer1_extraction.pdfinfo_from_bytes", lambda data: {"Pages": 1})
@patch("app.core.cv_pipeline.layer1_extraction.pdfplumber")
@patch("app.core.cv_pipeline.layer1_extraction.fitz")
@patch("app.core.cv_pipeline.layer1_extraction.convert_from_bytes")
@patch("app.core.cv_pipeline.layer1_extraction.pytesseract")
def test_corrupted_pdf_returns_failure(
    mock_tesseract, mock_convert, mock_fitz, mock_pdfplumber
):
    mock_page = MagicMock()
    mock_page.extract_text.return_value = ""
    mock_pdf = MagicMock()
    mock_pdf.pages = [mock_page]
    mock_pdfplumber.open.return_value.__enter__ = lambda s: mock_pdf
    mock_pdfplumber.open.return_value.__exit__ = MagicMock(return_value=False)

    mock_fitz_page = MagicMock()
    mock_fitz_page.get_text.return_value = ""
    mock_doc = MagicMock()
    mock_doc.__iter__ = MagicMock(return_value=iter([mock_fitz_page]))
    mock_doc.__len__ = MagicMock(return_value=1)
    mock_fitz.open.return_value = mock_doc

    mock_convert.return_value = [MagicMock()]
    mock_tesseract.image_to_string.return_value = ""

    result = extract_text_from_pdf(b"corrupted")

    assert result.success is False
    assert result.error is not None


# ── OCR memory limits ─────────────────────────────────────────────────────────


class _Page:
    """A stand-in for one rendered page image; records whether it was closed."""

    def __init__(self, number):
        self.number = number
        self.closed = False

    def close(self):
        self.closed = True


def _scanned(monkeypatch, pages):
    """A PDF of `pages` pages with no text layer. Returns the pages rendered, in order; the
    fake renderer fails the test if a page is rendered while an earlier one is still open."""
    from app.core.cv_pipeline import layer1_extraction as layer1

    monkeypatch.setattr(layer1, "_extract_with_pdfplumber", lambda data: ("", pages))
    monkeypatch.setattr(layer1, "_extract_with_pymupdf", lambda data: ("", pages))
    monkeypatch.setattr(layer1, "pdfinfo_from_bytes", lambda data: {"Pages": str(pages)})

    rendered = []

    def convert(data, dpi, first_page, last_page):
        assert dpi == layer1.OCR_DPI
        # Never more than one page per call, and every earlier page already let go of.
        assert first_page == last_page
        assert all(page.closed for page in rendered)
        page = _Page(first_page)
        rendered.append(page)
        return [page]

    monkeypatch.setattr(layer1, "convert_from_bytes", convert)
    monkeypatch.setattr(
        layer1.pytesseract,
        "image_to_string",
        lambda image: f"Text read from scanned page number {image.number}. " * 3,
    )
    return rendered


def test_a_scan_is_read_one_page_at_a_time_and_each_page_is_let_go(monkeypatch):
    rendered = _scanned(monkeypatch, pages=3)

    result = extract_text_from_pdf(b"%PDF scanned")

    assert result.success is True and result.ocr_used is True
    assert [page.number for page in rendered] == [1, 2, 3]
    assert all(page.closed for page in rendered)
    assert result.page_count == 3


def test_a_long_scan_is_read_only_up_to_the_page_limit(monkeypatch):
    from app.core.cv_pipeline.layer1_extraction import OCR_MAX_PAGES

    rendered = _scanned(monkeypatch, pages=60)

    result = extract_text_from_pdf(b"%PDF scanned portfolio")

    assert len(rendered) == OCR_MAX_PAGES == 10
    assert "----- PAGE 10 -----" in result.text
    assert "----- PAGE 11 -----" not in result.text
    assert result.page_count == 60  # the document's real length, not the pages read


def test_the_text_read_from_a_short_scan_is_laid_out_exactly_as_before(monkeypatch):
    # The CV's hash is computed from this text, so a scan already in the pool must still
    # produce the same text, or a second copy of it would no longer be recognised.
    _scanned(monkeypatch, pages=2)

    result = extract_text_from_pdf(b"%PDF scanned")

    def page(number):
        return f"Text read from scanned page number {number}. " * 3

    assert result.text == (
        f"\n\n----- PAGE 1 -----\n\n{page(1)}" f"\n\n----- PAGE 2 -----\n\n{page(2)}"
    )
