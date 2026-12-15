"""Measure Malay OCR accuracy on the rendered scan corpus.

This runs the production reader (`read_upload`) against every image in
`tests/fixtures/ocr_malay/images/` and compares the reading with the ground
truth written by the generator. Case and punctuation are ignored; word order is
kept.

Run from `backend/`:

    ./.venv/Scripts/python.exe -B -m tests.ai_intent.malay_ocr_evaluation
    ./.venv/Scripts/python.exe -B -m tests.ai_intent.malay_ocr_evaluation --min-width 1600
    ./.venv/Scripts/python.exe -B -m tests.ai_intent.malay_ocr_evaluation --langs msa,eng

No file outside the corpus is read, and nothing is written unless `--out` is
given.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import statistics
from pathlib import Path

HERE = Path(__file__).resolve().parent
CORPUS = HERE.parent / "fixtures" / "ocr_malay"
IMAGES = CORPUS / "images"
TRUTH = CORPUS / "truth"


def _configure(lang: str, min_width: int) -> None:
    os.environ["CASE_OCR_ENABLED"] = "true"
    os.environ["CASE_OCR_LANG"] = lang
    os.environ["CASE_OCR_MIN_WIDTH"] = str(min_width)
    if not os.environ.get("CASE_TESSERACT_CMD"):
        found = shutil.which("tesseract")
        default = Path(r"C:/Program Files/Tesseract-OCR/tesseract.exe")
        if not found and default.exists():
            os.environ["CASE_TESSERACT_CMD"] = str(default)
    from src.ai_intent.config import get_ai_settings

    get_ai_settings.cache_clear()


def _normalise(text: str) -> str:
    """Lowercase, keep letters and digits, one space between tokens."""
    return re.sub(r"[^0-9a-z\u00c0-\u024f]+", " ", text.lower()).strip()


def edit_distance(left: list[str] | str, right: list[str] | str) -> int:
    if len(left) < len(right):
        left, right = right, left
    previous = list(range(len(right) + 1))
    for i, item in enumerate(left, 1):
        current = [i]
        for j, other in enumerate(right, 1):
            current.append(
                min(
                    previous[j] + 1,
                    current[j - 1] + 1,
                    previous[j - 1] + (item != other),
                )
            )
        previous = current
    return previous[-1]


def measure(truth: str, reading: str) -> dict[str, float]:
    wanted = _normalise(truth)
    got = _normalise(reading)
    truth_words = wanted.split()
    got_words = got.split()
    word_edits = edit_distance(truth_words, got_words)
    char_edits = edit_distance(wanted, got)
    truth_digits = [word for word in truth_words if any(part.isdigit() for part in word)]
    got_counts: dict[str, int] = {}
    for word in got_words:
        got_counts[word] = got_counts.get(word, 0) + 1
    digit_hits = 0
    for word in truth_digits:
        if got_counts.get(word, 0) > 0:
            digit_hits += 1
            got_counts[word] -= 1
    return {
        "cer": char_edits / max(1, len(wanted)),
        "wer": word_edits / max(1, len(truth_words)),
        "words": float(len(truth_words)),
        "digits": float(len(truth_digits)),
        "digit_hits": float(digit_hits),
    }


def run(langs: list[str], min_width: int, limit: int | None) -> list[dict]:
    from src.ai_intent.file_reader import read_upload

    names = sorted(path.stem for path in IMAGES.glob("*.jpg"))
    if limit:
        names = names[:limit]
    results: list[dict] = []
    for lang in langs:
        _configure(lang, min_width)
        for name in names:
            data = (IMAGES / f"{name}.jpg").read_bytes()
            truth = (TRUTH / f"{name}.txt").read_text(encoding="utf-8")
            try:
                reading = read_upload(
                    file_name=f"{name}.jpg",
                    mime_type="image/jpeg",
                    data=data,
                    accepted=["jpg"],
                )
                error = ""
                text = str(reading.get("text") or "")
                confidence = reading.get("confidence")
            except Exception as exc:  # the table must show a failure, not stop
                error = f"{type(exc).__name__}: {exc}"
                text = ""
                confidence = None
            scores = measure(truth, text) if not error else {
                "cer": 1.0, "wer": 1.0, "words": 0.0, "digits": 0.0, "digit_hits": 0.0
            }
            results.append(
                {
                    "lang": lang,
                    "document": name,
                    "error": error,
                    "confidence": confidence,
                    "language": reading.get("language") if not error else "",
                    "fallback": bool(reading.get("languageFallback")) if not error else False,
                    **scores,
                }
            )
    return results


def report(results: list[dict]) -> str:
    lines: list[str] = []
    langs = list(dict.fromkeys(item["lang"] for item in results))
    for lang in langs:
        rows = [item for item in results if item["lang"] == lang]
        lines.append(f"### Language `{lang}`")
        lines.append("")
        lines.append("| Document | Words | CER | WER | Word accuracy | Digits correct | Confidence |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|")
        for row in rows:
            confidence = "—" if row["confidence"] is None else f"{row['confidence']:.2f}"
            digit_text = (
                f"{int(row['digit_hits'])}/{int(row['digits'])}" if row["digits"] else "—"
            )
            failure = f" **{row['error']}**" if row["error"] else ""
            lines.append(
                f"| {row['document']}{failure} | {int(row['words'])} | "
                f"{row['cer']:.3f} | {row['wer']:.3f} | "
                f"{1 - row['wer']:.3f} | {digit_text} | {confidence} |"
            )
        words = sum(row["words"] for row in rows)
        # Micro averages weight each word once, so a long document counts more.
        total_wer = sum(row["wer"] * row["words"] for row in rows) / max(1.0, words)
        confidences = [row["confidence"] for row in rows if row["confidence"] is not None]
        low = sum(1 for value in confidences if value < 60)
        digit_total = sum(row["digits"] for row in rows)
        digit_hits = sum(row["digit_hits"] for row in rows)
        lines.append("")
        lines.append(
            f"- Mean word accuracy: **{statistics.fmean(1 - row['wer'] for row in rows):.3f}**"
            f" (micro {1 - total_wer:.3f})"
        )
        lines.append(
            f"- Mean character error rate: **{statistics.fmean(row['cer'] for row in rows):.3f}**"
        )
        lines.append(
            f"- Mean confidence: **{statistics.fmean(confidences):.2f}**"
            f" over {len(confidences)} readings; below 60: **{low}**"
            if confidences
            else "- No confidence values"
        )
        if digit_total:
            lines.append(
                f"- Tokens with digits correct: **{int(digit_hits)}/{int(digit_total)}**"
            )
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--langs", default="eng+msa,msa,eng")
    parser.add_argument("--min-width", type=int, default=0)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    results = run([part for part in args.langs.split(",") if part], args.min_width, args.limit)
    text = report(results)
    print(text)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
