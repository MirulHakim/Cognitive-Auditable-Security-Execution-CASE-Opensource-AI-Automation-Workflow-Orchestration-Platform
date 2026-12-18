"""CASE — permitted image retrieval for generated documents.

Images are fetched only while a document step runs, after Gate 1 approval.
The source is Wikimedia Commons, a free-license media repository.  A candidate
is accepted only when it has license metadata, comes from an allowed Wikimedia
host over HTTPS, and passes the same image validation used by the document
compilers.  The workbook records the source, author and license for each image.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import html
import re
import urllib.parse
from typing import Any

import httpx

from .document_formats import DocumentError, MAX_IMAGE_BYTES, validate_image_bytes

WIKIMEDIA_API = "https://commons.wikimedia.org/w/api.php"
WIKIMEDIA_HOSTS = frozenset({"commons.wikimedia.org", "upload.wikimedia.org"})
USER_AGENT = "CASE-Workflow/1.0 (document image retrieval; Wikimedia Commons)"
SEARCH_TIMEOUT_SECONDS = 15.0
DOWNLOAD_TIMEOUT_SECONDS = 20.0
MAX_CANDIDATES = 12
MIN_IMAGES = 2
MAX_IMAGES = 8
DEFAULT_IMAGES = 4
DEFAULT_IMAGE_PX = 140
MAX_IMAGE_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_IMAGE_TOO_LARGE_MESSAGE = "The image must be 5 MB or smaller."


def _raise_for_status(response: Any) -> None:
    raiser = getattr(response, "raise_for_status", None)
    if callable(raiser):
        raiser()
        return
    status = int(getattr(response, "status_code", 200) or 200)
    if status >= 400:
        raise RuntimeError(f"HTTP {status}")


def _status_code(response: Any) -> int:
    try:
        return int(getattr(response, "status_code", 200) or 200)
    except (TypeError, ValueError):
        return 200


def _header(headers: Any, name: str) -> str:
    """Read one header from httpx.Headers or a plain mapping."""
    if headers is None:
        return ""
    items = getattr(headers, "items", None)
    if callable(items):
        try:
            for key, value in items():
                if str(key).lower() == name.lower():
                    return str(value or "")
            return ""
        except Exception:
            pass
    getter = getattr(headers, "get", None)
    if callable(getter):
        for key in (name, name.lower(), name.title()):
            try:
                value = getter(key)
            except Exception:
                continue
            if value:
                return str(value)
    return ""


def _validate_image_url(url: str) -> None:
    """Allow only an HTTPS URL on an approved Wikimedia host."""
    if not isinstance(url, str) or any(
        char.isspace() or ord(char) < 32 or ord(char) == 127 or char == "\\"
        for char in url
    ):
        raise DocumentError(
            "DOCUMENT_IMAGE_INVALID",
            "The image URL is not from the permitted image source.",
        )
    parsed = urllib.parse.urlparse(url)
    try:
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        hostname = None
        port = -1
    if (
        parsed.scheme != "https"
        or hostname not in WIKIMEDIA_HOSTS
        or parsed.username
        or parsed.password
        or port not in (None, 443)
    ):
        raise DocumentError(
            "DOCUMENT_IMAGE_INVALID",
            "The image URL is not from the permitted image source.",
        )


async def _read_bounded_body(response: Any) -> bytes:
    """Read a response body up to MAX_IMAGE_BYTES and stop at the limit."""
    headers = getattr(response, "headers", None) or {}
    declared = _header(headers, "content-length")
    try:
        declared_length = int(declared) if declared else None
    except ValueError:
        declared_length = None
    if declared_length is not None and declared_length > MAX_IMAGE_BYTES:
        raise DocumentError("DOCUMENT_IMAGE_TOO_LARGE", _IMAGE_TOO_LARGE_MESSAGE, 413)

    streamer = getattr(response, "aiter_bytes", None)
    if not callable(streamer):
        streamer = getattr(response, "aiter_raw", None)
    if not callable(streamer):
        raise DocumentError(
            "IMAGE_SOURCE_UNAVAILABLE",
            "The image source could not be streamed.",
            503,
        )
    data = bytearray()
    async for chunk in streamer():
        raw = chunk.encode() if isinstance(chunk, str) else bytes(chunk)
        if len(data) + len(raw) > MAX_IMAGE_BYTES:
            raise DocumentError(
                "DOCUMENT_IMAGE_TOO_LARGE", _IMAGE_TOO_LARGE_MESSAGE, 413
            )
        data.extend(raw)
    return bytes(data)


def _plain_text(value: Any, *, limit: int = 300) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    text = html.unescape(text)
    return " ".join(text.split())[:limit]


def _license_info(imageinfo: dict[str, Any]) -> dict[str, str] | None:
    metadata = imageinfo.get("extmetadata")
    if not isinstance(metadata, dict):
        return None

    def value(key: str) -> str:
        item = metadata.get(key)
        if not isinstance(item, dict):
            return ""
        return _plain_text(item.get("value"))

    license_name = value("LicenseShortName")
    if not license_name:
        return None
    return {
        "license": license_name,
        "licenseUrl": value("LicenseUrl"),
        "author": value("Artist") or value("Credit"),
        "description": value("ImageDescription"),
    }


async def search_image_candidates(query: str, limit: int) -> list[dict[str, str]]:
    """Find bitmap images with license metadata on Wikimedia Commons."""
    limit = min(int(limit), MAX_CANDIDATES)
    if limit <= 0:
        return []
    params = {
        "action": "query",
        "format": "json",
        "formatversion": "2",
        "generator": "search",
        "gsrsearch": f"filetype:bitmap {query}",
        "gsrnamespace": "6",
        "gsrlimit": str(limit),
        "prop": "imageinfo",
        "iiprop": "url|mime|extmetadata",
        "iiurlwidth": "480",
        "iiextmetadatafilter": (
            "LicenseShortName|LicenseUrl|Artist|Credit|ImageDescription"
        ),
    }
    try:
        async with httpx.AsyncClient(
            timeout=SEARCH_TIMEOUT_SECONDS,
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT},
        ) as client:
            response = await client.get(WIKIMEDIA_API, params=params)
        if _status_code(response) in _REDIRECT_STATUSES:
            raise RuntimeError("redirect refused")
        _raise_for_status(response)
        payload = response.json()
    except Exception:
        raise DocumentError(
            "IMAGE_SOURCE_UNAVAILABLE",
            "The permitted image source could not be reached.",
            503,
        ) from None

    pages = payload.get("query", {}).get("pages", []) if isinstance(payload, dict) else []
    if isinstance(pages, dict):
        pages = list(pages.values())
    if not isinstance(pages, list):
        return []

    candidates: list[dict[str, str]] = []
    for page in pages:
        if not isinstance(page, dict):
            continue
        infos = page.get("imageinfo") or []
        if not infos or not isinstance(infos[0], dict):
            continue
        info = infos[0]
        mime = str(info.get("mime") or "").strip().lower()
        if mime not in {"image/jpeg", "image/png"}:
            continue
        url = str(info.get("thumburl") or info.get("url") or "").strip()
        try:
            _validate_image_url(url)
        except DocumentError:
            continue
        license_info = _license_info(info)
        if license_info is None:
            continue
        title = str(page.get("title") or "").removeprefix("File:")
        candidates.append(
            {
                "url": url,
                "mime": mime,
                "title": title,
                "descriptionurl": str(info.get("descriptionurl") or ""),
                **license_info,
            }
        )
        if len(candidates) >= limit:
            break
    return candidates


async def fetch_image_bytes(url: str) -> bytes:
    """Download one image from an allowed Wikimedia host.

    Automatic HTTP redirects are disabled. Each redirect target is validated
    against the approved hosts before the next request. Response bodies are
    streamed and rejected as soon as they exceed the image size limit.
    """
    _validate_image_url(url)
    current_url = url
    try:
        async with httpx.AsyncClient(
            timeout=DOWNLOAD_TIMEOUT_SECONDS,
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT},
        ) as client:
            for redirect_count in range(MAX_IMAGE_REDIRECTS + 1):
                _validate_image_url(current_url)
                async with client.stream("GET", current_url) as response:
                    status = _status_code(response)
                    if status in _REDIRECT_STATUSES:
                        location = _header(
                            getattr(response, "headers", None), "location"
                        ).strip()
                        if not location:
                            raise DocumentError(
                                "DOCUMENT_IMAGE_INVALID",
                                "The image source returned an invalid redirect.",
                            )
                        if redirect_count >= MAX_IMAGE_REDIRECTS:
                            raise DocumentError(
                                "IMAGE_SOURCE_UNAVAILABLE",
                                "The image source redirected too many times.",
                                503,
                            )
                        next_url = urllib.parse.urljoin(current_url, location)
                        _validate_image_url(next_url)
                        current_url = next_url
                        continue
                    _raise_for_status(response)
                    content_type = _header(
                        getattr(response, "headers", None), "content-type"
                    )
                    content_type = content_type.split(";", 1)[0].strip().lower()
                    if content_type and not content_type.startswith("image/"):
                        raise DocumentError(
                            "DOCUMENT_IMAGE_INVALID",
                            "The image source returned a non-image response.",
                        )
                    return await _read_bounded_body(response)
    except DocumentError:
        raise
    except Exception:
        raise DocumentError(
            "IMAGE_SOURCE_UNAVAILABLE",
            "The image could not be downloaded from the permitted source.",
            503,
        ) from None
    raise DocumentError(
        "IMAGE_SOURCE_UNAVAILABLE",
        "The image could not be downloaded from the permitted source.",
        503,
    )


async def fetch_images_for_request(request: dict[str, Any]) -> list[dict[str, Any]]:
    """Retrieve validated, unique images for one image request."""
    query = str(request.get("query") or request.get("subject") or "").strip()
    if not query:
        raise DocumentError(
            "IMAGE_REQUEST_INVALID", "The image request needs a subject."
        )
    try:
        requested = int(request.get("count") or DEFAULT_IMAGES)
    except (TypeError, ValueError):
        requested = DEFAULT_IMAGES
    count = max(MIN_IMAGES, min(MAX_IMAGES, requested))
    candidates = await search_image_candidates(query, min(MAX_CANDIDATES, count * 3))
    if not candidates:
        raise DocumentError(
            "IMAGE_SOURCE_UNAVAILABLE",
            f"No permitted images of {query} were found.",
            503,
        )

    images: list[dict[str, Any]] = []
    seen: set[str] = set()
    invalid_count = 0
    unavailable_count = 0
    for candidate in candidates:
        if len(images) >= count:
            break
        try:
            data = await fetch_image_bytes(candidate["url"])
            validated = validate_image_bytes(
                data,
                mime=candidate.get("mime") or "",
                context=f"image of {query}",
            )
        except DocumentError as exc:
            if exc.code == "IMAGE_SOURCE_UNAVAILABLE":
                unavailable_count += 1
            else:
                invalid_count += 1
            continue
        digest = hashlib.sha256(validated["data"]).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        images.append(
            {
                "data": base64.b64encode(validated["data"]).decode("ascii"),
                "mimeType": validated["mime"],
                "width": DEFAULT_IMAGE_PX,
                "height": DEFAULT_IMAGE_PX,
                "alt": candidate.get("title") or query,
                "source": "Wikimedia Commons",
                "sourceUrl": candidate.get("descriptionurl") or "",
                "license": candidate.get("license") or "",
                "licenseUrl": candidate.get("licenseUrl") or "",
                "author": candidate.get("author") or "",
                "description": candidate.get("description") or "",
            }
        )

    if len(images) < MIN_IMAGES:
        if invalid_count and not images:
            raise DocumentError(
                "DOCUMENT_IMAGE_INVALID",
                f"The image source returned no valid images of {query}.",
            )
        if unavailable_count and not images:
            raise DocumentError(
                "IMAGE_SOURCE_UNAVAILABLE",
                f"The images of {query} could not be downloaded.",
                503,
            )
        raise DocumentError(
            "IMAGE_SOURCE_UNAVAILABLE",
            f"Could not retrieve at least {MIN_IMAGES} valid images of {query}.",
            503,
        )
    return images


async def resolve_image_request(payload: dict[str, Any]) -> dict[str, Any]:
    """Replace an image request with validated embedded image blocks.

    The original payload is not mutated, so image bytes never enter the
    workflow checkpoint or run input.
    """
    if not isinstance(payload, dict):
        raise DocumentError(
            "DOCUMENT_PAYLOAD_INVALID", "The spreadsheet payload must be a JSON object."
        )
    request = payload.get("imageRequest")
    if not isinstance(request, dict):
        return payload
    images = await fetch_images_for_request(request)
    resolved = copy.deepcopy(payload)
    resolved.pop("imageRequest", None)
    sheets = resolved.get("sheets")
    if not isinstance(sheets, list) or not sheets or not isinstance(sheets[0], dict):
        raise DocumentError(
            "XLSX_INVALID", "The image workbook needs at least one worksheet."
        )
    sheet = sheets[0]
    label = str(request.get("label") or request.get("query") or "Image").strip()
    rows: list[list[Any]] = []
    for index, image in enumerate(images, start=1):
        credit = " — ".join(
            part for part in (image.get("author"), image.get("license")) if part
        ) or "Wikimedia Commons"
        description = image.get("description") or f"{label} image {index}"
        rows.append(
            [
                "",
                f"{label} image {index}: {description}"[:500],
                "Wikimedia Commons",
                credit[:300],
            ]
        )
    sheet["headers"] = ["Image", "Description", "Source", "License"]
    sheet["rows"] = rows
    start_row = 1
    if sheet.get("title"):
        start_row += 1
    if sheet.get("headers"):
        start_row += 1
    sheet["images"] = [
        {
            "cell": f"A{start_row + index}",
            "data": image["data"],
            "mimeType": image["mimeType"],
            "width": image.get("width") or DEFAULT_IMAGE_PX,
            "height": image.get("height") or DEFAULT_IMAGE_PX,
            "alt": image.get("alt") or f"{label} image {index + 1}",
        }
        for index, image in enumerate(images)
    ]
    return resolved


__all__ = [
    "DEFAULT_IMAGES",
    "MAX_IMAGES",
    "MIN_IMAGES",
    "WIKIMEDIA_API",
    "fetch_image_bytes",
    "fetch_images_for_request",
    "resolve_image_request",
    "search_image_candidates",
]
