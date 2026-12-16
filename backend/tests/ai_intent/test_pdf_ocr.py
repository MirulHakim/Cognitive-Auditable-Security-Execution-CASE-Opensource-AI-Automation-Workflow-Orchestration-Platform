"""CASE — scanned PDF intake through the image OCR path.

The PDFs here are built with PyMuPDF, so the text layer, page count and page
geometry are real. The Tesseract engine is a double: these tests prove what the
reader does with a scan (page count, rendered pixels, time budget, language and
missing-engine errors), not the OCR model's accuracy. Real recognition of a
scanned PDF is covered by the integration test in `test_ocr_engine.py`.
"""

from __future__ import annotations

import io
import os
import sys
from typing import Any, Callable

import pytest

from src.ai_intent import file_reader
from src.ai_intent.file_reader import FileReadError, read_upload


class _Settings:
    def __init__(self, **overrides: Any) -> None:
        self.ocr_enabled = True
        self.ocr_lang = "eng+msa"
        self.ocr_max_pixels = 40_000_000
        self.ocr_min_width = 0
        self.max_text_chars = 40_000
        self.ocr_timeout_seconds = 60.0
        self.tessdata_dir = ""
        self.ocr_pdf_dpi = 200
        self.ocr_pdf_max_pages = 10
        for key, value in overrides.items():
            setattr(self, key, value)


class _Engine:
    """A stand-in for the pytesseract module, including language listing."""

    class Output:
        DICT = "dict"

    class TesseractNotFoundError(Exception):
        pass

    class TesseractError(Exception):
        pass

    def __init__(
        self,
        pages: list[list[str]] | None = None,
        conf: float = 90.0,
        languages: tuple[str, ...] = ("eng", "msa", "osd"),
        after_call: Callable[[], None] | None = None,
    ) -> None:
        self._pages = pages if pages is not None else [["Scanned page text"]]
        self._conf = conf
        self._languages = list(languages)
        self._after_call = after_call
        self.calls: list[dict[str, Any]] = []

    def get_languages(self, config: str = "") -> list[str]:
        self.calls.append({"listing": True, "config": config})
        return list(self._languages)

    def image_to_data(
        self, image: Any, lang: str = "eng", output_type: Any = None, **kwargs: Any
    ) -> dict:
        index = len(self.ocr_calls())
        self.calls.append(
            {
                "lang": lang,
                "size": image.size,
                "mode": image.mode,
                "output": output_type,
                "tessdata": os.environ.get("TESSDATA_PREFIX"),
                **kwargs,
            }
        )
        if self._after_call is not None:
            self._after_call()
        lines = self._pages[min(index, len(self._pages) - 1)]
        text: list[str] = []
        scores: list[float] = []
        numbers: list[int] = []
        for number, line in enumerate(lines):
            for word in line.split():
                text.append(word)
                scores.append(self._conf)
                numbers.append(number)
        return {
            "text": text,
            "conf": scores,
            "block_num": [1] * len(text),
            "par_num": [1] * len(text),
            "line_num": numbers,
        }

    def ocr_calls(self) -> list[dict[str, Any]]:
        return [call for call in self.calls if "listing" not in call]


def _page_png(text: str = "scan") -> bytes:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (400, 120), "white")
    ImageDraw.Draw(image).text((10, 40), text, fill="black")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _scanned_pdf(pages: int = 1) -> bytes:
    """A real PDF with `pages` image-only pages and no text layer."""
    import pymupdf

    png = _page_png()
    document = pymupdf.open()
    try:
        for _ in range(pages):
            page = document.new_page(width=595, height=842)  # A4 in points
            page.insert_image(pymupdf.Rect(40, 60, 555, 220), stream=png)
        return document.tobytes()
    finally:
        document.close()


def _mixed_pdf(*, typed_first: bool = True) -> bytes:
    """A real PDF with one typed page and one image-only page."""
    import pymupdf

    png = _page_png()
    document = pymupdf.open()
    try:
        for typed in ((True, False) if typed_first else (False, True)):
            page = document.new_page(width=595, height=842)  # A4 in points
            if typed:
                page.insert_text(
                    (72, 72),
                    "This typed page keeps its own text layer.",
                )
            else:
                page.insert_image(pymupdf.Rect(40, 60, 555, 220), stream=png)
        return document.tobytes()
    finally:
        document.close()


