"""CASE — fetch the Tesseract language packs the intake reader supports.

The container installs `tesseract-ocr-eng` and `tesseract-ocr-msa` from apt, so
this script exists for a developer machine where those packages are not
available (Windows) or where a system folder may not be written.

    python scripts/fetch_ocr_languages.py
    python scripts/fetch_ocr_languages.py --langs eng msa --dir D:/case-tessdata

Then point the application at the folder:

    CASE_TESSDATA_DIR=<absolute path to the folder>

The packs are the `tessdata_fast` builds from the Tesseract project. The script
prints the size and SHA-256 of every file it writes, so the exact data in use is
recorded in the report instead of assumed.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import urllib.request
from pathlib import Path

SOURCE = "https://github.com/tesseract-ocr/tessdata_fast/raw/main/{lang}.traineddata"
DEFAULT_LANGS = ("eng", "msa")
DEFAULT_DIR = Path(__file__).resolve().parent.parent / "tessdata"


def _download(language: str, target: Path, force: bool) -> Path:
    path = target / f"{language}.traineddata"
    if path.exists() and not force and path.stat().st_size > 0:
        print(f"{language}: already present ({path.stat().st_size} bytes)")
        return path
    url = SOURCE.format(lang=language)
    print(f"{language}: downloading {url}")
    with urllib.request.urlopen(url, timeout=60) as response:
        data = response.read()
    if not data:
        raise SystemExit(f"{language}: the download was empty")
    path.write_bytes(data)
    return path


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--langs", nargs="+", default=list(DEFAULT_LANGS))
    parser.add_argument("--dir", default=os.getenv("CASE_TESSDATA_DIR") or str(DEFAULT_DIR))
    parser.add_argument("--force", action="store_true", help="replace a file that exists")
    args = parser.parse_args(argv)

    target = Path(args.dir).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    print(f"target folder: {target}")

    for language in args.langs:
        path = _download(language, target, args.force)
        print(f"{language}: {path.stat().st_size} bytes sha256={_digest(path)}")

    print("")
    print("Set this for the backend, then restart it:")
    print(f"  CASE_TESSDATA_DIR={target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
