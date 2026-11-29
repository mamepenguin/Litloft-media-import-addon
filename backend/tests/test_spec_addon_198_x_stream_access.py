"""SPEC-ADDON-198 I3 and §6: which files the X stream relay serves at all.

Every refusal is checked against a control on the same client: a valid ``x``
``.loft`` answering 206, so a 404 that only means "no such route" fails.
"""
from __future__ import annotations

import json

import pytest

from addons.media_import.tests.x_stream_support import (  # noqa: F401
    LOFT_MIME,
    MEDIA_A,
    POST_URL,
    assert_no_url_logged,
    assert_one_warning_for,
    bearer_for,
    client,
    drives,
    get_stream,
    logs,
    loft_body,
    new_id,
    seed_file,
    seed_loft,
    stream_app,
    upstream,
    ydl,
)


def _assert_control_plays(client, media_import_db, drives, ydl, upstream) -> None:
    control = seed_loft(media_import_db, drives)
    res = get_stream(client, control, Range="bytes=0-1")
    assert res.status_code == 206, res.text
    assert ydl.extracts == 1
    assert len(upstream.requests) == 1


def _refused(client, media_import_db, drives, ydl, upstream, logs, file_id, status):
    res = get_stream(client, file_id, Range="bytes=0-1")
    assert res.status_code == status, res.text
    assert ydl.extracts == 0
    assert ydl.built == []
    assert upstream.requests == []
    _assert_control_plays(client, media_import_db, drives, ydl, upstream)
    assert_one_warning_for(logs, file_id)
    assert_no_url_logged(logs, POST_URL, MEDIA_A)


_LOFT_CASES = [
    pytest.param({"mime": "video/mp4"}, id="not-a-loft-mime"),
    pytest.param({"write": False}, id="loft-absent-on-disk"),
    pytest.param({"content": b"{not json"}, id="not-json"),
    pytest.param({"content": b'["x", "https://x.com/a/status/1"]'}, id="json-not-an-object"),
    pytest.param({"content": loft_body(provider="youtube")}, id="provider-youtube"),
    pytest.param({"content": loft_body(provider="generic")}, id="provider-generic"),
    pytest.param({"content": json.dumps({"url": POST_URL}).encode()}, id="provider-absent"),
    pytest.param({"content": json.dumps({"provider": "x", "url": 1860}).encode()}, id="url-not-a-string"),
    pytest.param({"content": json.dumps({"provider": "x"}).encode()}, id="url-absent"),
    pytest.param({"content": loft_body(url="https://x.com/someone")}, id="url-a-profile"),
    pytest.param({"content": loft_body(url="https://x.com/someone/status/1/analytics")}, id="url-analytics"),
    pytest.param({"content": loft_body(url="https://notx.com/someone/status/1")}, id="url-lookalike-host"),
    pytest.param({"content": loft_body(url="https://video.twimg.com/a.mp4")}, id="url-the-media-host"),
]


@pytest.mark.parametrize("kwargs", _LOFT_CASES)
def test_spec_addon_198_i3_a_file_that_is_not_an_x_loft_is_404_with_no_lookup(
    client, media_import_db, drives, ydl, upstream, logs, kwargs,
):
    file_id = new_id()
    seed_file(media_import_db, drives, file_id, filename=f"{file_id}.loft", **kwargs)
    _refused(client, media_import_db, drives, ydl, upstream, logs, file_id, 404)


def test_spec_addon_198_i3_no_row_is_404_with_no_lookup(
    client, media_import_db, drives, ydl, upstream, logs,
):
    _refused(client, media_import_db, drives, ydl, upstream, logs, new_id(), 404)


def test_spec_addon_198_i3_a_trashed_loft_is_404_with_no_lookup(
    client, media_import_db, drives, ydl, upstream, logs,
):
    file_id = new_id()
    seed_file(media_import_db, drives, file_id, filename=f"{file_id}.loft", trashed=True)
    _refused(client, media_import_db, drives, ydl, upstream, logs, file_id, 404)


