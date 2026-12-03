"""Media Import addon router.

Endpoints:
- POST /api/addons/media_import/link             — URL → .loft generation
- GET  /api/addons/media_import/link/{file_id}/metadata
- POST /api/addons/media_import/link/{file_id}/refresh
- GET  /api/addons/media_import/files/{file_id}/stream — an X post's video relay
- POST /api/addons/media_import/subscriptions
- GET  /api/addons/media_import/subscriptions?drive=X
- DELETE /api/addons/media_import/subscriptions/{id}
- POST /api/addons/media_import/subscriptions/{id}/sync
- POST /api/addons/media_import/subscriptions/{id}/backfill
- GET  /api/addons/media_import/subscriptions/{id}/videos
- POST /api/addons/media_import/subscriptions/{id}/videos/{item_id}/retry
- GET  /api/addons/media_import/watch?lane=...&drive=X&after=...  — one page of a lane
- GET  /api/addons/media_import/channel-videos?provider=&channel= — one channel's ids

On startup:
- Ensures the ``loft_metadata`` table exists (idempotent).
- Registers the youtube/vimeo/soundcloud providers in core's
  ``provider_registry``.
- Starts the metadata fetch worker.
"""
import asyncio
import base64
import binascii
import functools
import json
import logging
from urllib.parse import unquote

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import text

import app.config as config
from app.services.diskpath import resolve_on_disk
from app.auth import check_drive_access, get_unlocked_groups
from app.database import SessionLocal
from app.services import inbox as inbox_service

from .schemas import (
    ActivityEntry,
    ChannelVideoItem,
    ChannelVideosResponse,
    LoftCreateRequest,
    LoftCreateResponse,
    LoftMetadataResponse,
    ResolveConflictRequest,
    ResolveConflictResponse,
    SubscriptionBackfillRequest,
    SubscriptionCreateRequest,
    SubscriptionEnqueueResponse,
    SubscriptionPatchRequest,
    SubscriptionRefreshMetadataResponse,
    SubscriptionResolveRequest,
    SubscriptionResolveResponse,
    SubscriptionResponse,
    SubscriptionSummaryResponse,
    SubscriptionVideoResponse,
    WatchItem,
    WatchLane,
)
from .subscription import db as subdb
from .subscription.registry import (
    ERROR_DISMISSED,
    find_subscription_provider_by_url,
    get_subscription_provider,
)
from .service import (
    LoftTitleFetchError,
    loft_manager,
    subscription_avatar_path,
    _backfill_provider_item_ids,
    _ensure_loft_table,
    _ensure_subscription_tables,
    _LOFT_MIME,
    _resolve_drive_file_path,
    _title_fetch_failure_code,
)
from . import x_stream
from .provider_registration import register_media_import_providers
from .subscription.manager import subscription_manager
from .subscription.registration import register_subscription_providers
from .subscription.scheduler import subscription_scheduler
from .subscription.worker import subscription_worker

logger = logging.getLogger(__name__)

ADDON_META = {
    "label": "Media Import",
    "description": "Import videos and audio from URLs, and subscribe to channels for automatic sync.",
    "icon": "link",
    "scope": "drive",
    "href": "/addons/media_import",
    "navigation": {
        "label": "YouTube & Feeds",
        "i18n_key": "mediaImport.sidebar.label",
        "icon": "rss",
        "placement": "sources",
        "priority": 10,
    },
    "slots": {
        "loft-metadata": [
            {"id": "loft-metadata", "label": "Loft Metadata", "priority": 10},
        ],
        "folder-actions-menu": [
            {"id": "media-import-url", "label": "Import from URL", "priority": 20},
        ],
        "file-actions-menu": [
            {"id": "loft-refresh", "label": "Refresh metadata", "priority": 20},
        ],
        "video-discover-shelves": [
            {
                "id": "media-import-regular",
                "label": "Regular sources",
                "i18n_key": "mediaImport.slots.videoRegular",
                "priority": 10,
            },
            {
                "id": "media-import-feed",
                "label": "New from subscriptions",
                "i18n_key": "mediaImport.slots.videoFeed",
                "priority": 20,
            },
        ],
    },
}

router = APIRouter(prefix="/api/addons/media_import", tags=["media_import"])


