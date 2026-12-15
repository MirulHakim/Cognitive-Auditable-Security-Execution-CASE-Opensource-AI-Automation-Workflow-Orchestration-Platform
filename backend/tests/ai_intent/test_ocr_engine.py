"""CASE — the real Tesseract engine (integration).

Everything else in the OCR suite replaces Tesseract with a double. These tests
use the actual binary on synthetic images with known text, so "PNG/JPG/JPEG OCR
works" can be stated only when they actually ran.

They skip — never pass — when no executable can be found; the skip reason says
which dependency is missing.

The engine is located the way the application itself locates it: the
`CASE_TESSERACT_CMD` setting first, then a standard install location, then PATH.
The resolved path is published back through that same setting, so the library is
never patched behind the application's back and a developer does not have to
edit PATH to run these tests.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from src.ai_intent import config as ai_config
from src.ai_intent.file_reader import FileReadError, read_upload

pytestmark = pytest.mark.integration

STANDARD_LOCATIONS = (
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    "/usr/bin/tesseract",
    "/usr/local/bin/tesseract",
    "/opt/homebrew/bin/tesseract",
)


def _find_executable() -> str | None:
    configured = (os.getenv("CASE_TESSERACT_CMD") or "").strip()
    candidates = (configured,) if configured else ()
    for candidate in candidates + STANDARD_LOCATIONS:
        if os.path.isfile(candidate):
            return candidate
    return shutil.which("tesseract")


TESSERACT = _find_executable()

# The repository's fetched language packs, when `scripts/fetch_ocr_languages.py`
# has been run. They are used through the application's own setting.
TESSDATA_PACKS = Path(__file__).resolve().parents[2] / "tessdata"
if not any(TESSDATA_PACKS.glob("*.traineddata")):
    TESSDATA_PACKS = None

REQUIRES_TESSERACT = pytest.mark.skipif(
    TESSERACT is None,
    reason=(
        "No Tesseract executable found: CASE_TESSERACT_CMD, the standard install "
        "location and PATH are all empty"
    ),
)

# Plain capitals and spaces only: the default font renders them reliably.
KNOWN_TEXT = "MAINTENANCE REPORT EQUIPMENT AIRCON LOCATION LEVEL 3"
# Malay in Latin script, so the same font renders it.
MALAY_TEXT = "ADUAN KEROSAKAN PENGAWA DINGIN DI ARAS TIGA"
MIXED_TEXT = "MAINTENANCE REPORT ADUAN KEROSAKAN PENGAWA DINGIN"


@pytest.fixture(autouse=True)
def _use_the_application_setting(monkeypatch: pytest.MonkeyPatch):
    """Point the application at the discovered binary through its own setting."""
    if TESSERACT is None:
        yield
        return
    monkeypatch.setenv("CASE_TESSERACT_CMD", TESSERACT)
    monkeypatch.setenv("CASE_OCR_ENABLED", "true")
    if TESSDATA_PACKS is not None:
        monkeypatch.setenv("CASE_TESSDATA_DIR", str(TESSDATA_PACKS))
    ai_config.get_ai_settings.cache_clear()
    yield
    ai_config.get_ai_settings.cache_clear()


def _font(size: int = 48):
    from PIL import ImageFont

    try:
        return ImageFont.truetype("arial.ttf", size)
    except OSError:
        return ImageFont.load_default(size=size)


def _rendered(
    fmt: str, size: tuple[int, int] = (1100, 220), text: str = KNOWN_TEXT
) -> bytes:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", size, "white")
    ImageDraw.Draw(image).text((30, 60), text, fill="black", font=_font())
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def _installed_languages() -> set[str]:
    if TESSERACT is None:
        return set()
    command = [TESSERACT, "--list-langs"]
    if TESSDATA_PACKS is not None:
        command += ["--tessdata-dir", str(TESSDATA_PACKS)]
    try:
        output = subprocess.run(command, capture_output=True, text=True, timeout=20)
    except Exception:  # pragma: no cover - defensive
        return set()
    return {line.strip() for line in output.stdout.splitlines() if line.strip()}


def _with_language(language: str):
    """Ask the reader for `language` without touching the environment."""
    from src.ai_intent import file_reader

    original = file_reader._setting

    def _configured(name: str, default: object) -> object:
        return language if name == "ocr_lang" else original(name, default)

    file_reader._setting = _configured  # type: ignore[assignment]
    return original


@REQUIRES_TESSERACT
@pytest.mark.parametrize(
    ("file_name", "fmt", "mime"),
    [
        ("scan.png", "PNG", "image/png"),
        ("scan.jpg", "JPEG", "image/jpeg"),
        ("scan.jpeg", "JPEG", "image/jpeg"),
    ],
)
def test_the_real_engine_reads_png_jpg_and_jpeg(
    file_name: str, fmt: str, mime: str
) -> None:
    reading = read_upload(file_name=file_name, mime_type=mime, data=_rendered(fmt))

    assert reading["method"] == "ocr"
    # The application default asks for both supported packs.
    assert reading["language"] in {"eng", "eng+msa"}
    assert "MAINTENANCE" in reading["text"].upper()
    assert reading["confidence"] is not None
    assert reading["confidence"] > 0
    assert reading["lowConfidence"] is False
    assert reading["truncated"] is False


@REQUIRES_TESSERACT
def test_the_real_engine_reads_a_phone_photo_that_was_stored_sideways() -> None:
    """EXIF orientation 6: the pixels are stored rotated, the flag says so."""
    from PIL import Image, ImageDraw

    upright = Image.new("RGB", (1100, 220), "white")
    ImageDraw.Draw(upright).text((30, 60), KNOWN_TEXT, fill="black", font=_font())
    sideways = upright.rotate(90, expand=True)
    exif = sideways.getexif()
    exif[274] = 6
    buffer = io.BytesIO()
    sideways.save(buffer, format="JPEG", exif=exif.tobytes())

    reading = read_upload(
        file_name="tilted.jpg", mime_type="image/jpeg", data=buffer.getvalue()
    )

    assert reading["method"] == "ocr"
    assert "MAINTENANCE" in reading["text"].upper()


@REQUIRES_TESSERACT
def test_malay_needs_its_language_data_and_never_claims_to_work_without_it() -> None:
    from src.ai_intent import file_reader

    data = _rendered("PNG")
    original = _with_language("msa")
    try:
        if "msa" in _installed_languages():
            reading = read_upload(file_name="aduan.png", mime_type="image/png", data=data)
            assert reading["method"] == "ocr"
            assert reading["language"] == "msa"
            return
        # The Malay traineddata is absent: the reader must say so, not return an
        # empty reading as if the document had no text.
        with pytest.raises(FileReadError) as failure:
            read_upload(file_name="aduan.png", mime_type="image/png", data=data)
        assert failure.value.code == "OCR_LANGUAGE_UNAVAILABLE"
        assert failure.value.status_code == 503
    finally:
        file_reader._setting = original  # type: ignore[assignment]


@REQUIRES_TESSERACT
@pytest.mark.parametrize("language", ["msa", "eng+msa"])
def test_the_real_engine_reads_malay(language: str) -> None:
    """Real recognition of a Malay sentence, not just a configured language."""
    from src.ai_intent import file_reader

    if "msa" not in _installed_languages():
        pytest.skip(
            "Malay traineddata (msa) is not installed for this Tesseract: run "
            "backend/scripts/fetch_ocr_languages.py, or install tesseract-ocr-msa"
        )
    data = _rendered("PNG", (1400, 220), MALAY_TEXT)
    original = _with_language(language)
    try:
        reading = read_upload(file_name="aduan.png", mime_type="image/png", data=data)
    finally:
        file_reader._setting = original  # type: ignore[assignment]

    assert reading["method"] == "ocr"
    assert reading["language"] == language
    assert reading["languageFallback"] is False
    words = reading["text"].upper().split()
    # The whole sentence must survive: missing Malay words would be the tell.
    for expected in ("ADUAN", "KEROSAKAN", "PENGAWA", "DINGIN"):
        assert expected in words
    assert reading["confidence"] is not None
    assert reading["lowConfidence"] is False


@REQUIRES_TESSERACT
def test_the_real_engine_reads_mixed_english_and_malay() -> None:
    from src.ai_intent import file_reader

    if "msa" not in _installed_languages():
        pytest.skip(
            "Malay traineddata (msa) is not installed for this Tesseract: run "
            "backend/scripts/fetch_ocr_languages.py, or install tesseract-ocr-msa"
        )
    data = _rendered("PNG", (1600, 220), MIXED_TEXT)
    original = _with_language("eng+msa")
    try:
        reading = read_upload(file_name="mixed.png", mime_type="image/png", data=data)
    finally:
        file_reader._setting = original  # type: ignore[assignment]

    words = reading["text"].upper().split()
    assert "MAINTENANCE" in words
    assert "KEROSAKAN" in words
    assert reading["language"] == "eng+msa"
    assert reading["truncated"] is False
    assert reading["totalChars"] == reading["chars"]


@REQUIRES_TESSERACT
def test_the_real_engine_reads_a_scanned_pdf_page_by_page() -> None:
    """A PDF with only two page images and no text layer is OCR'd in full."""
    from PIL import Image, ImageDraw
    import pymupdf

    page_image = Image.new("RGB", (1100, 220), "white")
    ImageDraw.Draw(page_image).text((30, 60), KNOWN_TEXT, fill="black", font=_font())
    buffer = io.BytesIO()
    page_image.save(buffer, format="PNG")

    document = pymupdf.open()
    try:
        for _ in range(2):
            page = document.new_page(width=595, height=842)
            page.insert_image(pymupdf.Rect(40, 60, 555, 163), stream=buffer.getvalue())
        data = document.tobytes()
    finally:
        document.close()

    reading = read_upload(file_name="scan.pdf", mime_type="application/pdf", data=data)

    assert reading["method"] == "pdf-ocr"
    assert reading["pages"] == 2
    assert reading["text"].upper().count("MAINTENANCE") >= 2
    assert reading["confidence"] is not None
    assert reading["confidence"] > 0
    assert reading["language"] in {"eng", "eng+msa"}


@REQUIRES_TESSERACT
def test_a_slow_run_is_bounded_by_the_timeout_setting() -> None:
    """The timeout is a real bound: 0.001 s stops this page before it is read."""
    from src.ai_intent import file_reader

    original = file_reader._setting

    def _configured(name: str, default: object) -> object:
        if name == "ocr_timeout_seconds":
            return 0.001
        return original(name, default)

    file_reader._setting = _configured  # type: ignore[assignment]
    try:
        with pytest.raises(FileReadError) as failure:
            read_upload(
                file_name="scan.png", mime_type="image/png", data=_rendered("PNG")
            )
    finally:
        file_reader._setting = original  # type: ignore[assignment]

    assert failure.value.code == "OCR_TIMEOUT"
    assert failure.value.status_code == 503
