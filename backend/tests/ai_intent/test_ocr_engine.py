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
REQUIRES_TESSERACT = pytest.mark.skipif(
    TESSERACT is None,
    reason=(
        "No Tesseract executable found: CASE_TESSERACT_CMD, the standard install "
        "location and PATH are all empty"
    ),
)

# Plain capitals and spaces only: the default font renders them reliably.
KNOWN_TEXT = "MAINTENANCE REPORT EQUIPMENT AIRCON LOCATION LEVEL 3"


@pytest.fixture(autouse=True)
def _use_the_application_setting(monkeypatch: pytest.MonkeyPatch):
    """Point the application at the discovered binary through its own setting."""
    if TESSERACT is None:
        yield
        return
    monkeypatch.setenv("CASE_TESSERACT_CMD", TESSERACT)
    monkeypatch.setenv("CASE_OCR_ENABLED", "true")
    ai_config.get_ai_settings.cache_clear()
    yield
    ai_config.get_ai_settings.cache_clear()


def _font(size: int = 48):
    from PIL import ImageFont

    try:
        return ImageFont.truetype("arial.ttf", size)
    except OSError:
        return ImageFont.load_default(size=size)


def _rendered(fmt: str, size: tuple[int, int] = (1100, 220)) -> bytes:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", size, "white")
    ImageDraw.Draw(image).text((30, 60), KNOWN_TEXT, fill="black", font=_font())
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def _installed_languages() -> set[str]:
    if TESSERACT is None:
        return set()
    try:
        output = subprocess.run(
            [TESSERACT, "--list-langs"], capture_output=True, text=True, timeout=20
        )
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
    assert reading["language"] == "eng"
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