def _scoped_drive(
    x_lit_drive: str | None,
    unlocked_groups: list[str],
) -> str:
    """Resolve and authorise the drive scope from the X-Lit-Drive header.

    media_import is ``scope=drive``; addon_proxy enforces the header for
    external addons but in-process addons bypass that path, so each
    handler must validate the header itself. Returns the verified drive
    name. 400 when the header is missing (malformed client), 404 when
    the caller cannot see the drive (existence-hiding per
    design-decisions.md).
    """
    if not x_lit_drive:
        raise HTTPException(status_code=400, detail="Drive context required")
    drive = unquote(x_lit_drive)
    # Also the existence check: it answers an unknown drive exactly as a
    # locked one. A separate lookup here would let a caller tell them apart.
    check_drive_access(drive, unlocked_groups)
    return drive


def _require_body_drive_matches(scoped: str, body_drive: str) -> None:
    """Reject requests whose body asserts a different drive than the
    URL-scoped one. Cross-drive writes from a drive-scoped page are a
    boundary violation regardless of whether the caller has access to
    both drives.
    """
    if body_drive != scoped:
        raise HTTPException(
            status_code=400,
            detail="drive in body does not match X-Lit-Drive scope",
        )


async def on_startup() -> None:
    register_media_import_providers()
    register_subscription_providers()
    _ensure_loft_table()
    _ensure_subscription_tables()
    # Backfill must run after both registries and the schema are ready;
    # it depends on the youtube subscription provider being registered
    # to recognize legacy URLs.
    _backfill_provider_item_ids()
    await loft_manager.start_worker()
    await subscription_worker.start()
    await subscription_scheduler.start()


