"""SPEC-ADDON-198 I6, I7, §3, §10: entries, the 30 s deadline, refusals, disconnects.

The deadline, the retry margin and the entry lifetime are read from
``x_stream``'s module constants so that a test can shorten them; one test holds
their shipped values.
"""
from __future__ import annotations

import asyncio
import os
import time

import httpx
import pytest
from sqlalchemy import text
from yt_dlp.utils import DownloadError

from addons.media_import.tests.x_stream_support import (  # noqa: F401
    MEDIA_A,
    MEDIA_B,
    POST_URL,
    STREAM,
    Reply,
    assert_no_url_logged,
    assert_nothing_above_debug,
    assert_one_warning_for,
    client,
    drives,
    fmt,
    get_stream,
    info,
    logs,
    range_reply,
    seed_loft,
    stream_app,
    upstream,
    x_stream,
    ydl,
)

INFO_A = info(fmt(MEDIA_A))
INFO_B = info(fmt(MEDIA_B))


def _wait_for(predicate, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > end:
            raise AssertionError("condition not reached")
        time.sleep(0.01)


def test_spec_addon_198_the_deadline_retry_margin_and_lifetime_are_30_5_and_3600_seconds(x_stream):
    assert x_stream.REQUEST_DEADLINE_SECONDS == 30
    assert x_stream.RETRY_MIN_REMAINING_SECONDS == 5
    assert x_stream.ENTRY_TTL_SECONDS == 3600


# --- I6: entries -----------------------------------------------------------------


def test_spec_addon_198_i6_a_valid_entry_serves_every_range_request_without_yt_dlp(
    client, media_import_db, drives, ydl, upstream,
):
    file_id = seed_loft(media_import_db, drives)

    answers = [
        get_stream(client, file_id, Range=r).status_code
        for r in ("bytes=0-1", "bytes=0-", "bytes=500-599", "bytes=1000-1023")
    ]

    assert answers == [206, 206, 206, 206]
    assert ydl.extracts == 1
    assert upstream.urls == [MEDIA_A] * 4


def test_spec_addon_198_i6_entries_are_per_file(
    client, media_import_db, drives, ydl, upstream,
):
    ydl.results = [INFO_A, INFO_B]
    first = seed_loft(media_import_db, drives)
    second = seed_loft(media_import_db, drives)

    assert get_stream(client, first, Range="bytes=0-1").status_code == 206
    assert get_stream(client, second, Range="bytes=0-1").status_code == 206
    assert get_stream(client, first, Range="bytes=0-1").status_code == 206

    assert ydl.extracts == 2
    assert upstream.urls == [MEDIA_A, MEDIA_B, MEDIA_A]


def test_spec_addon_198_i6_the_first_request_after_expiry_resolves_again(
    client, media_import_db, drives, ydl, upstream, x_stream, monkeypatch,
):
    monkeypatch.setattr(x_stream, "ENTRY_TTL_SECONDS", 0.3)
    ydl.results = [INFO_A, INFO_B]
    file_id = seed_loft(media_import_db, drives)

    assert get_stream(client, file_id, Range="bytes=0-1").status_code == 206
    assert get_stream(client, file_id, Range="bytes=0-1").status_code == 206
    assert ydl.extracts == 1
    time.sleep(0.45)
    assert get_stream(client, file_id, Range="bytes=0-1").status_code == 206

    assert ydl.extracts == 2
    assert upstream.urls == [MEDIA_A, MEDIA_A, MEDIA_B]


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(DownloadError("ERROR: unavailable"), id="raises"),
        pytest.param(info(), id="no-qualifying-format"),
    ],
)
def test_spec_addon_198_i6_a_failed_resolution_leaves_no_entry(
    client, media_import_db, drives, ydl, upstream, failure,
):
    ydl.results = [failure, INFO_A]
    file_id = seed_loft(media_import_db, drives)

    assert get_stream(client, file_id, Range="bytes=0-1").status_code == 502
    res = get_stream(client, file_id, Range="bytes=0-1")

    assert res.status_code == 206, res.text
    assert ydl.extracts == 2
    assert upstream.urls == [MEDIA_A]


def _concurrently(app, paths: list[str]) -> list[httpx.Response]:
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await asyncio.gather(
                *(c.get(p, headers={"Range": "bytes=0-1"}) for p in paths)
            )

    return asyncio.run(run())


