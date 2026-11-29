"""SPEC-ADDON-198 I4, I5, I10, I11: what the X stream relay asks for and what it answers."""
from __future__ import annotations

import os
import shutil

import httpx
import pytest
from yt_dlp.utils import DownloadError

from addons.media_import.tests.x_stream_support import (  # noqa: F401
    BODY,
    FORMAT_HEADERS,
    MEDIA_A,
    MEDIA_B,
    POST_URL,
    Reply,
    Upstream,
    assert_no_url_logged,
    assert_nothing_above_debug,
    assert_one_warning_for,
    client,
    drives,
    fmt,
    get_stream,
    hls,
    info,
    logs,
    seed_loft,
    stream_app,
    upstream,
    ydl,
)

TEN = b"0123456789"
MP4 = {"Content-Type": "video/mp4", "Accept-Ranges": "bytes"}


# --- I4: answers -----------------------------------------------------------------

_RELAYED = [
    pytest.param(
        "bytes=0-1",
        Reply(206, {**MP4, "Content-Range": "bytes 0-1/1024"}, [BODY[:2]]),
        206, BODY[:2], {"content-range": "bytes 0-1/1024", "content-length": "2"},
        id="probe-206",
    ),
    pytest.param(
        "bytes=500-599",
        Reply(206, {**MP4, "Content-Range": "bytes 500-599/1024"}, [BODY[500:600]]),
        206, BODY[500:600], {"content-range": "bytes 500-599/1024", "content-length": "100"},
        id="mid-file-206",
    ),
    pytest.param(
        None, Reply(200, MP4, [TEN]), 200, TEN, {"content-length": "10"},
        id="no-range-200",
    ),
    pytest.param(
        "bytes=0-1", Reply(200, MP4, [TEN]),
        206, b"01", {"content-range": "bytes 0-1/10", "content-length": "2"},
        id="200-cut-to-0-1",
    ),
    pytest.param(
        "bytes=0-0", Reply(200, MP4, [TEN[:4], TEN[4:]]),
        206, b"0", {"content-range": "bytes 0-0/10", "content-length": "1"},
        id="200-cut-to-one-byte",
    ),
    pytest.param(
        "bytes=0-", Reply(200, MP4, [TEN[:3], TEN[3:]]),
        206, TEN, {"content-range": "bytes 0-9/10", "content-length": "10"},
        id="200-open-range",
    ),
    pytest.param(
        "bytes=0-99", Reply(200, MP4, [TEN]),
        206, TEN, {"content-range": "bytes 0-9/10", "content-length": "10"},
        id="200-range-clamped-to-length",
    ),
]


@pytest.mark.parametrize("rng, reply, status, body, headers", _RELAYED)
def test_spec_addon_198_i4_a_relayed_answer(
    client, media_import_db, drives, ydl, upstream, logs, rng, reply, status, body, headers,
):
    upstream.handler = lambda _req: reply
    file_id = seed_loft(media_import_db, drives)

    res = get_stream(client, file_id, **({"Range": rng} if rng else {}))

    assert res.status_code == status, res.text
    assert res.content == body
    for name, value in headers.items():
        assert res.headers.get(name) == value, name
    assert res.headers.get("cache-control") == "no-store"
    assert res.headers.get("content-type") == "video/mp4"
    assert res.headers.get("accept-ranges") == "bytes"
    assert_nothing_above_debug(logs)
    assert_no_url_logged(logs, POST_URL, MEDIA_A)


def test_spec_addon_198_i4_an_upstream_416_is_416_with_its_content_range(
    client, media_import_db, drives, ydl, upstream,
):
    upstream.handler = lambda _req: Reply(
        416, {"Content-Range": "bytes */1024", "Content-Type": "text/plain"}, [b""],
    )
    file_id = seed_loft(media_import_db, drives)

    res = get_stream(client, file_id, Range="bytes=5000-")

    assert res.status_code == 416, res.text
    assert res.headers.get("content-range") == "bytes */1024"
    assert res.headers.get("cache-control") == "no-store"