def test_spec_addon_198_i3_an_unknown_drive_is_404_with_no_lookup(
    client, media_import_db, drives, ydl, upstream, logs,
):
    file_id = new_id()
    seed_file(media_import_db, drives, file_id, drive="ghost", filename=f"{file_id}.loft")
    _refused(client, media_import_db, drives, ydl, upstream, logs, file_id, 404)


def test_spec_addon_198_i3_a_locked_drive_is_404_with_no_lookup(
    client, media_import_db, drives, ydl, upstream, logs,
):
    file_id = new_id()
    seed_file(media_import_db, drives, file_id, drive="secret", filename=f"{file_id}.loft")
    _refused(client, media_import_db, drives, ydl, upstream, logs, file_id, 404)


def test_spec_addon_198_i3_a_missing_file_on_a_locked_drive_is_404_not_410(
    client, media_import_db, drives, ydl, upstream, logs,
):
    file_id = new_id()
    seed_file(media_import_db, drives, file_id, drive="secret",
              filename=f"{file_id}.loft", missing=True)
    _refused(client, media_import_db, drives, ydl, upstream, logs, file_id, 404)


def test_spec_addon_198_i3_a_missing_file_on_an_accessible_drive_is_410_with_no_lookup(
    client, media_import_db, drives, ydl, upstream, logs,
):
    file_id = new_id()
    seed_file(media_import_db, drives, file_id, filename=f"{file_id}.loft", missing=True)
    _refused(client, media_import_db, drives, ydl, upstream, logs, file_id, 410)


def test_spec_addon_198_i3_a_loft_whose_real_path_leaves_the_drive_is_404(
    client, media_import_db, drives, ydl, upstream, logs, tmp_path,
):
    outside = tmp_path / "outside" / "real.loft"
    outside.parent.mkdir()
    outside.write_bytes(loft_body())
    file_id = new_id()
    seed_file(media_import_db, drives, file_id, filename=f"{file_id}.loft", symlink_to=outside)
    _refused(client, media_import_db, drives, ydl, upstream, logs, file_id, 404)


def test_spec_addon_198_i3_an_unlocked_drive_plays_and_the_credential_is_not_forwarded(
    client, media_import_db, drives, ydl, upstream, monkeypatch,
):
    """§6: the caller's unlocked groups open a protected drive; §5: no credential upstream."""
    file_id = seed_loft(media_import_db, drives, drive="secret")
    auth = bearer_for(["vip"], monkeypatch)

    res = get_stream(client, file_id, Range="bytes=0-1", Authorization=auth)

    assert res.status_code == 206, res.text
    assert upstream.urls == [MEDIA_A]
    sent = upstream.requests[0].headers
    assert "authorization" not in sent
    assert "cookie" not in sent


def test_spec_addon_198_section_6_a_policy_off_drive_still_plays(
    client, media_import_db, drives, ydl, upstream,
):
    file_id = seed_loft(media_import_db, drives, drive="off")

    res = get_stream(client, file_id, Range="bytes=0-1")

    assert res.status_code == 206, res.text
    assert upstream.urls == [MEDIA_A]



def test_spec_addon_198_the_loft_is_found_on_disk_under_another_unicode_form(
    client, media_import_db, drives, ydl, upstream,
):
    """§1.2: the ``.loft`` is read through ``resolve_on_disk``, so an NFD name on disk is found."""
    import unicodedata

    name = unicodedata.normalize("NFC", "café の動画.loft")
    (drives.path("drv") / unicodedata.normalize("NFD", name)).write_bytes(loft_body())
    file_id = new_id()
    seed_file(media_import_db, drives, file_id, filename=name, write=False)

    res = get_stream(client, file_id, Range="bytes=0-1")

    assert res.status_code == 206, res.text
    assert upstream.urls == [MEDIA_A]