def test_spec_addon_198_i6_a_request_joins_the_resolution_already_running(
    stream_app, media_import_db, drives, ydl, upstream,
):
    import threading

    ydl.gate = threading.Event()
    file_id = seed_loft(media_import_db, drives)
    path = STREAM.format(file_id=file_id)

    def release_when_both_are_waiting():
        ydl.entered.wait(5)
        time.sleep(0.3)
        ydl.gate.set()

    threading.Thread(target=release_when_both_are_waiting, daemon=True).start()
    answers = _concurrently(stream_app, [path, path, path])

    assert [a.status_code for a in answers] == [206, 206, 206]
    assert ydl.extracts == 1
    assert ydl.max_active == 1


def test_spec_addon_198_section_10_at_most_four_resolutions_run_at_once(
    stream_app, media_import_db, drives, ydl, upstream,
):
    import threading

    ydl.gate = threading.Event()
    ids = [seed_loft(media_import_db, drives) for _ in range(6)]

    def release_when_full():
        end = time.monotonic() + 5
        while ydl.active < 4 and time.monotonic() < end:
            time.sleep(0.01)
        time.sleep(0.3)
        ydl.gate.set()

    threading.Thread(target=release_when_full, daemon=True).start()
    answers = _concurrently(stream_app, [STREAM.format(file_id=i) for i in ids])

    assert [a.status_code for a in answers] == [206] * 6
    assert ydl.extracts == 6
    assert ydl.max_active == 4


# --- I6: refusals ----------------------------------------------------------------


def _refuse_a(status: int, then=None):
    def handler(request: httpx.Request) -> Reply:
        if str(request.url) == MEDIA_A:
            return Reply(status, {}, [b""])
        return then(request) if then else range_reply(request)

    return handler


@pytest.mark.parametrize("status", [403, 404, 410])
def test_spec_addon_198_i6_a_refusal_resolves_again_and_retries_once(
    client, media_import_db, drives, ydl, upstream, logs, status,
):
    ydl.results = [INFO_A, INFO_B]
    upstream.handler = _refuse_a(status)
    file_id = seed_loft(media_import_db, drives)

    res = get_stream(client, file_id, Range="bytes=0-1")

    assert res.status_code == 206, res.text
    assert res.content == b"\x00\x01"
    assert ydl.extracts == 2
    assert upstream.urls == [MEDIA_A, MEDIA_B]
    assert_nothing_above_debug(logs)
    assert_no_url_logged(logs, POST_URL, MEDIA_A, MEDIA_B)

    assert get_stream(client, file_id, Range="bytes=0-1").status_code == 206
    assert ydl.extracts == 2
    assert upstream.urls == [MEDIA_A, MEDIA_B, MEDIA_B]


@pytest.mark.parametrize("first, second", [(403, 403), (404, 410), (410, 403)])
def test_spec_addon_198_i6_a_second_refusal_is_502(
    client, media_import_db, drives, ydl, upstream, logs, first, second,
):
    ydl.results = [INFO_A, INFO_B, info(fmt("https://video.twimg.com/v/third.mp4"))]

    def handler(request: httpx.Request) -> Reply:
        return Reply(first if str(request.url) == MEDIA_A else second, {}, [b""])

    upstream.handler = handler
    file_id = seed_loft(media_import_db, drives)

    res = get_stream(client, file_id, Range="bytes=0-1")

    assert res.status_code == 502, res.text
    assert ydl.extracts == 2
    assert upstream.urls == [MEDIA_A, MEDIA_B]
    assert_one_warning_for(logs, file_id)
    assert_no_url_logged(logs, POST_URL, MEDIA_A, MEDIA_B)


def test_spec_addon_198_i6_a_late_refusal_of_an_old_url_keeps_the_newer_entry(
    stream_app, media_import_db, drives, ydl, upstream,
):
    """Resolving again takes the file's entry if valid, so the late request reuses B."""
    ydl.results = [INFO_A, INFO_B, info(fmt("https://video.twimg.com/v/third.mp4"))]
    refusals = {"count": 0}

    def handler(request: httpx.Request) -> Reply:
        if str(request.url) == MEDIA_A:
            refusals["count"] += 1
            return Reply(403, {}, [b""], delay=0 if refusals["count"] == 1 else 0.5)
        return range_reply(request)

    upstream.handler = handler
    file_id = seed_loft(media_import_db, drives)
    path = STREAM.format(file_id=file_id)

    answers = _concurrently(stream_app, [path, path])
    later = _concurrently(stream_app, [path])

    assert [a.status_code for a in answers + later] == [206, 206, 206]
    assert ydl.extracts == 2
    assert upstream.urls.count(MEDIA_A) == 2
    assert upstream.urls[-1] == MEDIA_B
    assert "https://video.twimg.com/v/third.mp4" not in upstream.urls


