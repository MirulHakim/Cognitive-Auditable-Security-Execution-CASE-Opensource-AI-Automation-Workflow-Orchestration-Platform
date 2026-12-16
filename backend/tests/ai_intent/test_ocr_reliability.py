"""CASE — OCR reliability: timeout, language availability, preprocessing, metadata.

The engine is a double here. These tests prove the reader's behaviour around it:
what it passes to the binary, how it maps a timeout or a missing pack, how it
prepares the pixels, and which metadata survives into the reading record.

The real engine, and the real Malay packs, are covered by `test_ocr_engine.py`,
which skips with a stated reason when a pack or the binary is absent.
"""

from __future__ import annotations

import io
import os
import sys
from typing import Any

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
        lines: list[str] | None = None,
        conf: float = 88.0,
        languages: tuple[str, ...] = ("eng", "osd", "msa"),
        error: Exception | None = None,
        language_error: Exception | None = None,
    ) -> None:
        self._lines = lines if lines is not None else ["Aduan kerosakan penghawa dingin"]
        self._conf = conf
        self._languages = list(languages)
        self._error = error
        self._language_error = language_error
        self.calls: list[dict[str, Any]] = []

    def get_languages(self, config: str = "") -> list[str]:
        self.calls.append({"listing": True, "config": config})
        if self._language_error is not None:
            raise self._language_error
        return list(self._languages)

    def image_to_data(
        self, image: Any, lang: str = "eng", output_type: Any = None, **kwargs: Any
    ) -> dict:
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
        if self._error is not None:
            raise self._error
        text: list[str] = []
        scores: list[float] = []
        lines: list[int] = []
        for index, line in enumerate(self._lines):
            for word in line.split():
                text.append(word)
                scores.append(self._conf)
                lines.append(index)
        return {
            "text": text,
            "conf": scores,
            "block_num": [1] * len(text),
            "par_num": [1] * len(text),
            "line_num": lines,
        }

    def ocr_calls(self) -> list[dict[str, Any]]:
        return [call for call in self.calls if "listing" not in call]


def _image(fmt: str = "PNG", size: tuple[int, int] = (160, 80)) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, "white").save(buffer, format=fmt)
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def _clear_language_cache():
    file_reader._LANGUAGE_CACHE.clear()
    yield
    file_reader._LANGUAGE_CACHE.clear()


def _install(monkeypatch: pytest.MonkeyPatch, engine: _Engine, **settings: Any) -> None:
    monkeypatch.setattr(file_reader, "get_ai_settings", lambda: _Settings(**settings))
    monkeypatch.setitem(sys.modules, "pytesseract", engine)


def test_the_timeout_is_handed_to_the_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _Engine()
    _install(monkeypatch, engine, ocr_timeout_seconds=30.0)

    read_upload(file_name="scan.png", mime_type="image/png", data=_image())

    call = engine.ocr_calls()[0]
    assert call["timeout"] == 30.0
    assert call["config"] == ""


def test_a_slow_scan_is_stopped_and_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(
        monkeypatch,
        _Engine(error=RuntimeError("Tesseract process timeout")),
        ocr_timeout_seconds=5.0,
    )

    with pytest.raises(FileReadError) as failure:
        read_upload(file_name="scan.png", mime_type="image/png", data=_image())

    assert failure.value.code == "OCR_TIMEOUT"
    assert failure.value.status_code == 503


def test_a_missing_pack_is_a_clear_503_even_when_another_is_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine(languages=("eng", "osd"))
    _install(monkeypatch, engine, ocr_lang="eng+msa")

    with pytest.raises(FileReadError) as failure:
        read_upload(file_name="aduan.png", mime_type="image/png", data=_image())

    assert failure.value.code == "OCR_LANGUAGE_UNAVAILABLE"
    assert failure.value.status_code == 503
    assert "msa" in failure.value.message
    assert engine.ocr_calls() == []


def test_both_packs_installed_uses_both_without_a_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine(languages=("eng", "msa", "osd"))
    _install(monkeypatch, engine, ocr_lang="eng+msa")

    reading = read_upload(file_name="aduan.png", mime_type="image/png", data=_image())

    assert engine.ocr_calls()[0]["lang"] == "eng+msa"
    assert reading["languageFallback"] is False


