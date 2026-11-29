"""SPEC-ADDON-197: provider ``x`` for a post on X, and its import (I1, I2)."""
from __future__ import annotations

import inspect
import json
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text

from app.services import provider_registry
from app.services.provider_registry import (
    GENERIC_PROVIDER,
    detect_provider,
    registered_providers,
)

LOFT_MIME = "application/vnd.litloft.loft+json"
THUMB = "https://pbs.twimg.com/ext_tw_video_thumb/1/pu/img/poster.jpg"


@pytest.fixture(autouse=True)
def _registered():
    from addons.media_import.provider_registration import register_media_import_providers

    provider_registry._reset_for_tests()
    register_media_import_providers()
    yield
    provider_registry._reset_for_tests()


# --- I1 --------------------------------------------------------------------------

_POST_URLS = [
    "https://x.com/someone/status/1860000000000000001",
    "http://x.com/someone/status/1860000000000000001",
    "https://twitter.com/someone/status/1860000000000000001",
    "https://www.x.com/someone/status/1",
    "https://mobile.x.com/someone/status/1",
    "https://m.x.com/someone/status/1",
    "https://www.twitter.com/someone/status/1",
    "https://mobile.twitter.com/someone/status/1",
    "https://m.twitter.com/someone/status/1",
    "https://X.COM/someone/status/1",
    "https://Twitter.Com/someone/status/1",
    "https://MOBILE.TWITTER.COM/someone/status/1",
    "https://x.com/i/status/1860000000000000001",
    "https://x.com/i/web/status/1860000000000000001",
    "https://twitter.com/i/web/status/1",
    "https://x.com/Some_One_99/status/1",
    "https://x.com/_/status/1",
    "https://x.com/someone/status/1/video/1",
    "https://x.com/someone/status/1/photo/2",
    "https://x.com/someone/status/1/",
    "https://x.com/someone/status/1/video/1/",
    "https://x.com/someone/status/1?s=20",
    "https://x.com/someone/status/1/?s=20&t=abc",
    "https://x.com/someone/status/1#reply",
    "https://x.com/someone/status/1/video/2?s=46#m",
]

_NOT_POST_URLS = [
    "https://x.com/someone",
    "https://x.com/someone/",
    "https://x.com/i/lists/1234",
    "https://x.com/someone/lists",
    "https://x.com/i/broadcasts/1abcdef",
    "https://x.com/i/spaces/1abcdef",
    "https://t.co/AbCdEf123",
    "https://notx.com/someone/status/1",
    "https://evilx.com/someone/status/1",
    "https://mytwitter.com/someone/status/1",
    "https://x.com.evil.example/someone/status/1",
    "https://evil.example/x.com/someone/status/1",
    "https://web.x.com/someone/status/1",
    "https://x.com/someone/status/1/analytics",
    "https://x.com/someone/status/1abc",
    "https://x.com/someone/status/",
    "https://x.com/someone/status/1/video/",
    "https://x.com/someone/status/1/video/1/extra",
    "https://x.com/some-one/status/1",
    "https://x.com//status/1",
    "ftp://x.com/someone/status/1",
    "x.com/someone/status/1",
]


@pytest.mark.parametrize("url", _POST_URLS)
def test_spec_addon_197_i1_a_post_url_is_provider_x(url):
    assert detect_provider(url) == "x"


@pytest.mark.parametrize("url", _NOT_POST_URLS)
def test_spec_addon_197_i1_a_url_that_is_not_a_post_url_is_what_it_was(url):
    assert "x" in registered_providers()
    assert detect_provider(url) == GENERIC_PROVIDER


@pytest.mark.parametrize(
    "url, provider",
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube"),
        ("https://youtu.be/dQw4w9WgXcQ", "youtube"),
        ("https://vimeo.com/12345", "vimeo"),
        ("https://soundcloud.com/a/b", "soundcloud"),
    ],
)
def test_spec_addon_197_i1_other_providers_keep_their_urls(url, provider):
    assert "x" in registered_providers()
    assert detect_provider(url) == provider


def test_spec_addon_197_the_x_provider_is_registered_once():
    from addons.media_import.provider_registration import register_media_import_providers

    register_media_import_providers()
    assert registered_providers().count("x") == 1


# --- I2 --------------------------------------------------------------------------

POST = "https://x.com/someone/status/1860000000000000001"
TITLE = "Someone - a post about cats"


def _x_info(**extra) -> dict:
    base = {
        "id": "1860000000000000001",
        "title": TITLE,
        "uploader": "Someone",
        "upload_date": "20261128",
        "duration": 42.5,
        "thumbnail": THUMB,
        "formats": [
            {"format_id": "http-2176", "protocol": "https", "ext": "mp4",
             "url": "https://video.twimg.com/ext_tw_video/1/pu/vid/avc1/1280x720/a.mp4",
             "height": 720, "tbr": 2176},
        ],
    }
    base.update(extra)
    return base


