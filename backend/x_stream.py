"""Relay a video posted on X through Media Import's own stream endpoint.

The post's mp4 is resolved with yt-dlp at play time and the bytes are
relayed from the media host, so the browser plays a URL it can seek.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from app.auth import check_drive_access
from app.database import SessionLocal
from app.models import File

from .service import JS_RUNTIME_OPTIONS, _LOFT_MIME, _resolve_drive_file_path

logger = logging.getLogger(__name__)

REQUEST_DEADLINE_SECONDS = 30
RETRY_MIN_REMAINING_SECONDS = 5
ENTRY_TTL_SECONDS = 3600

MEDIA_HOST = "video.twimg.com"


class _DropMediaHostRequests(logging.Filter):
    """Keep httpx's request line for the media host out of the backend log."""

    def filter(self, record: logging.LogRecord) -> bool:
        return MEDIA_HOST not in record.getMessage()


_httpx_filter = _DropMediaHostRequests()
_httpx_logger = logging.getLogger("httpx")
if _httpx_filter not in _httpx_logger.filters:
    _httpx_logger.addFilter(_httpx_filter)

_POST_PATH = r"/[A-Za-z0-9_]+/status/\d+(?:/(?:video|photo)/\d+)?/?"
_WEB_STATUS_PATH = r"/i/web/status/\d+(?:/(?:video|photo)/\d+)?/?"

PATTERN = re.compile(
    r"^https?://(?:www\.|mobile\.|m\.)?(?:x\.com|twitter\.com)"
    r"(?:" + _WEB_STATUS_PATH + r"|" + _POST_PATH + r")"
    r"(?:[?#].*)?\Z",
    re.IGNORECASE,
)

_SINGLE_RANGE = re.compile(r"bytes=(\d+)-(\d*)")
_REFUSAL_STATUSES = frozenset({403, 404, 410})
# A format's own headers can carry a cookie or a referer; neither belongs in a
# request the endpoint sends upstream. Accept-Encoding and Range are set per
# request, so a copy from the format would conflict with them.
_DROPPED_REQUEST_HEADERS = frozenset(
    {"cookie", "referer", "origin", "authorization", "accept-encoding", "range"}
)
_RELAYED_RESPONSE_HEADERS = (
    "content-type",
    "content-length",
    "content-range",
    "accept-ranges",
)


@dataclass(frozen=True)
class Entry:
    url: str
    headers: dict[str, str]
    expires_at: float


class NoQualifyingFormat(Exception):
    """The resolved post has no format the relay can fetch."""


_entries: dict[str, Entry] = {}
_resolutions: dict[str, concurrent.futures.Future] = {}
_lock = threading.Lock()
_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="x-stream"
)
_client: httpx.AsyncClient | None = None
_client_lock = threading.Lock()


def _get_client() -> httpx.AsyncClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = httpx.AsyncClient(timeout=httpx.Timeout(30.0))
        return _client


