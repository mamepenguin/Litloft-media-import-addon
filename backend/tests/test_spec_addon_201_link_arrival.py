"""SPEC-ADDON-201: ``POST /link`` records a share's inbox arrival, and an X post
without a video is ``unsupported_url``.

yt-dlp is cut at the title fetch; the WS broadcast is collected.
"""
from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from yt_dlp.utils import DownloadError, ExtractorError

LINK = "/api/addons/media_import/link"
SHARE = {"source": "share", "i18n_key": "inbox.sourceShare"}
X_POST = "https://x.com/someone/status/1790000000000000000"
NO_VIDEO = "No video could be found in this tweet"


@pytest.fixture(autouse=True)
def _register_providers():
    from app.services import provider_registry
    from addons.media_import.provider_registration import (
        register_media_import_providers,
    )

    provider_registry._reset_for_tests()
    register_media_import_providers()
    yield
    provider_registry._reset_for_tests()


@pytest.fixture()
def client(media_import_db, drive_path):
    from addons.media_import.router import router

    app = FastAPI()
    app.include_router(router)
    c = TestClient(app, raise_server_exceptions=False)
    c.headers["X-Lit-Drive"] = "drv"
    return c


@pytest.fixture()
def events():
    """Every broadcast and every enqueued fetch, in the order they happened."""
    return []


@pytest.fixture()
def broadcasts(monkeypatch, media_import_db, events):
    """Collect (event, data, drive, open inbox rows visible to a fresh session)."""
    import app.services.ws as ws

    calls: list[tuple[str, dict, str | None, int]] = []

    def _committed_rows() -> int:
        db = media_import_db()
        try:
            return db.execute(
                text("SELECT COUNT(*) FROM inbox_items WHERE done_at IS NULL")
            ).scalar_one()
        finally:
            db.close()

    async def fake_broadcast(event, data, drive=None):
        calls.append((event, data, drive, _committed_rows()))
        events.append(("broadcast", event))

    def fake_from_thread(event, data, drive=None):
        calls.append((event, data, drive, _committed_rows()))
        events.append(("broadcast", event))

    monkeypatch.setattr(ws.manager, "broadcast", fake_broadcast)
    monkeypatch.setattr(ws, "broadcast_from_thread", fake_from_thread)
    return calls


@pytest.fixture()
def enqueued(events):
    from addons.media_import.router import loft_manager

    captured: list[tuple[str, str, str, str]] = []

    async def _capture(
        file_id: str, url: str, drive: str, stt_mode: str = "manual"
    ) -> None:
        captured.append((file_id, url, drive, stt_mode))
        events.append(("enqueue", file_id))

    with patch.object(loft_manager, "enqueue_fetch", _capture):
        yield captured


def _inbox_events(calls) -> list[tuple[str, dict, str | None]]:
    return [(e, d, drv) for e, d, drv, _ in calls if e == "inbox.updated"]


def _inbox_rows(media_import_db) -> list[dict]:
    db = media_import_db()
    try:
        return [
            dict(r._mapping)
            for r in db.execute(
                text(
                    "SELECT drive, file_id, source, source_i18n_key, done_at "
                    "FROM inbox_items ORDER BY id"
                )
            ).all()
        ]
    finally:
        db.close()


def _files_rows(media_import_db) -> int:
    db = media_import_db()
    try:
        return db.execute(text("SELECT COUNT(*) FROM files")).scalar_one()
    finally:
        db.close()


def _retire(media_import_db, drive_path, file_id: str, filename: str, state: str) -> None:
    """Close the file's inbox row, trash it or mark it missing, and remove the ``.loft``
    so the next create at the same path takes the revival branch."""
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
    column = "deleted_at" if state == "trashed" else "missing_since"
    db = media_import_db()
    try:
        db.execute(
            text("UPDATE inbox_items SET done_at = :now WHERE file_id = :id"),
            {"now": now, "id": file_id},
        )
        db.execute(
            text(f"UPDATE files SET {column} = :now WHERE id = :id"),
            {"now": now, "id": file_id},
        )
        db.commit()
    finally:
        db.close()
    (drive_path / filename).unlink()


def _post(client, *, arrival: dict | None = None, url: str = "https://vimeo.com/123456",
          folder_path: str = ""):
    body: dict = {"url": url, "drive": "drv", "folder_path": folder_path}
    if arrival is not None:
        body["arrival"] = arrival
    with patch(
        "addons.media_import.service._extract_title_sync",
        return_value="Shared Video",
    ):
        return client.post(LINK, json=body)