_BAD_GATEWAY = [
    pytest.param("bytes=5-9", Reply(200, MP4, [TEN]), id="200-to-a-range-not-at-0"),
    pytest.param("bytes=0-1", Reply(200, MP4, [TEN], content_length=False), id="200-without-length-to-a-range"),
    pytest.param("bytes=0-1,4-5", Reply(200, MP4, [TEN]), id="200-to-a-multi-range"),
    pytest.param("bytes=0-1", Reply(500, {}, [b"oops"]), id="upstream-500"),
    pytest.param("bytes=0-1", Reply(401, {}, [b""]), id="upstream-401"),
    pytest.param("bytes=0-1", Reply(429, {}, [b""]), id="upstream-429"),
    pytest.param("bytes=0-1", Reply(204, {}, [b""]), id="upstream-204"),
    pytest.param(
        None,
        Reply(206, {**MP4, "Content-Range": "bytes 0-9/10"}, [TEN]),
        id="206-to-a-request-without-range",
    ),
    pytest.param(
        None,
        Reply(416, {"Content-Range": "bytes */1024", "Content-Type": "text/plain"}, [b""]),
        id="416-to-a-request-without-range",
    ),
    pytest.param(
        "bytes=0-1",
        Reply(exc=httpx.ConnectError("refused")),
        id="connection-error-before-headers",
    ),
]


@pytest.mark.parametrize("rng, reply", _BAD_GATEWAY)
def test_spec_addon_198_i4_any_other_upstream_answer_is_502(
    client, media_import_db, drives, ydl, upstream, logs, rng, reply,
):
    upstream.handler = lambda _req: reply
    file_id = seed_loft(media_import_db, drives)

    res = get_stream(client, file_id, **({"Range": rng} if rng else {}))

    assert res.status_code == 502, res.text
    assert_one_warning_for(logs, file_id)
    assert_no_url_logged(logs, POST_URL, MEDIA_A)


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_spec_addon_198_i4_a_redirect_is_502_and_never_followed(
    client, media_import_db, drives, ydl, upstream, logs, status,
):
    upstream.handler = lambda _req: Reply(
        status, {"Location": "https://elsewhere.example/a.mp4"}, [b""],
    )
    file_id = seed_loft(media_import_db, drives)

    res = get_stream(client, file_id, Range="bytes=0-1")

    assert res.status_code == 502, res.text
    assert upstream.urls == [MEDIA_A]
    assert_one_warning_for(logs, file_id)


@pytest.mark.parametrize(
    "result",
    [
        pytest.param(DownloadError("ERROR: No video could be found in this tweet"), id="yt-dlp-raises"),
        pytest.param(RuntimeError("extractor broke"), id="yt-dlp-raises-other"),
        pytest.param(info(hls()), id="only-hls"),
        pytest.param(info(), id="no-formats"),
        pytest.param({"_type": "playlist", "entries": [{"id": "1"}]}, id="playlist-with-no-formats"),
    ],
)
def test_spec_addon_198_i4_a_resolution_that_fails_or_finds_no_format_is_502_with_no_request(
    client, media_import_db, drives, ydl, upstream, logs, result,
):
    ydl.results = [result]
    file_id = seed_loft(media_import_db, drives)

    res = get_stream(client, file_id, Range="bytes=0-1")

    assert res.status_code == 502, res.text
    assert upstream.requests == []
    assert_one_warning_for(logs, file_id)
    assert_no_url_logged(logs, POST_URL, MEDIA_A)


# --- I5: what is resolved and what is sent ---------------------------------------

A = "https://video.twimg.com/v/a.mp4"
B = "https://video.twimg.com/v/b.mp4"
C = "https://video.twimg.com/v/c.mp4"