def _typed_pdf(pages: int = 1) -> bytes:
    """A real PDF that has a typed text layer, so OCR must not run."""
    import pymupdf

    document = pymupdf.open()
    try:
        for _ in range(pages):
            page = document.new_page(width=595, height=842)
            page.insert_text(
                (72, 72),
                "This typed letter already has a complete text layer of its own.",
            )
        return document.tobytes()
    finally:
        document.close()


@pytest.fixture(autouse=True)
def _clear_language_cache():
    file_reader._LANGUAGE_CACHE.clear()
    yield
    file_reader._LANGUAGE_CACHE.clear()


def _install(monkeypatch: pytest.MonkeyPatch, engine: Any, **settings: Any) -> None:
    monkeypatch.setattr(file_reader, "get_ai_settings", lambda: _Settings(**settings))
    monkeypatch.setitem(sys.modules, "pytesseract", engine)


def test_a_scanned_pdf_is_read_page_by_page_through_the_image_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine(
        pages=[["Aduan kerosakan halaman satu"], ["Laporan halaman dua"]], conf=91.5
    )
    _install(monkeypatch, engine, ocr_lang="eng+msa")

    reading = read_upload(
        file_name="scan.pdf", mime_type="application/pdf", data=_scanned_pdf(2)
    )

    assert reading["method"] == "pdf-ocr"
    assert reading["pages"] == 2
    assert reading["text"] == "Aduan kerosakan halaman satu\nLaporan halaman dua"
    assert reading["confidence"] == 91.5
    assert reading["lowConfidence"] is False
    assert reading["language"] == "eng+msa"
    assert reading["languagesRequested"] == "eng+msa"
    assert reading["languageFallback"] is False
    assert reading["truncated"] is False
    # Each page goes through the same grayscale image OCR path as an upload.
    calls = engine.ocr_calls()
    assert len(calls) == 2
    assert [call["mode"] for call in calls] == ["L", "L"]
    assert all(call["size"][0] > 0 and call["size"][1] > 0 for call in calls)


def test_a_mixed_pdf_ocrs_only_the_page_without_a_text_layer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine(pages=[["Scanned page text"]], conf=88.0)
    _install(monkeypatch, engine)

    reading = read_upload(
        file_name="mixed.pdf", mime_type="application/pdf", data=_mixed_pdf()
    )

    assert reading["method"] == "pdf-ocr"
    assert reading["pages"] == 2
    # The typed page is kept as it is; only the scanned page goes to OCR.
    assert reading["text"] == (
        "This typed page keeps its own text layer.\nScanned page text"
    )
    assert reading["confidence"] == 88.0
    assert len(engine.ocr_calls()) == 1


def test_a_mixed_pdf_keeps_page_order_when_the_scan_comes_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine(pages=[["Scanned page text"]], conf=88.0)
    _install(monkeypatch, engine)

    reading = read_upload(
        file_name="mixed.pdf",
        mime_type="application/pdf",
        data=_mixed_pdf(typed_first=False),
    )

    assert reading["text"] == (
        "Scanned page text\nThis typed page keeps its own text layer."
    )
    assert len(engine.ocr_calls()) == 1


def test_a_typed_pdf_keeps_its_text_layer_and_never_calls_ocr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine(pages=[["OCR should not be used"]])
    _install(monkeypatch, engine, ocr_enabled=False)

    reading = read_upload(
        file_name="letter.pdf", mime_type="application/pdf", data=_typed_pdf()
    )

    assert reading["method"] == "pdf-text"
    assert "typed letter" in reading["text"]
    assert engine.calls == []


def test_a_typed_pdf_over_the_page_limit_is_refused_before_text_extraction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine()
    _install(monkeypatch, engine, ocr_pdf_max_pages=2)

    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="long.pdf", mime_type="application/pdf", data=_typed_pdf(3)
        )

    assert failure.value.code == "PDF_TOO_MANY_PAGES"
    assert failure.value.status_code == 413
    assert "3" in failure.value.message and "2" in failure.value.message
    assert engine.calls == []


def test_a_scanned_pdf_over_the_page_limit_is_refused_before_any_page_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine()
    _install(monkeypatch, engine, ocr_pdf_max_pages=2)

    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="scan.pdf", mime_type="application/pdf", data=_scanned_pdf(3)
        )

    assert failure.value.code == "PDF_TOO_MANY_PAGES"
    assert failure.value.status_code == 413
    assert "3" in failure.value.message and "2" in failure.value.message
    assert engine.calls == []