class TestArrival:
    @pytest.mark.parametrize("folder_path", ["", "Inbox"])
    def test_spec_addon_201_i4_a_link_with_arrival_leaves_one_open_share_row(
        self, client, media_import_db, drive_path, broadcasts, enqueued, folder_path,
    ) -> None:
        """SPEC-ADDON-201 I4: one open row with the given source and key, for the new file."""
        res = _post(client, arrival=SHARE, folder_path=folder_path)

        assert res.status_code == 200, res.text
        file_id = res.json()["file_id"]
        assert _inbox_rows(media_import_db) == [
            {
                "drive": "drv",
                "file_id": file_id,
                "source": "share",
                "source_i18n_key": "inbox.sourceShare",
                "done_at": None,
            }
        ]

    def test_spec_addon_201_i4_one_inbox_event_after_the_commit_and_before_the_fetch(
        self, client, media_import_db, drive_path, broadcasts, enqueued, events,
    ) -> None:
        """SPEC-ADDON-201 §1.3, I4: one ``inbox.updated`` for the drive, the row already
        committed, sent before the metadata fetch is enqueued."""
        res = _post(client, arrival=SHARE)

        assert res.status_code == 200, res.text
        inbox = [c for c in broadcasts if c[0] == "inbox.updated"]
        assert [(e, d, drv) for e, d, drv, _ in inbox] == [
            ("inbox.updated", {"drive": "drv"}, "drv")
        ]
        assert inbox[0][3] == 1
        order = [kind for kind, name in events if kind == "enqueue" or name == "inbox.updated"]
        assert order == ["broadcast", "enqueue"]

    def test_spec_addon_201_i4_without_arrival_no_row_and_no_event_while_with_it_one_each(
        self, client, media_import_db, drive_path, broadcasts, enqueued,
    ) -> None:
        """SPEC-ADDON-201 §1.5, I4; SPEC-CORE-032 I1 as revised: only the call carrying
        ``arrival`` writes a row and notifies."""
        silent = _post(client, url="https://vimeo.com/111")
        assert silent.status_code == 200, silent.text
        assert _inbox_rows(media_import_db) == []
        assert _inbox_events(broadcasts) == []

        shared = _post(client, url="https://vimeo.com/222", arrival=SHARE)
        assert shared.status_code == 200, shared.text
        assert [r["file_id"] for r in _inbox_rows(media_import_db)] == [
            shared.json()["file_id"]
        ]
        assert _inbox_events(broadcasts) == [("inbox.updated", {"drive": "drv"}, "drv")]

    @pytest.mark.parametrize("state", ["trashed", "missing"])
    def test_spec_addon_201_i4_a_revived_row_gets_one_open_arrival(
        self, client, media_import_db, drive_path, broadcasts, enqueued, state,
    ) -> None:
        """SPEC-ADDON-201 §1.2, I4: the revived-row branch leaves exactly one open row."""
        first = _post(client, arrival=SHARE)
        assert first.status_code == 200, first.text
        file_id = first.json()["file_id"]
        filename = first.json()["filename"]
        _retire(media_import_db, drive_path, file_id, filename, state)

        again = _post(client, arrival=SHARE)

        assert again.status_code == 200, again.text
        assert again.json()["file_id"] == file_id
        rows = _inbox_rows(media_import_db)
        assert len(rows) == 1
        assert rows[0]["file_id"] == file_id
        assert rows[0]["source"] == "share"
        assert rows[0]["done_at"] is None
        assert len(_inbox_events(broadcasts)) == 2

        _retire(media_import_db, drive_path, file_id, filename, state)
        silent = _post(client)

        assert silent.status_code == 200, silent.text
        assert silent.json()["file_id"] == file_id
        rows = _inbox_rows(media_import_db)
        assert len(rows) == 1
        assert rows[0]["done_at"] is not None
        assert len(_inbox_events(broadcasts)) == 2

    def test_spec_addon_201_i4_a_revived_rows_arrival_is_in_the_files_transaction(
        self, client, media_import_db, drive_path, broadcasts, enqueued,
    ) -> None:
        """SPEC-ADDON-201 §1.2, §2, I4: when the arrival on the revived branch cannot be
        written, the file stays trashed, no ``.loft`` is left and the row is unchanged."""
        first = _post(client, arrival=SHARE)
        assert first.status_code == 200, first.text
        file_id = first.json()["file_id"]
        _retire(media_import_db, drive_path, file_id, first.json()["filename"], "trashed")
        db = media_import_db()
        try:
            for when in ("INSERT", "UPDATE"):
                db.execute(text(
                    f"CREATE TRIGGER refuse_inbox_{when.lower()} BEFORE {when} ON inbox_items "
                    "BEGIN SELECT RAISE(ABORT, 'refused'); END"
                ))
            db.commit()
        finally:
            db.close()

        res = _post(client, arrival=SHARE)

        assert res.status_code == 500, res.text
        assert res.json() == {"detail": "failed"}
        assert sorted(drive_path.rglob("*.loft")) == []
        db = media_import_db()
        try:
            deleted_at = db.execute(
                text("SELECT deleted_at FROM files WHERE id = :id"), {"id": file_id}
            ).scalar_one()
        finally:
            db.close()
        assert deleted_at is not None
        rows = _inbox_rows(media_import_db)
        assert len(rows) == 1
        assert rows[0]["done_at"] is not None
        assert len(_inbox_events(broadcasts)) == 1

    def test_spec_addon_201_i4_the_row_is_in_the_files_transaction(
        self, client, media_import_db, drive_path, broadcasts, enqueued,
    ) -> None:
        """SPEC-ADDON-201 §2, I4: a failed row write leaves no ``.loft``, no file row, no
        inbox row, and no event."""
        db = media_import_db()
        try:
            db.execute(text(
                "CREATE TRIGGER refuse_inbox BEFORE INSERT ON inbox_items "
                "BEGIN SELECT RAISE(ABORT, 'refused'); END"
            ))
            db.commit()
        finally:
            db.close()

        res = _post(client, arrival=SHARE)

        assert res.status_code == 500, res.text
        assert res.json() == {"detail": "failed"}
        assert sorted(drive_path.rglob("*.loft")) == []
        assert _files_rows(media_import_db) == 0
        assert _inbox_rows(media_import_db) == []
        assert _inbox_events(broadcasts) == []
        assert enqueued == []

    @pytest.mark.parametrize(
        "arrival",
        [
            {"source": "Share", "i18n_key": "inbox.sourceShare"},
            {"source": "", "i18n_key": "inbox.sourceShare"},
            {"source": "a" * 65, "i18n_key": "inbox.sourceShare"},
            {"source": "share", "i18n_key": "1nbox.source"},
            {"source": "share", "i18n_key": "inbox-source"},
            {"source": "share", "i18n_key": "a" * 129},
            {"source": "share", "i18n_key": "inbox.sourceShare", "extra": 1},
            {"source": "share"},
            {"i18n_key": "inbox.sourceShare"},
        ],
        ids=[
            "uppercase-source",
            "empty-source",
            "source-too-long",
            "i18n-starts-with-digit",
            "i18n-has-dash",
            "i18n-too-long",
            "extra-key",
            "missing-i18n-key",
            "missing-source",
        ],
    )
    def test_spec_addon_201_an_invalid_arrival_is_422_and_writes_nothing(
        self, client, media_import_db, drive_path, broadcasts, enqueued, arrival,
    ) -> None:
        """SPEC-ADDON-201 §1.1, §2: request validation refuses it; nothing is written."""
        res = _post(client, arrival=arrival)

        assert res.status_code == 422, res.text
        assert sorted(drive_path.rglob("*.loft")) == []
        assert _files_rows(media_import_db) == 0
        assert _inbox_rows(media_import_db) == []
        assert enqueued == []