def _number(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _safe_headers(headers) -> dict[str, str]:
    if not isinstance(headers, dict):
        return {}
    return {
        name: value
        for name, value in headers.items()
        if isinstance(name, str) and name.lower() not in _DROPPED_REQUEST_HEADERS
    }


def _first_entry_with_formats(info):
    if not isinstance(info, dict):
        return None
    if info.get("_type") != "playlist" and not isinstance(info.get("entries"), list):
        return info
    for entry in info.get("entries") or []:
        if isinstance(entry, dict) and entry.get("formats"):
            return entry
    return None


def _chosen_format(info: dict) -> dict:
    entry = _first_entry_with_formats(info)
    if entry is None:
        raise NoQualifyingFormat("no entry with formats")
    best = None
    best_key = None
    for index, fmt in enumerate(entry.get("formats") or []):
        if not isinstance(fmt, dict):
            continue
        if fmt.get("protocol") != "https" or fmt.get("ext") != "mp4":
            continue
        url = fmt.get("url")
        if not isinstance(url, str):
            continue
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname != MEDIA_HOST:
            continue
        key = (_number(fmt.get("height")), _number(fmt.get("tbr")), index)
        if best_key is None or key > best_key:
            best, best_key = fmt, key
    if best is None:
        raise NoQualifyingFormat("no https mp4 format on the media host")
    return best


def _resolve_blocking(file_id: str, url: str) -> Entry:
    import yt_dlp

    opts = {
        "quiet": True,
        "no_warnings": True,
        "cachedir": False,
        "noplaylist": True,
        "socket_timeout": 10,
        **JS_RUNTIME_OPTIONS,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    fmt = _chosen_format(info)
    entry = Entry(
        url=fmt["url"],
        headers=_safe_headers(fmt.get("http_headers")),
        expires_at=time.time() + ENTRY_TTL_SECONDS,
    )
    with _lock:
        _entries[file_id] = entry
    return entry


def _forget_resolution(file_id: str, future: concurrent.futures.Future) -> None:
    with _lock:
        if _resolutions.get(file_id) is future:
            del _resolutions[file_id]


def _start_or_join(file_id: str, url: str) -> concurrent.futures.Future:
    with _lock:
        future = _resolutions.get(file_id)
        if future is None:
            future = _executor.submit(_resolve_blocking, file_id, url)
            _resolutions[file_id] = future
            future.add_done_callback(
                lambda done, file_id=file_id: _forget_resolution(file_id, done)
            )
        return future


def _valid_entry(file_id: str) -> Entry | None:
    with _lock:
        entry = _entries.get(file_id)
        if entry is None:
            return None
        if time.time() >= entry.expires_at:
            del _entries[file_id]
            return None
        return entry


def _drop_entry(file_id: str, refused_url: str) -> None:
    with _lock:
        entry = _entries.get(file_id)
        if entry is not None and entry.url == refused_url:
            del _entries[file_id]


def _refuse(status_code: int, file_id: str, reason: str):
    logger.warning("X stream failed for file %s: %s", file_id, reason)
    raise HTTPException(status_code=status_code, detail=reason)


def _post_url_for(file_id: str, unlocked_groups: list[str]) -> str:
    db = SessionLocal()
    try:
        row = db.query(File).filter(File.id == file_id).first()
        if row is None:
            _refuse(404, file_id, "file not found")
        if row.deleted_at is not None:
            _refuse(404, file_id, "file is trashed")
        try:
            check_drive_access(row.drive, unlocked_groups)
        except HTTPException:
            _refuse(404, file_id, "drive is not accessible")
        if row.missing_since is not None:
            _refuse(410, file_id, "file is missing")
        if row.mime_type != _LOFT_MIME:
            _refuse(404, file_id, "file is not a .loft")
        drive, file_path = row.drive, row.file_path
    finally:
        db.close()

    try:
        path = _resolve_drive_file_path(drive, file_path)
    except (ValueError, OSError):
        _refuse(404, file_id, "path escapes the drive")
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _refuse(404, file_id, "unreadable .loft")
    if not isinstance(body, dict) or body.get("provider") != "x":
        _refuse(404, file_id, "not an x .loft")
    url = body.get("url")
    if not isinstance(url, str) or PATTERN.match(url) is None:
        _refuse(404, file_id, "url is not a post url")
    return url


async def _take_or_resolve(file_id: str, url: str, deadline: float) -> Entry:
    entry = _valid_entry(file_id)
    if entry is not None:
        return entry
    return await _obtain_entry(file_id, url, deadline)


async def _obtain_entry(file_id: str, url: str, deadline: float) -> Entry:
    loop = asyncio.get_running_loop()
    remaining = deadline - loop.time()
    if remaining <= 0:
        _refuse(504, file_id, "deadline passed")
    future = _start_or_join(file_id, url)
    try:
        entry = await asyncio.wait_for(
            asyncio.shield(asyncio.wrap_future(future)), remaining
        )
    except TimeoutError:
        _refuse(504, file_id, "resolution deadline passed")
    except Exception as exc:
        _refuse(502, file_id, f"resolution failed ({type(exc).__name__})")
    if entry is None:
        _refuse(502, file_id, "resolution produced no entry")
    return entry


def _remaining(deadline: float) -> float:
    return deadline - asyncio.get_running_loop().time()


async def _send(
    file_id: str, entry: Entry, request: Request, deadline: float
) -> httpx.Response:
    remaining = _remaining(deadline)
    if remaining <= 0:
        _refuse(504, file_id, "deadline passed")
    headers = dict(entry.headers)
    headers["Accept-Encoding"] = "identity"
    range_header = request.headers.get("range")
    if range_header:
        headers["Range"] = range_header
    client = _get_client()
    upstream_request = client.build_request("GET", entry.url, headers=headers)
    try:
        return await asyncio.wait_for(
            client.send(upstream_request, stream=True), remaining
        )
    except (TimeoutError, httpx.TimeoutException):
        _refuse(504, file_id, "upstream timed out")
    except httpx.HTTPError:
        _refuse(502, file_id, "upstream connection failed")


def _relay_headers(upstream: httpx.Response) -> dict[str, str]:
    headers = {
        name.title(): upstream.headers[name]
        for name in _RELAYED_RESPONSE_HEADERS
        if name in upstream.headers
    }
    headers["Cache-Control"] = "no-store"
    return headers


async def _relay_body(
    file_id: str, upstream: httpx.Response, limit: int | None = None
):
    sent = 0
    try:
        async for chunk in upstream.aiter_raw():
            if limit is not None:
                chunk = chunk[: limit - sent]
                sent += len(chunk)
            yield chunk
            if limit is not None and sent >= limit:
                return
    except httpx.HTTPError as exc:
        logger.warning(
            "X stream body failed for file %s: %s", file_id, type(exc).__name__
        )
        raise
    finally:
        await upstream.aclose()


def _cut_content_range(
    file_id: str, upstream: httpx.Response, range_header: str
) -> tuple[int, str]:
    match = _SINGLE_RANGE.fullmatch(range_header.strip())
    if match is None or match.group(1) != "0":
        _refuse(502, file_id, "range is not a single range from byte 0")
    length = upstream.headers.get("content-length")
    try:
        total = int(length)
    except (TypeError, ValueError):
        _refuse(502, file_id, "upstream 200 to a range has no length")
    if total <= 0:
        _refuse(502, file_id, "upstream 200 to a range has no length")
    requested_end = match.group(2)
    end = min(int(requested_end), total - 1) if requested_end else total - 1
    if end < 0:
        _refuse(502, file_id, "range is empty")
    return end + 1, f"bytes 0-{end}/{total}"


async def relay(
    file_id: str, request: Request, unlocked_groups: list[str]
) -> StreamingResponse:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + REQUEST_DEADLINE_SECONDS
    url = _post_url_for(file_id, unlocked_groups)

    entry = await _take_or_resolve(file_id, url, deadline)

    upstream = await _send(file_id, entry, request, deadline)
    if upstream.status_code in _REFUSAL_STATUSES:
        await upstream.aclose()
        _drop_entry(file_id, entry.url)
        if _remaining(deadline) < RETRY_MIN_REMAINING_SECONDS:
            _refuse(502, file_id, f"upstream status {upstream.status_code}")
        entry = await _take_or_resolve(file_id, url, deadline)
        upstream = await _send(file_id, entry, request, deadline)
        if upstream.status_code in _REFUSAL_STATUSES:
            await upstream.aclose()
            _drop_entry(file_id, entry.url)
            _refuse(502, file_id, f"upstream status {upstream.status_code}")

    status = upstream.status_code
    range_header = request.headers.get("range")
    if status in (206, 416) and not range_header:
        await upstream.aclose()
        _refuse(502, file_id, f"upstream {status} to a request without range")
    if status == 206:
        return StreamingResponse(
            _relay_body(file_id, upstream),
            status_code=206,
            headers=_relay_headers(upstream),
        )
    if status == 416:
        return StreamingResponse(
            _relay_body(file_id, upstream),
            status_code=416,
            headers=_relay_headers(upstream),
        )
    if status == 200:
        if not range_header:
            return StreamingResponse(
                _relay_body(file_id, upstream),
                status_code=200,
                headers=_relay_headers(upstream),
            )
        limit, content_range = _cut_content_range(file_id, upstream, range_header)
        headers = _relay_headers(upstream)
        headers["Content-Range"] = content_range
        headers["Content-Length"] = str(limit)
        return StreamingResponse(
            _relay_body(file_id, upstream, limit),
            status_code=206,
            headers=headers,
        )

    await upstream.aclose()
    _refuse(502, file_id, f"upstream status {status}")