def test_the_page_limit_uses_the_real_page_count_when_readers_disagree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine()
    _install(monkeypatch, engine, ocr_pdf_max_pages=2)
    # The first reader reports one scanned page, but the PDF really has three.
    monkeypatch.setattr(file_reader, "_read_pdf", lambda data: ([""], 1))

    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="scan.pdf", mime_type="application/pdf", data=_scanned_pdf(3)
        )

    assert failure.value.code == "PDF_TOO_MANY_PAGES"
    assert failure.value.status_code == 413
    assert "3" in failure.value.message and "2" in failure.value.message
    assert engine.calls == []


def test_a_rendered_page_is_kept_within_the_pixel_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine()
    _install(monkeypatch, engine, ocr_pdf_dpi=200, ocr_max_pixels=50_000)

    reading = read_upload(
        file_name="scan.pdf", mime_type="application/pdf", data=_scanned_pdf(1)
    )

    assert reading["method"] == "pdf-ocr"
    width, height = engine.ocr_calls()[0]["size"]
    assert width * height <= 50_000
    # The page keeps its A4 shape instead of being cut.
    assert abs((width / height) - (595 / 842)) < 0.01


def test_the_page_dpi_setting_controls_the_render_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine()
    # A4 at 72 DPI is 595 x 842 pixels.
    _install(monkeypatch, engine, ocr_pdf_dpi=72)

    read_upload(
        file_name="scan.pdf", mime_type="application/pdf", data=_scanned_pdf(1)
    )

    assert engine.ocr_calls()[0]["size"] == (595, 842)


def test_all_pages_share_one_timeout_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"now": 0.0}
    monkeypatch.setattr(file_reader, "monotonic", lambda: clock["now"])

    def advance() -> None:
        clock["now"] += 40.0

    engine = _Engine(after_call=advance)
    _install(monkeypatch, engine, ocr_timeout_seconds=60.0)

    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="scan.pdf", mime_type="application/pdf", data=_scanned_pdf(3)
        )

    assert failure.value.code == "OCR_TIMEOUT"
    assert failure.value.status_code == 503
    # Page 1 got the whole 60 s, page 2 only the 20 s left, and page 3 was
    # refused before the engine was called again.
    timeouts = [call["timeout"] for call in engine.ocr_calls()]
    assert timeouts == [60.0, 20.0]


def test_disabled_ocr_on_a_scanned_pdf_is_a_clear_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, _Engine(), ocr_enabled=False)

    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="scan.pdf", mime_type="application/pdf", data=_scanned_pdf(1)
        )

    assert failure.value.code == "OCR_DISABLED"
    assert failure.value.status_code == 503


def test_a_missing_ocr_engine_on_a_scanned_pdf_is_a_clear_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, _Engine())
    monkeypatch.setitem(sys.modules, "pytesseract", None)

    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="scan.pdf", mime_type="application/pdf", data=_scanned_pdf(1)
        )

    assert failure.value.code == "OCR_UNAVAILABLE"
    assert failure.value.status_code == 503


def test_a_missing_language_pack_on_a_scanned_pdf_is_a_clear_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, _Engine(languages=("osd",)), ocr_lang="msa")

    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="scan.pdf", mime_type="application/pdf", data=_scanned_pdf(1)
        )

    assert failure.value.code == "OCR_LANGUAGE_UNAVAILABLE"
    assert failure.value.status_code == 503
    assert "msa" in failure.value.message


def test_a_scan_with_one_pack_missing_is_a_clear_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine(languages=("eng",))
    _install(monkeypatch, engine, ocr_lang="eng+msa")

    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="scan.pdf", mime_type="application/pdf", data=_scanned_pdf(1)
        )

    assert failure.value.code == "OCR_LANGUAGE_UNAVAILABLE"
    assert failure.value.status_code == 503
    assert "msa" in failure.value.message
    assert engine.ocr_calls() == []


def test_a_scanned_pdf_with_no_readable_text_is_a_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, _Engine(pages=[[""]]))

    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="scan.pdf", mime_type="application/pdf", data=_scanned_pdf(1)
        )

    assert failure.value.code == "NO_READABLE_TEXT"
    assert failure.value.status_code == 503


def test_a_missing_pdf_renderer_is_a_503(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _scanned_pdf(1)
    _install(monkeypatch, _Engine())
    monkeypatch.setitem(sys.modules, "pymupdf", None)

    with pytest.raises(FileReadError) as failure:
        read_upload(file_name="scan.pdf", mime_type="application/pdf", data=data)

    assert failure.value.code == "PDF_RENDERER_UNAVAILABLE"
    assert failure.value.status_code == 503