class TestNoVideo:
    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(
                DownloadError(
                    f"ERROR: [twitter] 1790000000000000000: {NO_VIDEO}",
                    exc_info=(ExtractorError, ExtractorError(NO_VIDEO, expected=True), None),
                ),
                id="with-exc-info",
            ),
            pytest.param(
                DownloadError(f"ERROR: [twitter] 1790000000000000000: {NO_VIDEO}"),
                id="without-exc-info",
            ),
        ],
    )
    def test_spec_addon_201_i5_a_post_without_a_video_is_unsupported_url_and_writes_nothing(
        self, client, media_import_db, drive_path, broadcasts, enqueued, error,
    ) -> None:
        """SPEC-ADDON-201 §1.4, I5: 422 ``unsupported_url``; no file, no row, no inbox row."""
        with patch(
            "addons.media_import.service._extract_title_sync",
            side_effect=error,
        ):
            res = client.post(
                LINK,
                json={"url": X_POST, "drive": "drv", "folder_path": "", "arrival": SHARE},
            )

        assert res.status_code == 422, res.text
        assert res.json() == {"detail": "unsupported_url"}
        assert sorted(drive_path.rglob("*.loft")) == []
        assert _files_rows(media_import_db) == 0
        assert _inbox_rows(media_import_db) == []
        assert _inbox_events(broadcasts) == []
        assert enqueued == []
