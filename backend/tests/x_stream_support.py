"""Shared harness for the X stream relay tests (SPEC-ADDON-198).

yt-dlp is cut at ``yt_dlp.YoutubeDL`` and the upstream at
``httpx.AsyncHTTPTransport.handle_async_request``, so the relay's own shared
client is caught wherever it was built and every request it sends is recorded.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.config as config

_REAL_GET_DRIVE_PATH = config.get_drive_path
_REAL_GET_DRIVE_ACCESS_GROUP = config.get_drive_access_group

LOFT_MIME = "application/vnd.litloft.loft+json"
POST_URL = "https://x.com/someone/status/1860000000000000001"
STREAM = "/api/addons/media_import/files/{file_id}/stream"
MEDIA_A = "https://video.twimg.com/ext_tw_video/1/pu/vid/avc1/1280x720/aaaa.mp4?tag=12"
MEDIA_B = "https://video.twimg.com/ext_tw_video/1/pu/vid/avc1/1280x720/bbbb.mp4?tag=12"
FORMAT_HEADERS = {"User-Agent": "UA-under-test/1.0", "Accept": "*/*", "X-Format-Header": "kept"}
BODY = bytes(range(256)) * 4


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def fmt(
    url: str,
    *,
    height: int | None = 720,
    tbr: float | None = 2176.0,
    protocol: str = "https",
    ext: str = "mp4",
    headers: dict | None = None,
    format_id: str | None = None,
) -> dict:
    out = {
        "format_id": format_id or f"http-{int(tbr or 0)}",
        "protocol": protocol,
        "ext": ext,
        "url": url,
        "http_headers": dict(FORMAT_HEADERS if headers is None else headers),
    }
    if height is not None:
        out["height"] = height
    if tbr is not None:
        out["tbr"] = tbr
    return out


def info(*formats: dict) -> dict:
    return {
        "id": "1860000000000000001",
        "title": "Someone - a post",
        "uploader": "Someone",
        "formats": list(formats),
    }


def hls(url: str = "https://video.twimg.com/ext_tw_video/1/pu/pl/1920x1080/x.m3u8") -> dict:
    return fmt(url, height=1080, tbr=5000.0, protocol="m3u8_native", format_id="hls-5000")


# --- yt-dlp ------------------------------------------------------------------


class YDLScript:
    """Answers ``extract_info`` from ``results`` in order; the last one repeats.

    A result is an info dict or an exception instance. ``gate``, when set,
    holds every ``extract_info`` from the ``gate_from``-th on until it is released.
    """

    def __init__(self, *results) -> None:
        self.results = list(results) or [info(fmt(MEDIA_A))]
        self.built: list[dict] = []
        self.calls: list[tuple[str, dict]] = []
        self.gate: threading.Event | None = None
        self.gate_from = 0
        self.entered = threading.Event()
        self.returned = threading.Event()
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    @property
    def extracts(self) -> int:
        return len(self.calls)

    def factory(self):
        script = self

        class _YDL:
            def __init__(self, opts=None, *_a, **_kw):
                with script._lock:
                    script.built.append(dict(opts or {}))

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def extract_info(self, url, download=True, **kw):
                with script._lock:
                    script.calls.append((url, {"download": download, **kw}))
                    number = len(script.calls) - 1
                    script.active += 1
                    script.max_active = max(script.max_active, script.active)
                script.entered.set()
                try:
                    with script._lock:
                        result = script.results[min(number, len(script.results) - 1)]
                    if script.gate is not None and number >= script.gate_from:
                        script.gate.wait(timeout=20)
                    if isinstance(result, BaseException):
                        raise result
                    return json.loads(json.dumps(result))
                finally:
                    with script._lock:
                        script.active -= 1
                    script.returned.set()

            def close(self):
                return None

        return _YDL


# --- Upstream ----------------------------------------------------------------


class FakeBody(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], *, hang: bool = False, fail: bool = False) -> None:
        self.chunks = chunks
        self.hang = hang
        self.fail = fail
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        if self.fail:
            raise httpx.ReadError("connection lost")
        if self.hang:
            await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


@dataclass
class Reply:
    status: int = 206
    headers: dict = field(default_factory=dict)
    chunks: list[bytes] = field(default_factory=list)
    delay: float = 0.0
    exc: BaseException | None = None
    hang: bool = False
    fail: bool = False
    content_length: bool = True


def range_reply(request: httpx.Request, body: bytes = BODY) -> Reply:
    """A server that honours a single ``bytes=a-b`` range, as video.twimg.com does."""
    rng = request.headers.get("range")
    base = {"Content-Type": "video/mp4", "Accept-Ranges": "bytes"}
    if not rng:
        return Reply(200, base, [body])
    start_s, _, end_s = rng.removeprefix("bytes=").partition("-")
    start = int(start_s)
    end = min(int(end_s), len(body) - 1) if end_s else len(body) - 1
    part = body[start : end + 1]
    return Reply(
        206,
        {**base, "Content-Range": f"bytes {start}-{end}/{len(body)}"},
        [part],
    )


class Upstream:
    def __init__(self, handler: Callable[[httpx.Request], Reply] = range_reply) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []
        self.bodies: list[FakeBody] = []

    @property
    def urls(self) -> list[str]:
        return [str(r.url) for r in self.requests]

    async def handle(self, _transport, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.handler(request)
        if reply.delay:
            # Honour a timeout the relay set on the request, as httpcore would.
            timeouts = request.extensions.get("timeout") or {}
            bounds = [
                v for k, v in timeouts.items()
                if k in ("connect", "read", "pool") and v is not None
            ]
            bound = min(bounds) if bounds else None
            if bound is not None and bound < reply.delay:
                await asyncio.sleep(bound)
                raise httpx.ReadTimeout("timed out", request=request)
            await asyncio.sleep(reply.delay)
        if reply.exc is not None:
            raise reply.exc
        body = FakeBody(list(reply.chunks), hang=reply.hang, fail=reply.fail)
        self.bodies.append(body)
        headers = dict(reply.headers)
        if reply.content_length and "Content-Length" not in headers and not reply.hang:
            headers["Content-Length"] = str(sum(len(c) for c in reply.chunks))
        return httpx.Response(reply.status, headers=headers, stream=body, request=request)


# --- Drives, files -----------------------------------------------------------


@dataclass
class Drives:
    root: Path

    def path(self, name: str) -> Path:
        return self.root / name


def install_drives(monkeypatch, root: Path) -> Drives:
    for name in ("drv", "secret", "off"):
        (root / name).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        config,
        "load_drives",
        lambda: [
            {"name": "drv", "path": str(root / "drv")},
            {"name": "secret", "path": str(root / "secret"), "access_group": "vip"},
            {"name": "off", "path": str(root / "off"), "addons": {"media_import": False}},
        ],
    )
    monkeypatch.setattr(config, "get_drive_path", _REAL_GET_DRIVE_PATH)
    monkeypatch.setattr(config, "get_drive_access_group", _REAL_GET_DRIVE_ACCESS_GROUP)
    return Drives(root)


def loft_body(url=POST_URL, provider="x") -> bytes:
    return json.dumps({"provider": provider, "url": url}).encode("utf-8")


def seed_file(
    session,
    drives: Drives,
    file_id: str,
    *,
    drive: str = "drv",
    filename: str = "Someone - a post.loft",
    content: bytes | None = None,
    mime: str = LOFT_MIME,
    write: bool = True,
    trashed: bool = False,
    missing: bool = False,
    symlink_to: Path | None = None,
) -> None:
    from app.models import File

    body = loft_body() if content is None else content
    if drive in ("drv", "secret", "off"):
        target = drives.path(drive) / filename
        if symlink_to is not None:
            target.symlink_to(symlink_to)
        elif write:
            target.write_bytes(body)
    now = datetime.now(UTC)
    db = session()
    try:
        db.add(
            File(
                id=file_id,
                filename=filename,
                title=filename.rsplit(".", 1)[0],
                drive=drive,
                folder_path="",
                file_path=filename,
                file_size=len(body),
                file_type="other",
                mime_type=mime,
                deleted_at=now if trashed else None,
                missing_since=now if missing else None,
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
    finally:
        db.close()


def seed_loft(session, drives: Drives, *, drive: str = "drv", url: str = POST_URL) -> str:
    file_id = new_id()
    seed_file(session, drives, file_id, drive=drive, filename=f"{file_id}.loft",
              content=loft_body(url))
    return file_id


# --- Fixtures ----------------------------------------------------------------


@pytest.fixture()
def drives(tmp_path, monkeypatch, media_import_db) -> Drives:
    return install_drives(monkeypatch, tmp_path / "drives")


@pytest.fixture()
def ydl(monkeypatch) -> YDLScript:
    script = YDLScript()
    monkeypatch.setattr("yt_dlp.YoutubeDL", script.factory())
    yield script
    if script.gate is not None:
        script.gate.set()


@pytest.fixture()
def upstream(monkeypatch) -> Upstream:
    up = Upstream()
    async def handle_async_request(transport, request):
        return await up.handle(transport, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async_request)
    return up


@pytest.fixture()
def stream_app(media_import_db, drives, monkeypatch) -> FastAPI:
    import importlib

    from addons.media_import.router import router

    try:
        module = importlib.import_module("addons.media_import.x_stream")
    except ModuleNotFoundError:
        module = None
    if module is not None and hasattr(module, "SessionLocal"):
        monkeypatch.setattr(module, "SessionLocal", media_import_db)

    app = FastAPI()
    app.include_router(router)
    return app


@pytest.fixture()
def client(stream_app):
    with TestClient(stream_app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture()
def x_stream():
    import addons.media_import.x_stream as module

    return module


@pytest.fixture()
def logs(caplog):
    caplog.set_level(logging.DEBUG)
    return caplog


def own_records(caplog) -> list[logging.LogRecord]:
    """Records from everything but the HTTP client library's own loggers."""
    return [
        r for r in caplog.records
        if not (r.name.startswith("httpx") or r.name.startswith("httpcore"))
    ]


def assert_no_url_logged(caplog, *urls: str) -> None:
    for record in own_records(caplog):
        text = record.getMessage()
        for url in urls:
            assert url not in text, (record.name, text)


def assert_one_warning_for(caplog, file_id: str) -> None:
    warnings = [
        r for r in own_records(caplog)
        if r.levelno >= logging.WARNING and file_id in r.getMessage()
    ]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert warnings[0].levelno == logging.WARNING


def assert_nothing_above_debug(caplog) -> None:
    loud = [
        (r.name, r.levelname, r.getMessage())
        for r in own_records(caplog)
        if r.levelno > logging.DEBUG
    ]
    assert loud == []


def get_stream(client, file_id: str, **headers):
    return client.get(STREAM.format(file_id=file_id), headers=headers)


def bearer_for(groups: list[str], monkeypatch) -> str:
    import app.auth as auth

    monkeypatch.setattr(auth, "_get_secret", lambda: "s" * 48)
    token, _ = auth.create_jwt(groups, False)
    return f"Bearer {token}"