@router.post("/link", response_model=LoftCreateResponse)
async def create_loft(
    request: LoftCreateRequest,
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> LoftCreateResponse:
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    _require_body_drive_matches(scoped, request.drive)

    if not request.url.strip():
        raise HTTPException(status_code=422, detail="URL is required")

    loop = asyncio.get_running_loop()
    try:
        file_id, filename = await loop.run_in_executor(
            None,
            functools.partial(
                loft_manager.create_loft_sync,
                request.url,
                request.drive,
                request.folder_path,
                arrival=request.arrival,
            ),
        )
    except LoftTitleFetchError as exc:
        code = _title_fetch_failure_code(exc.__cause__)
        if code is not None:
            logger.info("Refused to create loft ref (%s): %s", code, request.url)
            raise HTTPException(status_code=422, detail=code)
        logger.exception("Failed to create loft ref: %s", request.url)
        raise HTTPException(status_code=500, detail="failed")
    except Exception:
        logger.exception("Failed to create loft ref: %s", request.url)
        raise HTTPException(status_code=500, detail="failed")

    if request.arrival is not None:
        await inbox_service.notify(request.drive)

    await loft_manager.enqueue_fetch(
        file_id, request.url, request.drive, request.stt_mode
    )

    return LoftCreateResponse(file_id=file_id, filename=filename)


def _require_active_file_in_drive(db, file_id: str, scoped_drive: str) -> None:
    """404 unless ``file_id`` is an active file on the scoped drive.

    ``loft_metadata`` has no drive column, so the core ``File`` row is the
    only thing that ties a metadata row to a drive.
    """
    from app.models import File, active_file_filter

    found = (
        db.query(File.id)
        .filter(
            File.id == file_id,
            File.drive == scoped_drive,
            active_file_filter(),
        )
        .first()
    )
    if not found:
        raise HTTPException(status_code=404, detail="File not found")


@router.get("/link/{file_id}/metadata", response_model=LoftMetadataResponse)
async def get_loft_metadata(
    file_id: str,
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> LoftMetadataResponse:
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    db = SessionLocal()
    try:
        _require_active_file_in_drive(db, file_id, scoped)
        row = db.execute(
            text("SELECT * FROM loft_metadata WHERE file_id = :file_id"),
            {"file_id": file_id},
        ).mappings().first()
        if not row:
            raise HTTPException(status_code=404, detail="Metadata not found")
        return LoftMetadataResponse(**row)
    finally:
        db.close()


def _loft_url_from_file(
    drive: str, file_path: str, mime_type: str | None
) -> str | None:
    """The ``url`` in a stored ``.loft`` body, or None when it is unusable."""
    if mime_type != _LOFT_MIME:
        return None
    try:
        body = json.loads(
            _resolve_drive_file_path(drive, file_path).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    url = body.get("url") if isinstance(body, dict) else None
    return url if isinstance(url, str) and url.strip() else None


@router.post("/link/{file_id}/refresh")
async def refresh_loft(
    file_id: str,
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> dict:
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    db = SessionLocal()
    try:
        _require_active_file_in_drive(db, file_id, scoped)
        mime_type = db.execute(
            text("SELECT mime_type FROM files WHERE id = :file_id"),
            {"file_id": file_id},
        ).scalar_one()
        if mime_type != _LOFT_MIME:
            raise HTTPException(status_code=404, detail="File not found")
        row = db.execute(
            text("SELECT url FROM loft_metadata WHERE file_id = :file_id"),
            {"file_id": file_id},
        ).mappings().first()
        if row:
            url = row["url"]
        else:
            from app.models import File

            file_record = db.query(File).filter(File.id == file_id).first()
            url = (
                _loft_url_from_file(
                    file_record.drive,
                    file_record.file_path,
                    file_record.mime_type,
                )
                if file_record
                else None
            )
            if url is None:
                raise HTTPException(status_code=404, detail="Metadata not found")
    finally:
        db.close()

    await loft_manager.enqueue_fetch(file_id, url, scoped)
    return {"status": "queued"}


@router.post("/link/{file_id}/stt")
async def generate_loft_stt(
    file_id: str,
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> dict:
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    try:
        status = await loft_manager.enqueue_stt(file_id, scoped)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File not found")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": status}


@router.get("/files/{file_id}/stream")
async def stream_loft_x(
    file_id: str,
    request: Request,
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> StreamingResponse:
    return await x_stream.relay(file_id, request, unlocked_groups)


# ---- Subscriptions (Phase 2 Commit 4) -----------------------------


@router.post(
    "/subscriptions/resolve", response_model=SubscriptionResolveResponse
)
async def resolve_subscription_url(
    request: SubscriptionResolveRequest,
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> SubscriptionResolveResponse:
    """Classify a pasted URL without persisting anything.

    Frontend uses this to decide whether to show the single-import flow
    (kind=video / kind=unknown → existing /link path) or the
    subscription creation flow (kind=channel / kind=playlist → backfill
    picker etc.). Pure parsing, no DB / network — but still drive-scoped
    because the frontend only ever calls this from
    /drive/{name}/addons/media_import and we want to match the
    access-control posture of the create/list routes the caller will
    fire next.
    """
    _scoped_drive(x_lit_drive, unlocked_groups)
    url = request.url.strip()
    if not url:
        return SubscriptionResolveResponse(kind="unknown")
    match = find_subscription_provider_by_url(url)
    if match is None:
        return SubscriptionResolveResponse(kind="unknown")
    provider, ref = match
    return SubscriptionResolveResponse(
        kind=ref.kind, provider=provider.name, ref=ref.ref
    )





def _row_to_subscription_response(
    row: dict, *, running: bool = False
) -> SubscriptionResponse:
    return SubscriptionResponse(
        id=row["id"],
        provider=row["provider"],
        source_kind=row["source_kind"],
        source_ref=row["source_ref"],
        drive=row["drive"],
        folder_path=row["folder_path"],
        title=row.get("title"),
        is_enabled=bool(row["is_enabled"]),
        cooldown_minutes=row["cooldown_minutes"],
        include_no_transcript=bool(row["include_no_transcript"]),
        last_synced_at=row.get("last_synced_at"),
        cooldown_until=row.get("cooldown_until"),
        created_at=row["created_at"],
        running=running,
        avatar_url=row.get("avatar_url"),
        display_title=row.get("display_title"),
        display_mode=row.get("display_mode") or "library",
    )


def _validate_folder_path(folder_path: str, drive: str) -> None:
    """Reject folder_path values that escape the drive root.

    Mirrors the check in ``manager._allocate_loft_path`` but at the
    HTTP boundary so a malicious PATCH cannot persist a poisoned path
    that the next sync would then trust. Empty string is the drive
    root, which is always valid.
    """
    from pathlib import Path

    if folder_path == "":
        return
    drive_path = config.get_drive_path(drive)
    drive_root = drive_path.resolve()
    target = resolve_on_disk(drive_path, folder_path).resolve()
    if not (target == drive_root or target.is_relative_to(drive_root)):
        raise HTTPException(
            status_code=400,
            detail="folder_path escapes drive root",
        )


def _load_subscription_row(subscription_id: int) -> dict | None:
    db = SessionLocal()
    try:
        row = db.execute(
            text("SELECT * FROM subscriptions WHERE id = :id"),
            {"id": subscription_id},
        ).mappings().first()
    finally:
        db.close()
    return dict(row) if row else None


@router.post(
    "/subscriptions", response_model=SubscriptionResponse
)
async def create_subscription(
    request: SubscriptionCreateRequest,
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> SubscriptionResponse:
    if not request.url.strip():
        raise HTTPException(status_code=422, detail="URL is required")
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    _require_body_drive_matches(scoped, request.drive)

    loop = asyncio.get_running_loop()
    try:
        sub_id = await loop.run_in_executor(
            None,
            lambda: subscription_manager.create(
                url=request.url,
                drive=request.drive,
                folder_path=request.folder_path,
                cooldown_minutes=request.cooldown_minutes,
                include_no_transcript=request.include_no_transcript,
                display_mode=request.display_mode,
            ),
        )
    except ValueError as exc:
        # URL not recognized / points at a single video.
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception:
        logger.exception("Failed to create subscription: %s", request.url)
        raise HTTPException(
            status_code=500, detail="Failed to create subscription"
        )

    row = _load_subscription_row(sub_id)
    assert row is not None
    running = sub_id in subscription_worker.running_ids
    return _row_to_subscription_response(row, running=running)


@router.get(
    "/subscriptions", response_model=list[SubscriptionResponse]
)
async def list_subscriptions(
    drive: str = Query(..., description="Drive name (required)"),
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> list[SubscriptionResponse]:
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    if drive != scoped:
        raise HTTPException(
            status_code=400,
            detail="drive query does not match X-Lit-Drive scope",
        )
    db = SessionLocal()
    try:
        rows = db.execute(
            text(
                "SELECT * FROM subscriptions WHERE drive = :drive "
                "ORDER BY created_at DESC"
            ),
            {"drive": drive},
        ).mappings().all()
    finally:
        db.close()
    running = subscription_worker.running_ids
    return [
        _row_to_subscription_response(dict(r), running=r["id"] in running)
        for r in rows
    ]


def _load_owned_subscription(
    subscription_id: int,
    scoped_drive: str,
    unlocked_groups: list[str],
) -> dict:
    """Load a subscription row or 404 if absent / inaccessible.

    Centralizes the per-id auth check so every subscription endpoint
    enforces the same drive-boundary rule. Always returns 404 (never
    403) — per design-decisions.md, locked drives must hide existence.
    Subscriptions on a drive other than the scoped one are 404'd too:
    the URL the caller is on is the boundary, not their wider access.
    """
    row = _load_subscription_row(subscription_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Subscription not found")
    if row["drive"] != scoped_drive:
        raise HTTPException(status_code=404, detail="Subscription not found")
    check_drive_access(row["drive"], unlocked_groups)
    return row


@router.get(
    "/subscriptions/summary", response_model=SubscriptionSummaryResponse
)
async def subscriptions_summary(
    drive: str = Query(..., description="Drive name (required)"),
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> SubscriptionSummaryResponse:
    """Aggregate health for the dashboard header strip.

    Counts come from the DB; ``syncing`` is overlaid from
    ``SubscriptionWorker.running_ids`` because the worker queue is
    in-memory and a state column is intentionally not persisted
    (hako z6wc1bI3g_WQ9_jS0xi69).
    """
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    if drive != scoped:
        raise HTTPException(
            status_code=400,
            detail="drive query does not match X-Lit-Drive scope",
        )
    snap = subdb.summary_for_drive(drive)
    running = subscription_worker.running_ids
    # Restrict the running set to subscriptions on this drive — the
    # worker tracks ids globally, but the summary speaks for one drive.
    db = SessionLocal()
    try:
        rows = db.execute(
            text(
                "SELECT id FROM subscriptions WHERE drive = :drive"
            ),
            {"drive": drive},
        ).fetchall()
    finally:
        db.close()
    drive_subs = {r[0] for r in rows}
    syncing_count = sum(1 for sid in running if sid in drive_subs)

    attention = len(snap["attention_subscription_ids"])
    healthy = max(0, snap["total"] - snap["paused"] - attention)
    return SubscriptionSummaryResponse(
        total=snap["total"],
        paused=snap["paused"],
        syncing=syncing_count,
        healthy=healthy,
        attention=attention,
        imported_count=snap["imported_count"],
        failed_count=snap["failed_count"],
    )


@router.patch(
    "/subscriptions/{subscription_id}", response_model=SubscriptionResponse
)
async def patch_subscription(
    subscription_id: int,
    patch: SubscriptionPatchRequest,
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> SubscriptionResponse:
    """Update subscription settings (Pause / cooldown / folder / etc.).

    cooldown_minutes change clears ``cooldown_until`` so the cron loop
    re-evaluates eligibility against the new schedule on the next sweep
    (rather than waiting out a backoff that no longer reflects user
    intent). is_enabled / include_no_transcript / display_title /
    folder_path / display_mode edits leave cooldown_until alone.

    ``display_mode`` is presentation only: it decides which video app
    shelf the subscription's videos appear in and nothing else. No
    re-import, no reindex, no file move — the .loft files and their index
    records are untouched (spec
    ``2026-08-10-media-import-watch-surface.md`` §3.2).
    """
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    sub = _load_owned_subscription(
        subscription_id, scoped, unlocked_groups
    )

    folder = patch.folder_path
    if folder is not None:
        try:
            _validate_folder_path(folder, sub["drive"])
        except HTTPException:
            raise

    if patch.cooldown_minutes is not None and patch.cooldown_minutes < 1:
        raise HTTPException(
            status_code=422,
            detail="cooldown_minutes must be >= 1",
        )

    subdb.update_settings(
        subscription_id,
        is_enabled=patch.is_enabled,
        cooldown_minutes=patch.cooldown_minutes,
        include_no_transcript=patch.include_no_transcript,
        folder_path=folder,
        display_title=patch.display_title,
        display_mode=patch.display_mode,
        clear_cooldown_until=patch.cooldown_minutes is not None,
    )

    row = _load_subscription_row(subscription_id)
    assert row is not None
    running = subscription_id in subscription_worker.running_ids
    return _row_to_subscription_response(row, running=running)


@router.get("/subscriptions/{subscription_id}/avatar")
async def get_subscription_avatar(
    subscription_id: int,
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> FileResponse:
    """Serve the cached avatar JPEG for a subscription.

    The file is downloaded by ``_save_subscription_avatar`` at
    create / refresh time and stored under
    ``data/media_import_avatars/<sub_id>.jpg``. 404 when missing so
    the UI falls back to a generic avatar — this is the same
    "absence reads as None" semantic the rest of the addon uses.
    """
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    _load_owned_subscription(subscription_id, scoped, unlocked_groups)
    path = subscription_avatar_path(subscription_id)
    if not path.exists():
        raise HTTPException(status_code=404, detail="Avatar not available")
    return FileResponse(path, media_type="image/jpeg")


@router.post(
    "/subscriptions/{subscription_id}/refresh-metadata",
    response_model=SubscriptionRefreshMetadataResponse,
)
async def refresh_subscription_metadata(
    subscription_id: int,
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> SubscriptionRefreshMetadataResponse:
    """Force a re-fetch of avatar / display_title via the provider.

    Goes through the SubscriptionManager which handles the avatar
    download via the shared helper (contract drift defense from hako
    ``IpF19kUI3OKoY_ps7iKg1``). yt-dlp can take a few seconds; the
    handler awaits it on the executor so the HTTP response carries
    the updated metadata back to the caller in one round trip.
    """
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    _load_owned_subscription(subscription_id, scoped, unlocked_groups)

    loop = asyncio.get_running_loop()
    try:
        updated = await loop.run_in_executor(
            None,
            subscription_manager.refresh_source_metadata,
            subscription_id,
        )
    except Exception:
        logger.exception(
            "Failed to refresh source metadata for subscription=%s",
            subscription_id,
        )
        raise HTTPException(
            status_code=500, detail="Failed to refresh metadata"
        )

    row = _load_subscription_row(subscription_id)
    assert row is not None
    return SubscriptionRefreshMetadataResponse(
        updated=updated,
        avatar_url=row.get("avatar_url"),
        display_title=row.get("display_title"),
    )


@router.delete("/subscriptions/{subscription_id}")
async def delete_subscription(
    subscription_id: int,
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> dict:
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    _load_owned_subscription(subscription_id, scoped, unlocked_groups)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(
        None, subscription_manager.delete, subscription_id
    )
    return {"status": "deleted"}


@router.post(
    "/subscriptions/{subscription_id}/sync",
    response_model=SubscriptionEnqueueResponse,
)
async def sync_subscription(
    subscription_id: int,
    backfill: int | None = Query(
        None, ge=1, description="Limit upstream items considered (default: all)"
    ),
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> SubscriptionEnqueueResponse:
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    _load_owned_subscription(subscription_id, scoped, unlocked_groups)
    queued = await subscription_worker.enqueue_sync(
        subscription_id, kind="manual", backfill=backfill
    )
    return SubscriptionEnqueueResponse(
        status="queued" if queued else "already_queued"
    )


@router.post(
    "/subscriptions/{subscription_id}/backfill",
    response_model=SubscriptionEnqueueResponse,
)
async def backfill_subscription(
    subscription_id: int,
    request: SubscriptionBackfillRequest,
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> SubscriptionEnqueueResponse:
    """Fetch ``request.count`` more historical items for a subscription.

    Computes ``limit = n_seen + count`` so that ``_sync_diff`` skips
    already-known items and imports up to ``count`` new older ones.
    Uses ``kind="manual"`` so cron backoff state is not disturbed.
    """
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    _load_owned_subscription(subscription_id, scoped, unlocked_groups)
    n_seen = subdb.count_seen_item_ids(subscription_id)
    queued = await subscription_worker.enqueue_sync(
        subscription_id,
        kind="manual",
        backfill=n_seen + request.count,
    )
    return SubscriptionEnqueueResponse(
        status="queued" if queued else "already_queued"
    )


@router.get(
    "/subscriptions/{subscription_id}/videos",
    response_model=list[SubscriptionVideoResponse],
)
async def list_subscription_videos(
    subscription_id: int,
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> list[SubscriptionVideoResponse]:
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    _load_owned_subscription(subscription_id, scoped, unlocked_groups)
    db = SessionLocal()
    try:
        rows = db.execute(
            text(
                "SELECT sv.subscription_id, sv.item_id, sv.status, "
                " sv.error_kind, sv.file_id, sv.first_seen_at, "
                " sv.last_attempted_at, sv.title AS stored_title, "
                " s.provider AS provider, "
                " f.filename AS filename, "
                " f.thumbnail_path AS thumbnail_path, "
                " m.channel AS channel, "
                " m.published_at AS published_at "
                "FROM subscription_videos sv "
                "LEFT JOIN subscriptions s ON s.id = sv.subscription_id "
                "LEFT JOIN files f "
                "  ON f.id = sv.file_id "
                "  AND f.deleted_at IS NULL "
                "  AND f.missing_since IS NULL "
                "LEFT JOIN loft_metadata m "
                "  ON m.provider = s.provider "
                "  AND m.provider_item_id = sv.item_id "
                "WHERE sv.subscription_id = :sid "
                "ORDER BY sv.first_seen_at DESC"
            ),
            {"sid": subscription_id},
        ).mappings().all()
    finally:
        db.close()
    provider = (
        get_subscription_provider(rows[0]["provider"]) if rows else None
    )
    return [
        SubscriptionVideoResponse(
            subscription_id=r["subscription_id"],
            item_id=r["item_id"],
            status=r["status"],
            error_kind=r["error_kind"],
            file_id=r["file_id"],
            first_seen_at=r["first_seen_at"],
            last_attempted_at=r["last_attempted_at"],
            title=(
                _title_from_filename(r.get("filename")) or r["stored_title"]
            ),
            source_url=(
                provider.item_url(r["item_id"]) if provider else None
            ),
            thumbnail_path=r.get("thumbnail_path"),
            channel=r.get("channel"),
            published_at=r.get("published_at"),
        )
        for r in rows
    ]


def _title_from_filename(filename: str | None) -> str | None:
    """The filename without its last extension, for display.

    .loft files use ``<sanitized_title>.loft`` as canonical naming
    (see service.py allocator). The bare title is more readable than
    the raw filename in the UI item list.
    """
    if not filename:
        return None
    return filename.rsplit(".", 1)[0]


@router.post(
    "/subscriptions/{subscription_id}/videos/{item_id}/retry",
    response_model=SubscriptionEnqueueResponse,
)
async def retry_subscription_video(
    subscription_id: int,
    item_id: str,
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> SubscriptionEnqueueResponse:
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    _load_owned_subscription(subscription_id, scoped, unlocked_groups)
    # Eager existence check: the worker's _sync_blocking would also raise
    # SubscriptionNotFound for an unknown item, but by then the route has
    # already returned 200 and the frontend has no per-click failure
    # signal. Cheap query that preserves the synchronous 404 contract.
    db = SessionLocal()
    try:
        row = db.execute(
            text(
                "SELECT status, error_kind FROM subscription_videos "
                "WHERE subscription_id = :sid AND item_id = :iid"
            ),
            {"sid": subscription_id, "iid": item_id},
        ).first()
    finally:
        db.close()
    if not row:
        raise HTTPException(status_code=404, detail="video not found")
    if row[0] == "imported" or row[1] == ERROR_DISMISSED:
        raise HTTPException(status_code=409, detail="video is not retryable")
    queued = await subscription_worker.enqueue_sync(
        subscription_id, kind="retry", item_id=item_id
    )
    return SubscriptionEnqueueResponse(
        status="queued" if queued else "already_queued"
    )


# ---- Phase C-2: Activity feed + path-conflict resolution -----------


@router.get("/activity", response_model=list[ActivityEntry])
async def list_activity(
    drive: str = Query(..., description="Drive name (required)"),
    limit: int = Query(50, ge=1, le=200),
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> list[ActivityEntry]:
    """Unified import-activity feed for the dashboard's bottom section.

    One JOIN, drive-scoped, missing/trash files excluded — see
    ``subdb.list_activity`` for the SQL. ``source`` is derived from
    the LEFT JOIN to subscription_videos: if the row is present, the
    file came in via a subscription, otherwise via the single /link
    flow.
    """
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    if drive != scoped:
        raise HTTPException(
            status_code=400,
            detail="drive query does not match X-Lit-Drive scope",
        )
    rows = subdb.list_activity(drive, limit)
    out: list[ActivityEntry] = []
    for r in rows:
        sub_id = r.get("subscription_id")
        title = (
            r.get("subscription_display_title")
            or r.get("subscription_source_ref")
            if sub_id is not None
            else None
        )
        out.append(
            ActivityEntry(
                file_id=r["file_id"],
                filename=r["filename"],
                thumbnail_path=r.get("thumbnail_path"),
                channel=r.get("channel"),
                published_at=r.get("published_at"),
                created_at=str(r["created_at"]),
                source="subscription" if sub_id is not None else "single",
                subscription_id=sub_id,
                subscription_title=title,
            )
        )
    return out


# ---- Watch surface -------------------------------------------------


def _parse_after(after: str) -> tuple[str, str, str]:
    """Decode an ``after`` cursor into its three sort keys.

    Anything that is not base64url of a JSON array of three strings is a
    malformed cursor, which is the caller's error (422) rather than an
    empty page.
    """
    try:
        padded = after + "=" * (-len(after) % 4)
        value = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise HTTPException(
            status_code=422, detail="Invalid after cursor"
        ) from None
    if not (
        isinstance(value, list)
        and len(value) == 3
        and all(isinstance(part, str) for part in value)
    ):
        raise HTTPException(status_code=422, detail="Invalid after cursor")
    return value[0], value[1], value[2]


def _to_watch_item(row: dict) -> WatchItem:
    return WatchItem(
        file_id=row["file_id"],
        filename=row["filename"],
        title=row.get("title") or _title_from_filename(row.get("filename")),
        thumbnail_path=row.get("thumbnail_path"),
        channel=row.get("channel"),
        published_at=row.get("published_at"),
        created_at=str(row["created_at"]),
        duration=row.get("duration"),
        url=row["url"],
        subscription_id=row.get("subscription_id"),
        subscription_title=row.get("subscription_title"),
        cursor=row["cursor"],
    )


@router.get("/watch", response_model=list[WatchItem])
async def list_watch(
    lane: WatchLane = Query(..., description="regular | feed"),
    drive: str = Query(..., description="Drive name (required)"),
    limit: int = Query(24, ge=1, le=100),
    offset: int = Query(0, ge=0),
    after: str | None = Query(None, description="Cursor of the last row read"),
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> list[WatchItem]:
    """One bounded page of one lane.

    A read projection over existing rows: .loft files and the
    subscription relationships that produced them. Nothing here writes,
    and no total is returned: a lane is a lens over the library, not an
    inbox with a backlog figure.

    ``after`` positions the read behind an already-read row and does not
    combine with ``offset``, which would skip an arbitrary number of
    rows inside an already-positioned page.
    """
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    if drive != scoped:
        raise HTTPException(
            status_code=400,
            detail="drive query does not match X-Lit-Drive scope",
        )

    cursor = _parse_after(after) if after is not None else None
    if cursor is not None and offset != 0:
        raise HTTPException(
            status_code=422,
            detail="after cannot be combined with offset",
        )

    rows = subdb.list_watch_lane(
        drive,
        lane,
        limit=limit,
        offset=offset,
        after=cursor,
        # `regular` is bounded per source; `feed` is the chronological
        # lane and stays uncapped (spec 2026-08-19-watch-lane-bounds §2).
        per_source_limit=(
            subdb.REGULAR_PER_SOURCE if lane == "regular" else None
        ),
    )
    return [_to_watch_item(row) for row in rows]


# ---- Channel view --------------------------------------------------


@router.get("/channel-videos", response_model=ChannelVideosResponse)
async def list_channel_videos(
    provider: str | None = Query(None, description="Provider name"),
    channel: str | None = Query(None, description="Channel name"),
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> ChannelVideosResponse:
    """One channel's active .loft files in the scoped drive, newest first.

    Both parameters are declared optional so a locked or unknown drive
    answers 404 before a missing parameter can answer 422: the drive
    check must not depend on the other arguments.
    """
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    if provider is None or not provider.strip():
        raise HTTPException(status_code=422, detail="provider is required")
    if channel is None or not channel.strip():
        raise HTTPException(status_code=422, detail="channel is required")

    rows = subdb.list_channel_videos(scoped, provider, channel)
    return ChannelVideosResponse(
        items=[ChannelVideoItem(**row) for row in rows]
    )


@router.post(
    "/subscriptions/{subscription_id}/videos/{item_id}/resolve-conflict",
    response_model=ResolveConflictResponse,
)
async def resolve_video_conflict(
    subscription_id: int,
    item_id: str,
    request: ResolveConflictRequest,
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> ResolveConflictResponse:
    """User-issued resolution for a path_conflict row.

    Three actions: ``skip`` marks the row dismissed (retry button
    suppressed); ``rename`` and ``overwrite`` clear the error and
    re-enqueue the item. Today the manager's ``_allocate_loft_path``
    auto-renames so both retry actions converge on the same outcome
    — the distinction is preserved for forward compatibility with a
    future strict-collision mode.
    """
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    _load_owned_subscription(subscription_id, scoped, unlocked_groups)

    if request.action == "skip":
        ok = subdb.mark_video_dismissed(subscription_id, item_id)
        if not ok:
            raise HTTPException(status_code=404, detail="video not found")
        return ResolveConflictResponse(status="dismissed")

    # rename / overwrite both clear error_kind and re-queue.
    ok = subdb.reset_video_for_retry(subscription_id, item_id)
    if not ok:
        raise HTTPException(status_code=404, detail="video not found")
    await subscription_worker.enqueue_sync(
        subscription_id, kind="retry", item_id=item_id
    )
    return ResolveConflictResponse(status="requeued")


@router.post(
    "/subscriptions/{subscription_id}/videos/{item_id}/dismiss",
    response_model=ResolveConflictResponse,
)
async def dismiss_video(
    subscription_id: int,
    item_id: str,
    x_lit_drive: str | None = Header(default=None, alias="X-Lit-Drive"),
    unlocked_groups: list[str] = Depends(get_unlocked_groups),
) -> ResolveConflictResponse:
    """Mark a failed video as dismissed so it no longer appears in the
    attention list. Use when the video has been removed upstream or the
    failure is not worth retrying."""
    scoped = _scoped_drive(x_lit_drive, unlocked_groups)
    _load_owned_subscription(subscription_id, scoped, unlocked_groups)

    ok = subdb.mark_video_dismissed(subscription_id, item_id)
    if not ok:
        raise HTTPException(status_code=404, detail="video not found")
    return ResolveConflictResponse(status="dismissed")