_CHOICE = [
    pytest.param([fmt(A, height=360), fmt(B, height=720), fmt(C, height=180)], B, id="greatest-height"),
    pytest.param([fmt(A, height=720, tbr=950), fmt(B, height=720, tbr=2176)], B, id="height-tie-greater-tbr"),
    pytest.param([fmt(A, height=720, tbr=2176), fmt(B, height=720, tbr=950)], A, id="height-tie-greater-tbr-first"),
    pytest.param([fmt(A, height=720, tbr=1.0), fmt(B, height=720, tbr=None)], A, id="missing-tbr-counts-as-0"),
    pytest.param([fmt(A, height=720, tbr=None), fmt(B, height=720, tbr=None)], B, id="full-tie-later-wins"),
    pytest.param([fmt(A, height=720, tbr=800), fmt(B, height=720, tbr=800)], B, id="equal-tbr-later-wins"),
    pytest.param([fmt(A, height=360), hls()], A, id="hls-is-not-kept"),
    pytest.param([fmt(A, height=360), fmt(B, height=720, ext="webm")], A, id="non-mp4-is-not-kept"),
    pytest.param([fmt(A, height=360), fmt(B, height=720, protocol="http")], A, id="protocol-http-is-not-kept"),
    pytest.param([fmt(A, height=360), fmt("http://video.twimg.com/v/b.mp4", height=720)], A, id="http-url-is-not-kept"),
    pytest.param([fmt(A, height=360), fmt("https://pbs.twimg.com/v/b.mp4", height=720)], A, id="other-twimg-host-is-not-kept"),
    pytest.param([fmt(A, height=360), fmt("https://video.twimg.com.evil.example/b.mp4", height=720)], A, id="lookalike-host-is-not-kept"),
    pytest.param([fmt(A, height=360), fmt("https://evil.example/video.twimg.com/b.mp4", height=720)], A, id="host-in-path-is-not-kept"),
]


@pytest.mark.parametrize("formats, expected", _CHOICE)
def test_spec_addon_198_i5_the_chosen_format(
    client, media_import_db, drives, ydl, upstream, formats, expected,
):
    ydl.results = [info(*formats)]
    file_id = seed_loft(media_import_db, drives)

    res = get_stream(client, file_id, Range="bytes=0-1")

    assert res.status_code == 206, res.text
    assert upstream.urls == [expected]


def test_spec_addon_198_i5_a_playlist_plays_its_first_entry_with_formats(
    client, media_import_db, drives, ydl, upstream,
):
    ydl.results = [{
        "_type": "playlist",
        "title": "Someone - three videos",
        "entries": [
            {"id": "1", "title": "no formats"},
            {"id": "2", "formats": [fmt(B, height=360)]},
            {"id": "3", "formats": [fmt(C, height=720)]},
        ],
    }]
    file_id = seed_loft(media_import_db, drives)

    res = get_stream(client, file_id, Range="bytes=0-1")

    assert res.status_code == 206, res.text
    assert upstream.urls == [B]


@pytest.mark.parametrize(
    "url",
    [
        "https://x.com/someone/status/1860000000000000001/video/2",
        "https://twitter.com/i/web/status/1860000000000000001",
    ],
)
def test_spec_addon_198_i5_the_resolution_reads_the_files_own_url(
    client, media_import_db, drives, ydl, upstream, url,
):
    file_id = seed_loft(media_import_db, drives, url=url)

    res = get_stream(client, file_id, Range="bytes=0-1")

    assert res.status_code == 206, res.text
    assert [call[0] for call in ydl.calls] == [url]
    assert ydl.calls[0][1]["download"] is False


def test_spec_addon_198_i5_the_upstream_request(
    client, media_import_db, drives, ydl, upstream,
):
    file_id = seed_loft(media_import_db, drives)

    res = get_stream(
        client, file_id,
        Range="bytes=0-1",
        Cookie="access_token=abc; lit_viewer=me",
        Referer="http://litloft.local/file/x",
        Origin="http://litloft.local",
    )

    assert res.status_code == 206, res.text
    assert len(upstream.requests) == 1
    sent = upstream.requests[0]
    assert sent.method == "GET"
    assert str(sent.url) == MEDIA_A
    for name, value in FORMAT_HEADERS.items():
        assert sent.headers.get(name) == value, name
    assert sent.headers.get("range") == "bytes=0-1"
    assert sent.headers.get("accept-encoding") == "identity"
    for name in ("cookie", "referer", "origin", "authorization"):
        assert name not in sent.headers, name