def test_spec_addon_198_i6_a_refusal_with_less_than_the_retry_margin_left_is_502(
    client, media_import_db, drives, ydl, upstream, logs, x_stream, monkeypatch,
):
    monkeypatch.setattr(x_stream, "REQUEST_DEADLINE_SECONDS", 1.2)
    monkeypatch.setattr(x_stream, "RETRY_MIN_REMAINING_SECONDS", 0.9)
    ydl.results = [INFO_A, INFO_B]

    def handler(request: httpx.Request) -> Reply:
        if str(request.url) == MEDIA_A:
            return Reply(403, {}, [b""], delay=0.5)
        return range_reply(request)

    upstream.handler = handler
    file_id = seed_loft(media_import_db, drives)

    res = get_stream(client, file_id, Range="bytes=0-1")

    assert res.status_code == 502, res.text
    assert upstream.urls == [MEDIA_A]
    assert_one_warning_for(logs, file_id)


def test_spec_addon_198_i6_i7_a_re_resolution_that_overruns_the_deadline_is_504(
    client, media_import_db, drives, ydl, upstream, logs, x_stream, monkeypatch,
):
    import threading

    monkeypatch.setattr(x_stream, "REQUEST_DEADLINE_SECONDS", 0.8)
    monkeypatch.setattr(x_stream, "RETRY_MIN_REMAINING_SECONDS", 0.1)
    ydl.results = [INFO_A, INFO_B]
    ydl.gate = threading.Event()
    ydl.gate_from = 1
    upstream.handler = _refuse_a(403)
    file_id = seed_loft(media_import_db, drives)

    started = time.monotonic()
    res = get_stream(client, file_id, Range="bytes=0-1")
    elapsed = time.monotonic() - started

    assert res.status_code == 504, res.text
    assert elapsed < 0.8 + 1.0
    assert ydl.extracts == 2
    assert upstream.urls == [MEDIA_A]
    assert_one_warning_for(logs, file_id)


# --- I7: the deadline ------------------------------------------------------------


def test_spec_addon_198_i7_a_resolution_past_the_deadline_is_504_and_its_entry_is_still_stored(
    client, media_import_db, drives, ydl, upstream, logs, x_stream, monkeypatch,
):
    import threading

    monkeypatch.setattr(x_stream, "REQUEST_DEADLINE_SECONDS", 0.5)
    ydl.gate = threading.Event()
    file_id = seed_loft(media_import_db, drives)

    started = time.monotonic()
    res = get_stream(client, file_id, Range="bytes=0-1")
    elapsed = time.monotonic() - started

    assert res.status_code == 504, res.text
    assert elapsed < 0.5 + 1.0
    assert upstream.requests == []
    assert_one_warning_for(logs, file_id)
    assert_no_url_logged(logs, POST_URL, MEDIA_A)

    ydl.gate.set()
    ydl.returned.wait(5)
    time.sleep(0.2)
    monkeypatch.setattr(x_stream, "REQUEST_DEADLINE_SECONDS", 30)
    res = get_stream(client, file_id, Range="bytes=0-1")

    assert res.status_code == 206, res.text
    assert ydl.extracts == 1
    assert upstream.urls == [MEDIA_A]