def test_no_requested_pack_at_all_is_a_clear_503(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Engine(languages=("osd",)), ocr_lang="msa")

    with pytest.raises(FileReadError) as failure:
        read_upload(file_name="aduan.png", mime_type="image/png", data=_image())

    assert failure.value.code == "OCR_LANGUAGE_UNAVAILABLE"
    assert failure.value.status_code == 503
    assert "msa" in failure.value.message


def test_an_engine_that_cannot_list_languages_is_still_tried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine(language_error=RuntimeError("no listing"))
    _install(monkeypatch, engine, ocr_lang="eng+msa")

    reading = read_upload(file_name="aduan.png", mime_type="image/png", data=_image())

    assert engine.ocr_calls()[0]["lang"] == "eng+msa"
    assert reading["languageFallback"] is False


def test_the_tessdata_folder_reaches_the_engine_and_is_restored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TESSDATA_PREFIX", raising=False)
    engine = _Engine()
    _install(monkeypatch, engine, tessdata_dir="D:/case-tessdata")

    read_upload(file_name="scan.png", mime_type="image/png", data=_image())

    assert engine.ocr_calls()[0]["tessdata"] == "D:/case-tessdata"
    assert "TESSDATA_PREFIX" not in os.environ


def test_the_image_is_prepared_as_grayscale(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _Engine()
    _install(monkeypatch, engine)

    read_upload(file_name="scan.png", mime_type="image/png", data=_image())

    assert engine.ocr_calls()[0]["mode"] == "L"


def test_confidence_and_truncation_reach_the_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, _Engine(["one two three four five"], conf=91.5), max_text_chars=7)

    reading = read_upload(file_name="scan.png", mime_type="image/png", data=_image())

    assert reading["method"] == "ocr"
    assert reading["confidence"] == 91.5
    assert reading["lowConfidence"] is False
    assert reading["truncated"] is True
    assert reading["chars"] == 7
    assert reading["totalChars"] > reading["chars"]
    assert reading["language"] in {"eng", "eng+msa"}
    assert reading["pages"] == 1


def test_a_low_confidence_reading_is_flagged_not_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, _Engine(["blur"], conf=18.0))

    reading = read_upload(file_name="scan.png", mime_type="image/png", data=_image())

    assert reading["lowConfidence"] is True


def test_ocr_disabled_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Engine(), ocr_enabled=False)

    with pytest.raises(FileReadError) as failure:
        read_upload(file_name="scan.png", mime_type="image/png", data=_image())

    assert failure.value.code == "OCR_DISABLED"
    assert failure.value.status_code == 503


def test_a_missing_binary_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Engine(error=_Engine.TesseractNotFoundError("gone")))

    with pytest.raises(FileReadError) as failure:
        read_upload(file_name="scan.png", mime_type="image/png", data=_image())

    assert failure.value.code == "OCR_UNAVAILABLE"


def test_a_previous_custom_command_does_not_stick_when_the_setting_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    engine = _Engine()
    engine.pytesseract = SimpleNamespace(tesseract_cmd=r"C:\old\tesseract.exe")
    _install(monkeypatch, engine)

    read_upload(file_name="scan.png", mime_type="image/png", data=_image())

    assert engine.pytesseract.tesseract_cmd == "tesseract"


def test_a_generic_engine_failure_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Engine(error=RuntimeError("leptonica exploded")))

    with pytest.raises(FileReadError) as failure:
        read_upload(file_name="scan.png", mime_type="image/png", data=_image())

    assert failure.value.code == "OCR_FAILED"
    assert failure.value.status_code == 503


def test_a_corrupt_image_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Engine())

    with pytest.raises(FileReadError) as failure:
        read_upload(
            file_name="scan.png",
            mime_type="image/png",
            data=b"\x89PNG\r\n\x1a\nnot an image",
        )

    assert failure.value.code == "IMAGE_UNREADABLE"
    assert failure.value.status_code == 422


def test_the_pixel_guard_still_refuses_a_huge_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, _Engine(), ocr_max_pixels=100)

    with pytest.raises(FileReadError) as failure:
        read_upload(file_name="huge.png", mime_type="image/png", data=_image(size=(200, 80)))

    assert failure.value.code == "IMAGE_TOO_LARGE"
    assert failure.value.status_code == 413