def _ydl_for(info: dict):
    class _YDL:
        built: list[dict] = []

        def __init__(self, opts=None, *_a, **_kw):
            type(self).built.append(dict(opts or {}))

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def extract_info(self, _url, download=False, **_kw):
            return json.loads(json.dumps(info))

        def download(self, _urls):
            return 0

    return _YDL


def _create(url: str) -> tuple[str, str]:
    from addons.media_import.service import LoftManager

    with patch("addons.media_import.service._extract_title_sync", return_value=TITLE):
        return LoftManager().create_loft_sync(url, "drv", "")


def _fetch(file_id: str, url: str, info: dict) -> MagicMock:
    from addons.media_import.service import LoftFetchItem, LoftManager

    thumb = MagicMock(return_value=f".by-id/{file_id}.jpg")
    with patch("yt_dlp.YoutubeDL", _ydl_for(info)), \
            patch("addons.media_import.service._save_loft_thumbnail", thumb):
        LoftManager()._fetch_and_update(LoftFetchItem(file_id=file_id, url=url, drive="drv"))
    return thumb


def _meta(session, file_id: str) -> dict:
    db = session()
    try:
        row = db.execute(
            text("SELECT * FROM loft_metadata WHERE file_id = :f"), {"f": file_id}
        ).mappings().first()
        assert row is not None, "no loft_metadata row"
        return dict(row)
    finally:
        db.close()


def _duration(session, file_id: str):
    db = session()
    try:
        return db.execute(
            text("SELECT duration FROM files WHERE id = :f"), {"f": file_id}
        ).scalar()
    finally:
        db.close()


def _thumbnail_args(thumb: MagicMock) -> list[dict]:
    from addons.media_import import service

    sig = inspect.signature(service._save_loft_thumbnail)
    return [dict(sig.bind(*c.args, **c.kwargs).arguments) for c in thumb.call_args_list]


@pytest.mark.parametrize(
    "url",
    [POST, "https://twitter.com/someone/status/1860000000000000001/video/1"],
)
def test_spec_addon_197_i2_the_loft_written_for_a_post_url(media_import_db, drive_path, url):
    file_id, filename = _create(url)

    assert filename == f"{TITLE}.loft"
    body = json.loads((drive_path / filename).read_text(encoding="utf-8"))
    assert body == {"provider": "x", "url": url}
    assert isinstance(file_id, str) and file_id


def test_spec_addon_197_i2_the_metadata_fetch_for_a_post(media_import_db, drive_path):
    file_id, _ = _create(POST)

    thumb = _fetch(file_id, POST, _x_info())

    meta = _meta(media_import_db, file_id)
    assert meta["provider"] == "x"
    assert meta["channel"] == "Someone"
    assert meta["published_at"]
    assert not meta["has_captions"]
    assert _duration(media_import_db, file_id) == pytest.approx(42.5)
    calls = _thumbnail_args(thumb)
    assert len(calls) == 1
    assert calls[0]["thumbnail_url"] == THUMB
    assert not calls[0].get("fallback_urls")


def test_spec_addon_197_i2_published_at_is_read_from_upload_date_as_for_any_provider(
    media_import_db, drive_path,
):
    """The stored form of ``published_at`` is whatever every provider stores."""
    x_id, _ = _create(POST)
    yt_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    yt_id, _ = _create(yt_url)

    _fetch(x_id, POST, _x_info())
    _fetch(yt_id, yt_url, _x_info(channel="Someone"))

    x_meta, yt_meta = _meta(media_import_db, x_id), _meta(media_import_db, yt_id)
    assert x_meta["provider"] == "x"
    assert x_meta["published_at"] == yt_meta["published_at"]
    assert x_meta["published_at"]


def test_spec_addon_197_item_4_a_multi_video_post_gets_its_title_and_no_duration_or_thumbnail(
    media_import_db, drive_path,
):
    file_id, filename = _create(POST)
    playlist = {
        "_type": "playlist",
        "id": "1860000000000000001",
        "title": TITLE,
        "uploader": "Someone",
        "upload_date": "20261128",
        "entries": [
            _x_info(id="1"),
            _x_info(id="2"),
        ],
    }

    thumb = _fetch(file_id, POST, playlist)

    meta = _meta(media_import_db, file_id)
    assert meta["provider"] == "x"
    assert (drive_path / filename).exists()
    assert _duration(media_import_db, file_id) in (None, 0)
    assert [c.get("thumbnail_url") for c in _thumbnail_args(thumb)] in ([], [None])


@pytest.mark.parametrize(
    "url", ["https://x.com/someone", "https://twitter.com/i/lists/1234"]
)
def test_spec_addon_197_item_5_a_profile_or_list_url_is_imported_as_generic(
    media_import_db, drive_path, url,
):
    assert "x" in registered_providers()
    _, filename = _create(url)

    body = json.loads((drive_path / filename).read_text(encoding="utf-8"))
    assert body.get("provider", GENERIC_PROVIDER) == GENERIC_PROVIDER