def test_spec_addon_198_i7_a_queued_resolution_survives_its_waiters_deadline(
    stream_app, media_import_db, drives, ydl, upstream, x_stream, monkeypatch,
):
    import threading

    ydl.gate = threading.Event()
    ids = [seed_loft(media_import_db, drives) for _ in range(5)]
    fifth_path = STREAM.format(file_id=ids[4])

    async def run():
        transport = httpx.ASGITransport(app=stream_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            async def wait_until(predicate, timeout: float = 5.0) -> None:
                end = time.monotonic() + timeout
                while not predicate():
                    if time.monotonic() > end:
                        raise AssertionError("condition not reached")
                    await asyncio.sleep(0.01)

            monkeypatch.setattr(x_stream, "REQUEST_DEADLINE_SECONDS", 30)
            holding = [
                asyncio.create_task(
                    c.get(STREAM.format(file_id=i), headers={"Range": "bytes=0-1"})
                )
                for i in ids[:4]
            ]
            await wait_until(lambda: ydl.active == 4)

            monkeypatch.setattr(x_stream, "REQUEST_DEADLINE_SECONDS", 0.4)
            waits = await asyncio.gather(
                c.get(fifth_path, headers={"Range": "bytes=0-1"}),
                c.get(fifth_path, headers={"Range": "bytes=0-1"}),
                return_exceptions=True,
            )

            ydl.gate.set()
            held = await asyncio.gather(*holding)
            await wait_until(lambda: ydl.extracts == 5 and ydl.active == 0)

            again = await c.get(fifth_path, headers={"Range": "bytes=0-1"})
            return waits, held, again

    waits, held, again = asyncio.run(run())

    assert [getattr(w, "status_code", None) for w in waits] == [504, 504], waits
    assert [h.status_code for h in held] == [206] * 4
    assert ydl.extracts == 5
    assert again.status_code == 206, again.text
    assert ydl.extracts == 5


def test_spec_addon_198_i7_upstream_headers_past_the_deadline_are_504(
    client, media_import_db, drives, ydl, upstream, logs, x_stream, monkeypatch,
):
    monkeypatch.setattr(x_stream, "REQUEST_DEADLINE_SECONDS", 0.6)
    upstream.handler = lambda req: Reply(206, {}, [b"late"], delay=10)
    file_id = seed_loft(media_import_db, drives)

    started = time.monotonic()
    res = get_stream(client, file_id, Range="bytes=0-1")
    elapsed = time.monotonic() - started

    assert res.status_code == 504, res.text
    assert elapsed < 0.6 + 1.0
    assert_one_warning_for(logs, file_id)
    assert_no_url_logged(logs, POST_URL, MEDIA_A)


def _snapshot(session, root) -> tuple:
    files = sorted(
        (str(p.relative_to(root)), p.read_bytes() if p.is_file() else None)
        for p in root.rglob("*")
    )
    db = session()
    try:
        rows = {
            table: sorted(
                tuple(r) for r in db.execute(text(f"SELECT * FROM {table}")).fetchall()
            )
            for table in ("files", "loft_metadata")
        }
    finally:
        db.close()
    return files, rows


def test_spec_addon_198_i7_a_stream_request_writes_nothing(
    client, media_import_db, drives, ydl, upstream, tmp_path,
):
    ydl.results = [DownloadError("ERROR: unavailable"), INFO_A]
    file_id = seed_loft(media_import_db, drives)
    before = _snapshot(media_import_db, drives.root)
    listing = sorted(os.listdir(tmp_path))

    assert get_stream(client, file_id, Range="bytes=0-1").status_code == 502
    assert get_stream(client, file_id, Range="bytes=0-1").status_code == 206
    assert get_stream(client, file_id).status_code == 200

    assert _snapshot(media_import_db, drives.root) == before
    assert sorted(os.listdir(tmp_path)) == listing


# --- I7 and §1.7: the body after the headers -----------------------------------


def _scope(path: str, headers: dict[str, str]) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }


def _drive_asgi(app, path: str, *, disconnect_after_start: bool) -> list[dict]:
    async def run():
        sent: list[dict] = []
        started = asyncio.Event()
        calls = 0

        async def receive():
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"type": "http.request", "body": b"", "more_body": False}
            if disconnect_after_start:
                await started.wait()
                await asyncio.sleep(0.1)
            else:
                await asyncio.Event().wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.start":
                started.set()

        try:
            await asyncio.wait_for(app(_scope(path, {"Range": "bytes=0-"}), receive, send), 5)
        except asyncio.TimeoutError:
            sent.append({"type": "test.timeout"})
        except Exception as exc:  # the relay may let an upstream read error propagate
            sent.append({"type": "test.raised", "exc": exc})
        return sent

    return asyncio.run(run())


def test_spec_addon_198_i7_a_client_disconnect_closes_the_upstream_response(
    stream_app, media_import_db, drives, ydl, upstream,
):
    upstream.handler = lambda _req: Reply(
        206,
        {"Content-Type": "video/mp4", "Accept-Ranges": "bytes",
         "Content-Range": "bytes 0-1048575/1048576", "Content-Length": "1048576"},
        [b"x" * 1024],
        hang=True,
    )
    file_id = seed_loft(media_import_db, drives)

    sent = _drive_asgi(stream_app, STREAM.format(file_id=file_id), disconnect_after_start=True)

    assert {"type": "test.timeout"} not in sent
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 206
    assert len(upstream.bodies) == 1
    assert upstream.bodies[0].closed is True


def test_spec_addon_198_section_2_an_upstream_failure_after_headers_ends_the_body_early(
    stream_app, media_import_db, drives, ydl, upstream,
):
    upstream.handler = lambda _req: Reply(
        206,
        {"Content-Type": "video/mp4", "Accept-Ranges": "bytes",
         "Content-Range": "bytes 0-9/10", "Content-Length": "10"},
        [b"abc"],
        fail=True,
    )
    file_id = seed_loft(media_import_db, drives)

    sent = _drive_asgi(stream_app, STREAM.format(file_id=file_id), disconnect_after_start=False)

    assert {"type": "test.timeout"} not in sent
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 206
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert b"abc".startswith(body)
    assert upstream.bodies[0].closed is True