def test_spec_addon_198_i10_httpx_logs_no_media_url_but_still_logs_other_hosts(
    client, media_import_db, drives, ydl, upstream, logs,
):
    import logging

    file_id = seed_loft(media_import_db, drives)

    res = get_stream(client, file_id, Range="bytes=0-1")

    assert res.status_code == 206, res.text
    assert [r.getMessage() for r in logs.records if MEDIA_A in r.getMessage()] == []
    logging.getLogger("httpx").info(
        'HTTP Request: GET https://elsewhere.example/a.mp4 "HTTP/1.1 200 OK"'
    )
    assert [
        r.getMessage() for r in logs.records if "elsewhere.example/a.mp4" in r.getMessage()
    ]


def test_spec_addon_198_i5_no_range_is_sent_when_the_browser_sent_none(
    client, media_import_db, drives, ydl, upstream,
):
    file_id = seed_loft(media_import_db, drives)

    res = get_stream(client, file_id)

    assert res.status_code == 200, res.text
    assert "range" not in upstream.requests[0].headers


def test_spec_addon_198_i5_cookie_referer_and_origin_in_the_formats_headers_are_not_sent(
    client, media_import_db, drives, ydl, upstream,
):
    headers = {
        **FORMAT_HEADERS,
        "Cookie": "auth_token=from-yt-dlp",
        "Referer": "https://x.com/",
        "Origin": "https://x.com",
    }
    ydl.results = [info(fmt(MEDIA_A, headers=headers))]
    file_id = seed_loft(media_import_db, drives)

    res = get_stream(client, file_id, Range="bytes=0-1")

    assert res.status_code == 206, res.text
    sent = upstream.requests[0].headers
    assert sent.get("user-agent") == FORMAT_HEADERS["User-Agent"]
    for name in ("cookie", "referer", "origin"):
        assert name not in sent, name


# --- I11 / SPEC-ADDON-142 I3, I4, I6 as revised ---------------------------------

STREAM_ROW = {
    "quiet": True,
    "no_warnings": True,
    "cachedir": False,
    "noplaylist": True,
    "socket_timeout": 10,
}


def test_spec_addon_198_i11_spec_addon_142_i4_the_resolution_options_are_its_row_plus_node_only(
    client, media_import_db, drives, ydl, upstream,
):
    file_id = seed_loft(media_import_db, drives)

    res = get_stream(client, file_id, Range="bytes=0-1")

    assert res.status_code == 206, res.text
    assert ydl.built, "no yt_dlp.YoutubeDL was built"
    for opts in ydl.built:
        assert opts == {**STREAM_ROW, "js_runtimes": {"node": {}}}
        assert "remote_components" not in opts


@pytest.fixture()
def no_node_on_path(monkeypatch):
    kept = [
        d for d in os.environ.get("PATH", "").split(os.pathsep)
        if d and not os.path.exists(os.path.join(d, "node"))
    ]
    monkeypatch.setenv("PATH", os.pathsep.join(kept))
    assert shutil.which("node") is None


def test_spec_addon_198_i11_spec_addon_142_i6_without_node_the_resolution_options_build_a_real_youtubedl(
    client, media_import_db, drives, ydl, upstream, no_node_on_path,
):
    import importlib

    file_id = seed_loft(media_import_db, drives)
    res = get_stream(client, file_id, Range="bytes=0-1")
    assert res.status_code == 206, res.text
    assert ydl.built

    real = importlib.import_module("yt_dlp.YoutubeDL").YoutubeDL
    for opts in ydl.built:
        assert opts.get("js_runtimes") == {"node": {}}
        with real(opts):
            pass
