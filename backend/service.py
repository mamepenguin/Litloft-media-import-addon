"""Media Import service: URL → .loft generation, metadata + caption fetching.

Owns the ``loft_metadata`` table (idempotent CREATE on startup; legacy
``hvlink_metadata`` rename preserved for installs that predate the rename).
The table physically lives in core's SQLite DB because its FK references
``files(id)``; physical separation is deferred (Phase 2 will revisit if
the addon adds its own subscription / import_jobs tables).
"""
import asyncio
import json
import logging
import os
import re
import tempfile
import unicodedata
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import app.config as config
from app.database import SessionLocal
from app.models import File
from app.schemas import ArrivalRequest
from app.services.atomic_write import generating_file
from app.services.chapters import normalise_chapters, replace_chapters
from app.services.diskpath import AmbiguousPath, name_taken, resolve_on_disk
from app.services.hash import compute_file_hash
from app.services.inbox import record_arrival
from app.services.provider_registry import detect_provider
from app.services.scanner import register_single_file
from app.services.sidecar_match import match_siblings
from app.services.thumbnail import remove_thumbnail_quietly, thumbnail_slot_rel
from sqlalchemy import text

from app.services import event_hooks

from .schemas import LoftFetchItem, SttMode

logger = logging.getLogger(__name__)

_LOFT_MIME = "application/vnd.litloft.loft+json"
_STT_TEMP_SUFFIX = ".stt_temp.m4a"
_STT_TEMP_MAX_AGE = timedelta(hours=24)

# yt-dlp enables only Deno on its own; the image installs Node instead.
JS_RUNTIME_OPTIONS = {"js_runtimes": {"node": {}}}


def _sanitize_filename(title: str) -> str:
    """Remove characters that are invalid in filenames.

    Titles may arrive in NFD while the core stores NFC paths, so the name is
    normalized before the cut, and a cut never leaves a mark NFC could not
    compose without its base at the end.
    """
    title = unicodedata.normalize("NFC", title)
    title = re.sub(r'[<>:"/\\|?*]', "_", title)
    title = title.strip(". ")
    # Linux file systems cap a name at 255 bytes, not characters; 200 leaves
    # room for " (n)" and the longest sidecar suffix, ".stt_temp.<ext>.part".
    if len(title) > 200 or len(title.encode()) > 200:
        title = title[:200].encode()[:200].decode("utf-8", "ignore")
        while title and unicodedata.combining(title[-1]):
            title = title[:-1]
    return title if title else "untitled"


def _siblings(parent: Path, stem_name: str, rest_pattern: str) -> list[Path]:
    """Files beside ``stem_name``; a folder that cannot be listed holds none."""
    try:
        return match_siblings(parent, stem_name, rest_pattern)
    except OSError:
        return []


def _same_name(a: str, b: str) -> bool:
    return unicodedata.normalize("NFC", a) == unicodedata.normalize("NFC", b)


def _extract_title_sync(url: str) -> str:
    """Synchronously extract video title via yt-dlp (no download)."""
    import yt_dlp

    with yt_dlp.YoutubeDL(
        {"quiet": True, "no_warnings": True, **JS_RUNTIME_OPTIONS}
    ) as ydl:
        info = ydl.extract_info(url, download=False)
        if info and info.get("title"):
            return info["title"]
    return url.split("/")[-1]


# YouTube canonical thumbnail variants in descending quality. The picker
# below prefers ids matching this list before falling back to area-sorted
# anonymous frames.
_CANONICAL_THUMBNAIL_IDS: tuple[str, ...] = (
    "maxresdefault",
    "sddefault",
    "hqdefault",
    "mqdefault",
    "default",
)

# Localized-id suffix: ``_en``, ``_en-US``, ``_pt-BR`` etc. yt-dlp tags
# YouTube's auto-translated title overlay variants this way and the
# matching ``/vi_lc/`` URL 404s for most videos.
_LOCALIZED_THUMBNAIL_ID = re.compile(r"_[a-z]{2}(?:-[A-Za-z]{2,3})?$", re.IGNORECASE)

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _is_localized_thumbnail(thumb: dict) -> bool:
    url = thumb.get("url")
    if isinstance(url, str) and "/vi_lc/" in url:
        return True
    tid = thumb.get("id")
    return bool(isinstance(tid, str) and _LOCALIZED_THUMBNAIL_ID.search(tid))


def _pick_video_thumbnail_url(info: dict) -> str | None:
    """Return a downloadable thumbnail URL from yt-dlp ``info``.

    yt-dlp's ``info["thumbnail"]`` sometimes points at YouTube's
    ``/vi_lc/<id>/maxresdefault_en-US.jpg`` variant — a localized-captions
    overlay that 404s on videos without translated titles. Walk
    ``info["thumbnails"]`` first so a canonical variant wins, and fall
    back to the top-level ``thumbnail`` only when it is not the broken
    ``vi_lc`` form.
    """
    thumbnails = info.get("thumbnails") or []
    candidates = [
        t for t in thumbnails
        if isinstance(t, dict)
        and isinstance(t.get("url"), str)
        and not _is_localized_thumbnail(t)
    ]
    if candidates:
        by_id = {t.get("id"): t for t in candidates}
        for preferred in _CANONICAL_THUMBNAIL_IDS:
            t = by_id.get(preferred)
            if t:
                return t["url"]
        candidates.sort(
            key=lambda t: (t.get("width") or 0) * (t.get("height") or 0),
            reverse=True,
        )
        return candidates[0]["url"]
    fallback = info.get("thumbnail")
    if isinstance(fallback, str) and "/vi_lc/" not in fallback:
        return fallback
    return None


def _youtube_thumbnail_fallbacks(video_id: str) -> list[str]:
    """Canonical ``i.ytimg.com/vi/<id>/...`` URLs in quality order.

    Used when the primary URL from yt-dlp 404s. ``maxresdefault`` is
    not guaranteed to exist on every video; ``default.jpg`` always does.
    """
    if not isinstance(video_id, str) or not _VIDEO_ID_RE.match(video_id):
        return []
    return [
        f"https://i.ytimg.com/vi/{video_id}/{name}.jpg"
        for name in _CANONICAL_THUMBNAIL_IDS
    ]


def _caption_track(info: dict) -> str | None:
    language = info.get("language") or "ja"
    base = language.split("-", 1)[0]
    candidates = dict.fromkeys(
        (language, f"{language}-orig", base, f"{base}-orig")
    )
    listed = set((info.get("subtitles") or {}).keys()) - {"live_chat"}
    listed |= set((info.get("automatic_captions") or {}).keys())
    for candidate in candidates:
        if candidate in listed:
            return candidate
    return None


def _fetch_metadata_sync(url: str) -> dict:
    """Synchronously fetch full metadata via yt-dlp (no download)."""
    import yt_dlp

    with yt_dlp.YoutubeDL(
        {"quiet": True, "no_warnings": True, **JS_RUNTIME_OPTIONS}
    ) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            return {}
        caption_track = _caption_track(info)
        return {
            "title": info.get("title"),
            "duration": info.get("duration"),
            "description": info.get("description"),
            "channel": info.get("uploader") or info.get("channel"),
            "published_at": info.get("upload_date"),
            "language": info.get("language"),
            "caption_track": caption_track,
            "thumbnail_url": _pick_video_thumbnail_url(info),
            "has_captions": caption_track is not None,
            # Taken as yt-dlp reports it. It already derives these from
            # the provider's own markers and, where those are absent,
            # from timestamps in the description — a second parser here
            # would drift from that silently. What each entry has to
            # look like to be stored is core's `normalise_chapters`.
            "chapters": info.get("chapters"),
        }


_RATE_LIMIT_MARKERS: tuple[str, ...] = (
    "429",
    "Too Many Requests",
    "rate-limit",
    "Sign in to confirm",
)

_PERMANENT_MARKERS: tuple[str, ...] = (
    "Private video",
    "Video unavailable",
    "This video has been removed",
    "age-restricted",
    "members-only",
    "Premieres in",
    "not available in your country",
)


def _classify_caption_error(message: str | None) -> str | None:
    """Classify a yt-dlp error message into a coarse failure kind.

    Returns ``'rate_limited'`` for transient throttling errors,
    ``'permanent'`` for unrecoverable errors (private/removed/age-gated),
    and ``None`` for unknown / generic / network failures.

    The classification is purely string-based: yt-dlp surfaces upstream
    YouTube messages verbatim and the exception type does not carry
    structured fields we can rely on.
    """
    if not message:
        return None
    # Permanent markers are checked first because an "age-restricted"
    # upstream error also contains "Sign in to confirm" — without this
    # ordering it would misclassify as a rate-limit.
    for marker in _PERMANENT_MARKERS:
        if marker in message:
            return "permanent"
    for marker in _RATE_LIMIT_MARKERS:
        if marker in message:
            return "rate_limited"
    return None


def _metadata_error_is_unavailable(exc: Exception) -> bool:
    # Deferred: the YouTube provider imports this module at module level.
    from .subscription.providers.youtube import _classify_fetch_error
    from .subscription.registry import ItemUnavailable

    return isinstance(_classify_fetch_error(exc), ItemUnavailable)


class LoftTitleFetchError(Exception):
    """``_extract_title_sync`` failed; ``__cause__`` is the exception it raised."""


def _title_fetch_failure_code(exc: Exception) -> str | None:
    """The refusal code for a failed title fetch, or None when unclassified."""
    # Deferred: the YouTube provider imports this module at module level.
    from yt_dlp.utils import DownloadError, UnsupportedError

    from .subscription.providers.youtube import _classify_fetch_error
    from .subscription.registry import ItemUnavailable

    # Unsupported is checked before unavailable: yt-dlp's wrapper message for a
    # page without a video can also carry "Video unavailable".
    error_info = exc.exc_info if isinstance(exc, DownloadError) else None
    if error_info and isinstance(error_info[1], UnsupportedError):
        return "unsupported_url"
    if isinstance(exc, DownloadError) and "No video could be found" in str(exc):
        return "unsupported_url"
    if isinstance(_classify_fetch_error(exc), ItemUnavailable):
        return "unavailable"
    return None


def _mark_caption_error_permanent(file_id: str) -> None:
    db = SessionLocal()
    try:
        db.execute(
            text(
                "UPDATE loft_metadata SET caption_error_kind = 'permanent' "
                "WHERE file_id = :file_id"
            ),
            {"file_id": file_id},
        )
        db.commit()
    finally:
        db.close()


def _download_captions_sync(
    url: str, output_stem: Path, language: str | None = None,
) -> tuple[bool, str | None]:
    """Download captions as VTT file adjacent to the .loft file.

    Returns ``(ok, error_kind)`` where ``error_kind`` is the classified
    failure reason (see :func:`_classify_caption_error`) or ``None``.
    """
    import yt_dlp

    lang = language or "ja"
    vtt_path = output_stem.parent / f"{output_stem.name}.vtt"

    # yt-dlp writes into a directory of its own so that whatever it leaves
    # there is this run's file by construction. Looking for `<title>.*.vtt`
    # beside the loft would also match another video's `<title>.<x>.vtt`.
    if not output_stem.parent.is_dir():
        return False, None

    # Beside the loft, not in /tmp: the move must be a rename on one
    # filesystem, since a cross-device copy can truncate the target or fail
    # after a complete copy. The leading dot keeps the scanner out of it.
    with tempfile.TemporaryDirectory(
        dir=output_stem.parent, prefix=".mi_captions_"
    ) as scratch:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "writeautomaticsub": True,
            "writesubtitles": True,
            "subtitlesformat": "vtt",
            "subtitleslangs": [lang],
            "outtmpl": str(Path(scratch) / "captions.%(ext)s"),
            **JS_RUNTIME_OPTIONS,
        }

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])
        except Exception as exc:
            return False, _classify_caption_error(str(exc))

        produced = sorted(Path(scratch).glob("*.vtt"))
        if not produced:
            return False, None
        os.replace(produced[0], vtt_path)

    _dedup_rolling_vtt(vtt_path)
    return True, None


def _stt_temp_path(output_stem: Path) -> Path:
    return output_stem.parent / f"{output_stem.name}{_STT_TEMP_SUFFIX}"


def _cleanup_stt_temp(output_stem: Path) -> None:
    parent = output_stem.parent
    stem_name = output_stem.name
    for path in _siblings(parent, stem_name, ".stt_temp.*"):
        try:
            if path.is_file():
                path.unlink()
        except FileNotFoundError:
            continue
        except Exception:
                logger.warning("Failed to remove STT temp file: %s", path)


def _resolve_drive_file_path(drive: str, relative_path: str) -> Path:
    drive_path = config.get_drive_path(drive)
    drive_root = drive_path.resolve()
    target = resolve_on_disk(drive_path, relative_path).resolve()
    if not (target == drive_root or target.is_relative_to(drive_root)):
        raise ValueError("File path escapes drive root")
    return target


def _download_stt_audio_sync(url: str, output_stem: Path) -> Path:
    """Download audio-only media for Intelligence STT handoff.

    The final file is an adjacent ``*.stt_temp.m4a``. yt-dlp writes to a
    temporary ``*.part`` target first; only after the download and
    post-processing finish do we atomically move it into the handoff name.
    """
    import yt_dlp

    parent = output_stem.parent
    stem_name = output_stem.name
    final_path = _stt_temp_path(output_stem)
    part_template = parent / f"{stem_name}.stt_temp.%(ext)s.part"

    _cleanup_stt_temp(output_stem)
    parent.mkdir(parents=True, exist_ok=True)

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio/best",
        "outtmpl": str(part_template),
        "keepvideo": False,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "m4a",
            }
        ],
        **JS_RUNTIME_OPTIONS,
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])

        candidates = _siblings(parent, stem_name, ".stt_temp.*.part")
        if not candidates:
            candidates = _siblings(parent, stem_name, ".stt_temp.*")
        candidates = [
            p for p in candidates
            if p.is_file() and not _same_name(p.name, final_path.name)
        ]
        if not candidates:
            raise RuntimeError("yt-dlp did not produce STT audio")

        best = candidates[0]
        best.replace(final_path)
        for extra in candidates[1:]:
            try:
                if extra.exists():
                    extra.unlink()
            except Exception:
                logger.warning("Failed to remove extra STT temp file: %s", extra)
        return final_path
    except Exception:
        _cleanup_stt_temp(output_stem)
        raise


def _should_run_stt(
    stt_mode: SttMode,
    *,
    has_captions: bool,
    captions_downloaded: bool,
) -> bool:
    if stt_mode == "always":
        return True
    if stt_mode == "missing_captions":
        # Only true absence should trigger STT automatically. Transient
        # caption failures and rate limits stay on the caption retry path.
        return not has_captions
    return False


def _cleanup_stale_stt_temp_files() -> int:
    """Remove old STT temp/part files from configured drives."""
    cutoff = datetime.now(UTC) - _STT_TEMP_MAX_AGE
    removed = 0
    db = SessionLocal()
    try:
        rows = db.execute(
            text(
                "SELECT drive, file_path FROM files "
                "WHERE mime_type = :mime"
            ),
            {"mime": _LOFT_MIME},
        ).mappings().all()
    except Exception:
        logger.warning("Failed to load loft refs for STT temp cleanup")
        return 0
    finally:
        db.close()

    for row in rows:
        try:
            loft_path = _resolve_drive_file_path(row["drive"], row["file_path"])
            output_stem = loft_path.with_suffix("")
            candidates = _siblings(output_stem.parent, output_stem.name, ".stt_temp.*")
        except Exception:
            continue
        for path in candidates:
            try:
                if not path.is_file():
                    continue
                mtime = datetime.fromtimestamp(path.stat().st_mtime, UTC)
                if mtime > cutoff:
                    continue
                path.unlink()
                removed += 1
            except FileNotFoundError:
                continue
            except Exception:
                logger.warning("Failed to remove stale STT temp file: %s", path)
    if removed:
        logger.info("Removed %d stale Media Import STT temp file(s)", removed)
    return removed


def _dedup_rolling_vtt(vtt_path: Path) -> None:
    """Remove duplicates from YouTube's rolling-subtitle VTT in place.

    YouTube auto-captions use a scroll style where each cue carries the
    tail of the previous cue, plus snapshot cues of <=10 ms that are pure
    duplicates.  Rewrites the file keeping only new text per cue.
    """
    import re

    content = vtt_path.read_text(encoding="utf-8", errors="replace")
    timestamp_re = re.compile(
        r"(\d{2}:\d{2}:\d{2}\.\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}\.\d{3})"
    )
    tag_re = re.compile(r"<[^>]+>")

    def _parse_ts(ts: str) -> float:
        h, m, rest = ts.split(":")
        s, ms = rest.split(".")
        return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000

    cues: list[dict] = []
    header_lines: list[str] = []
    current_start = ""
    current_end = ""
    current_lines: list[str] = []
    in_cue = False
    in_header = True

    for line in content.splitlines():
        stripped = line.strip()
        m = timestamp_re.match(stripped)
        if m:
            if in_cue and current_lines:
                cues.append({
                    "start": current_start,
                    "end": current_end,
                    "lines": list(current_lines),
                })
            current_start = m.group(1)
            current_end = m.group(2)
            current_lines = []
            in_cue = True
            in_header = False
            continue
        if not stripped:
            if in_cue and current_lines:
                cues.append({
                    "start": current_start,
                    "end": current_end,
                    "lines": list(current_lines),
                })
                current_lines = []
                in_cue = False
            if in_header:
                header_lines.append("")
            continue
        if in_header:
            header_lines.append(stripped)
            continue
        if in_cue:
            cleaned = tag_re.sub("", stripped)
            if cleaned.strip():
                current_lines.append(cleaned.strip())

    if in_cue and current_lines:
        cues.append({
            "start": current_start,
            "end": current_end,
            "lines": list(current_lines),
        })

    if not cues:
        return

    filtered = [
        c for c in cues
        if _parse_ts(c["end"]) - _parse_ts(c["start"]) > 0.015
    ]
    if not filtered:
        return

    deduped: list[dict] = []
    prev_text = ""
    for cue in filtered:
        text = " ".join(cue["lines"])
        if prev_text and text.startswith(prev_text):
            new_text = text[len(prev_text):].strip()
        else:
            prev_lines = prev_text.split(" ") if prev_text else []
            cur_lines = cue["lines"]
            overlap = 0
            for k in range(1, min(len(prev_lines), len(cur_lines)) + 1):
                if prev_lines[-k:] == cur_lines[:k]:
                    overlap = k
            new_lines = cur_lines[overlap:] if overlap else cur_lines
            new_text = " ".join(new_lines).strip()
        if new_text:
            deduped.append({**cue, "lines": [new_text]})
        prev_text = text

    out = list(header_lines)
    out.append("")
    for i, cue in enumerate(deduped, 1):
        out.append(str(i))
        out.append(f"{cue['start']} --> {cue['end']}")
        out.extend(cue["lines"])
        out.append("")

    vtt_path.write_text("\n".join(out), encoding="utf-8")


def _download_thumbnail_sync(thumbnail_url: str, dest: Path) -> bool:
    """Download thumbnail JPEG to the thumbnails directory."""
    from urllib.parse import urlparse

    parsed = urlparse(thumbnail_url)
    if parsed.scheme not in ("http", "https"):
        logger.warning("Rejected non-HTTP thumbnail URL: %s", thumbnail_url)
        return False

    try:
        with generating_file(dest) as temporary:
            urllib.request.urlretrieve(thumbnail_url, str(temporary))
        return True
    except Exception:
        logger.warning("Failed to download thumbnail: %s", thumbnail_url)
        return False


_SUBSCRIPTION_AVATARS_DIR = config.DATA_DIR / "media_import_avatars"


def subscription_avatar_path(subscription_id: int) -> Path:
    """Return the on-disk path for a subscription's avatar JPEG."""
    return _SUBSCRIPTION_AVATARS_DIR / f"{subscription_id}.jpg"


def _save_subscription_avatar(
    subscription_id: int, avatar_url: str | None
) -> bool:
    """Download a subscription's source avatar to the avatars dir.

    Returns True on success. Failures are logged and return False so
    the caller can continue (degraded mode: UI falls back to a generic
    avatar). The remote URL is sanitised for HTTP(S) only — no file://
    or data: URIs from a hostile provider response.
    """
    if not avatar_url:
        return False
    dest = subscription_avatar_path(subscription_id)
    return _download_thumbnail_sync(avatar_url, dest)


def _save_loft_thumbnail(
    file_id: str,
    drive: str,
    folder_path: str,
    filename: str,
    thumbnail_url: str | None,
    fallback_urls: list[str] | None = None,
) -> str | None:
    """Download a .loft's remote thumbnail and update File.thumbnail_path.

    Tries ``thumbnail_url`` first, then each entry in ``fallback_urls``
    in order. Returns the relative thumbnail_path on the first success,
    None when nothing downloads. Failures are logged but not raised — the
    .loft is still usable in degraded mode (placeholder thumb).

    The fallback chain exists because yt-dlp's reported ``thumbnail`` for
    YouTube videos sometimes points at the localized-captions overlay
    URL (``/vi_lc/<id>/maxresdefault_en-US.jpg``) which 404s on videos
    without translated titles. Callers pass canonical ``i.ytimg.com/vi/``
    URLs as fallbacks so the .loft still gets a thumbnail.

    Used by both the /link pipeline (LoftManager._fetch_and_update) and
    the subscription import pipeline (SubscriptionManager._import_one_item)
    so the two paths produce identical thumbnail state per file_id.
    Centralizing this here is the structural defense against the kind of
    contract drift documented in hako rSexxNohzBFCSwvD7oQPI.
    """
    candidates = [u for u in [thumbnail_url, *(fallback_urls or [])] if u]
    if not candidates:
        return None
    thumb_rel = thumbnail_slot_rel(file_id)
    thumb_full = config.THUMBNAILS_DIR / thumb_rel
    for url in candidates:
        if _download_thumbnail_sync(url, thumb_full):
            break
    else:
        return None
    old_rel: str | None = None
    db = SessionLocal()
    try:
        file_record = db.query(File).filter(File.id == file_id).first()
        if file_record is None:
            return None
        old_rel = file_record.thumbnail_path
        file_record.thumbnail_path = thumb_rel
        db.commit()
    finally:
        db.close()
    if old_rel != thumb_rel:
        remove_thumbnail_quietly(old_rel)
    return thumb_rel


def _thumbnail_fallbacks_for_url(url: str, provider: str) -> list[str]:
    """Build a provider-aware fallback chain for ``_save_loft_thumbnail``.

    For YouTube the canonical ``i.ytimg.com/vi/<id>/...`` URLs are stable
    across regions, so resolving the video id from ``url`` lets us recover
    when yt-dlp returned a localized variant (or a since-removed CDN path).
    Other providers currently have no published canonical thumbnail
    pattern; the chain is empty for them.
    """
    if provider != "youtube":
        return []
    from .subscription.registry import (
        REF_KIND_VIDEO,
        find_subscription_provider_by_url,
    )

    match = find_subscription_provider_by_url(url)
    if match is None:
        return []
    _, ref = match
    if ref.kind != REF_KIND_VIDEO:
        return []
    return _youtube_thumbnail_fallbacks(ref.ref)


class LoftManager:
    def __init__(self) -> None:
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._items: dict[str, LoftFetchItem] = {}
        self._stt_queue: asyncio.Queue[str] = asyncio.Queue()
        self._stt_items: dict[str, LoftFetchItem] = {}

    @property
    def pending_items(self) -> list[LoftFetchItem]:
        return [
            item for item in self._items.values()
            if item.status in ("queued", "fetching")
        ]

    async def start_worker(self) -> None:
        await asyncio.to_thread(_cleanup_stale_stt_temp_files)
        asyncio.create_task(self._worker())
        asyncio.create_task(self._stt_worker())
        asyncio.create_task(self._retry_failed_captions())
        asyncio.create_task(self._cleanup_stale_stt_temp_files_periodically())
        logger.info("Loft fetch worker started")

    def create_loft_sync(
        self,
        url: str,
        drive: str,
        folder_path: str,
        *,
        arrival: ArrivalRequest | None = None,
    ) -> tuple[str, str]:
        """Create .loft file and register in DB. Returns (file_id, filename).

        Runs in executor (blocking). Title is fetched synchronously.
        """
        try:
            title = _extract_title_sync(url)
        except Exception as exc:
            raise LoftTitleFetchError(url) from exc
        safe_title = _sanitize_filename(title)
        provider = detect_provider(url)

        drive_path = config.get_drive_path(drive)
        try:
            output_dir = (
                resolve_on_disk(drive_path, folder_path, strict=True)
                if folder_path
                else drive_path
            )
        except AmbiguousPath:
            raise ValueError(f"Ambiguous folder name on disk: {folder_path!r}") from None
        output_dir.mkdir(parents=True, exist_ok=True)

        loft_content = json.dumps(
            {"provider": provider, "url": url},
            ensure_ascii=False,
            indent=2,
        )

        filename = f"{safe_title}.loft"
        file_path = output_dir / filename

        counter = 1
        while name_taken(file_path):
            filename = f"{safe_title} ({counter}).loft"
            file_path = output_dir / filename
            counter += 1

        file_path.write_text(loft_content, encoding="utf-8")

        db = SessionLocal()
        try:
            relative_path = unicodedata.normalize(
                "NFC", str(file_path.relative_to(drive_path))
            )
            existing = (
                db.query(File)
                .filter(File.drive == drive, File.file_path == relative_path)
                .first()
            )
            if existing:
                if existing.deleted_at is not None:
                    existing.deleted_at = None
                if existing.missing_since is not None:
                    existing.missing_since = None
                existing.file_size = file_path.stat().st_size
                existing.file_hash = compute_file_hash(file_path)
                if arrival is not None:
                    record_arrival(
                        db, drive, existing.id, arrival.source, arrival.i18n_key
                    )
                db.commit()
                return existing.id, filename

            file_id = register_single_file(db, drive, file_path)
            if arrival is not None:
                record_arrival(
                    db, drive, file_id, arrival.source, arrival.i18n_key
                )
            db.commit()
            return file_id, filename
        except Exception:
            db.rollback()
            if file_path.exists():
                file_path.unlink()
            raise
        finally:
            db.close()

    async def enqueue_fetch(
        self,
        file_id: str,
        url: str,
        drive: str,
        stt_mode: SttMode = "manual",
    ) -> None:
        """Queue a metadata fetch for a newly created .loft."""
        item = LoftFetchItem(
            file_id=file_id,
            url=url,
            drive=drive,
            status="queued",
            stt_mode=stt_mode,
        )
        self._items[file_id] = item
        await self._queue.put(file_id)

    async def enqueue_stt(self, file_id: str, drive: str) -> str:
        """Queue manual STT generation for an existing .loft."""
        current = self._stt_items.get(file_id)
        if current and current.status in ("queued", "fetching"):
            return "already_queued"

        item = self._load_stt_item(file_id, drive)
        self._stt_items[file_id] = item
        await self._stt_queue.put(file_id)
        return "queued"

    async def _worker(self) -> None:
        while True:
            file_id = await self._queue.get()
            item = self._items.get(file_id)
            if not item or item.status != "queued":
                self._queue.task_done()
                continue
            try:
                item.status = "fetching"
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self._fetch_and_update, item)
                item.status = "completed"
            except Exception:
                logger.exception("Loft fetch failed: %s", item.url)
                item.status = "error"
            finally:
                self._queue.task_done()

    async def _stt_worker(self) -> None:
        while True:
            file_id = await self._stt_queue.get()
            item = self._stt_items.get(file_id)
            if not item or item.status != "queued":
                self._stt_queue.task_done()
                continue
            try:
                item.status = "fetching"
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self._download_stt_and_notify, item)
                item.status = "completed"
            except Exception:
                logger.exception("Loft STT handoff failed: %s", item.url)
                item.status = "error"
            finally:
                self._stt_queue.task_done()

    async def _cleanup_stale_stt_temp_files_periodically(self) -> None:
        while True:
            await asyncio.sleep(6 * 60 * 60)
            await asyncio.to_thread(_cleanup_stale_stt_temp_files)

    def _load_stt_item(self, file_id: str, drive: str) -> LoftFetchItem:
        db = SessionLocal()
        try:
            file_record = (
                db.query(File)
                .filter(
                    File.id == file_id,
                    File.drive == drive,
                    File.deleted_at.is_(None),
                    File.missing_since.is_(None),
                )
                .first()
            )
            if not file_record or file_record.mime_type != _LOFT_MIME:
                raise FileNotFoundError(file_id)

            row = db.execute(
                text("SELECT url FROM loft_metadata WHERE file_id = :file_id"),
                {"file_id": file_id},
            ).mappings().first()
            url = row["url"] if row else None
            if not url:
                loft_path = _resolve_drive_file_path(
                    file_record.drive, file_record.file_path
                )
                body = json.loads(loft_path.read_text(encoding="utf-8"))
                url = body.get("url")
            if not isinstance(url, str) or not url.strip():
                raise ValueError("Loft URL is missing")

            return LoftFetchItem(
                file_id=file_id,
                url=url,
                drive=drive,
                status="queued",
                stt_mode="always",
            )
        finally:
            db.close()

    async def _retry_failed_captions(self) -> None:
        """Retry caption downloads for loft refs that failed previously.

        Runs once at startup after a short delay, then exits.
        """
        await asyncio.sleep(30)

        def _query() -> list:
            db = SessionLocal()
            try:
                return db.execute(
                    text(
                        "SELECT h.file_id, h.url, f.drive "
                        "FROM loft_metadata h "
                        "JOIN files f ON f.id = h.file_id "
                        "WHERE h.has_captions = TRUE "
                        "AND h.captions_downloaded = FALSE "
                        "AND (h.caption_error_kind IS NULL "
                        "     OR h.caption_error_kind != 'permanent') "
                        "AND f.deleted_at IS NULL "
                        "AND f.missing_since IS NULL "
                        "AND f.mime_type = :mime"
                    ),
                    {"mime": _LOFT_MIME},
                ).fetchall()
            finally:
                db.close()

        rows = await asyncio.to_thread(_query)

        if not rows:
            return

        logger.info("Retrying caption download for %d loft ref(s)", len(rows))
        for file_id, url, drive in rows:
            try:
                await self.enqueue_fetch(file_id, url, drive)
                await asyncio.sleep(5)
            except Exception:
                logger.warning("Failed to queue caption retry for %s", file_id)

    def _fetch_and_update(self, item: LoftFetchItem) -> None:
        db = SessionLocal()
        try:
            still_a_loft = (
                db.query(File.id)
                .filter(File.id == item.file_id, File.mime_type == _LOFT_MIME)
                .first()
                is not None
            )
        finally:
            db.close()
        if not still_a_loft:
            logger.info("loft fetch skipped, not a .loft (file %s)", item.file_id)
            return
        try:
            meta = _fetch_metadata_sync(item.url)
        except Exception as exc:
            if _metadata_error_is_unavailable(exc):
                _mark_caption_error_permanent(item.file_id)
            raise
        if not meta:
            return

        db = SessionLocal()
        try:
            file_record = db.query(File).filter(File.id == item.file_id).first()
            if not file_record:
                logger.warning("File not found for loft fetch: %s", item.file_id)
                return
            if file_record.mime_type != _LOFT_MIME:
                logger.info(
                    "loft fetch skipped, not a .loft (file %s)", item.file_id
                )
                return

            if meta.get("duration"):
                file_record.duration = meta["duration"]

            # Written through core's helper, not our own SQL: the
            # curated guard and the empty-result rule are behavioural
            # contracts, and a second implementation of them is how the
            # two producers would start disagreeing about the same file.
            # A refresh of a file whose chapters a person approved
            # therefore leaves them alone.
            replace_chapters(
                db,
                file_record.id,
                normalise_chapters(meta.get("chapters")),
                "extracted",
            )

            db.commit()

            provider = detect_provider(item.url)

            # Thumbnail download runs in its own session via the shared
            # helper so the /link and subscription pipelines stay in
            # lockstep (hako IpF19kUI3OKoY_ps7iKg1).
            _save_loft_thumbnail(
                file_id=file_record.id,
                drive=file_record.drive,
                folder_path=file_record.folder_path,
                filename=file_record.filename,
                thumbnail_url=meta.get("thumbnail_url"),
                fallback_urls=_thumbnail_fallbacks_for_url(item.url, provider),
            )

            now_iso = datetime.now(UTC).isoformat()
            db.execute(
                text(
                    """
                    INSERT INTO loft_metadata
                        (file_id, provider, url, description, channel,
                         published_at, language, has_captions, fetched_at, fetch_error)
                    VALUES (:file_id, :provider, :url, :description, :channel,
                            :published_at, :language, :has_captions, :fetched_at, NULL)
                    ON CONFLICT(file_id) DO UPDATE SET
                        description = :description,
                        channel = :channel,
                        published_at = :published_at,
                        language = :language,
                        has_captions = :has_captions,
                        fetched_at = :fetched_at,
                        fetch_error = NULL
                    """
                ),
                {
                    "file_id": item.file_id,
                    "provider": provider,
                    "url": item.url,
                    "description": (meta.get("description") or "")[:2000],
                    "channel": meta.get("channel"),
                    "published_at": meta.get("published_at"),
                    "language": meta.get("language"),
                    "has_captions": meta.get("has_captions", False),
                    "fetched_at": now_iso,
                },
            )
            db.commit()

            captions_ok = False
            caption_error_kind: str | None = None
            if meta.get("has_captions"):
                try:
                    loft_path = _resolve_drive_file_path(
                        file_record.drive, file_record.file_path
                    )
                    output_stem = loft_path.with_suffix("")
                    captions_ok, caption_error_kind = _download_captions_sync(
                        item.url,
                        output_stem,
                        language=meta.get("caption_track") or meta.get("language"),
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to download captions for %s: %s", item.url, exc
                    )
                    caption_error_kind = _classify_caption_error(str(exc))

            # Reset ``caption_error_kind`` on success so a recovered video
            # (permanent → rate_limited → ok) does not retain stale failure
            # metadata.
            db.execute(
                text(
                    "UPDATE loft_metadata "
                    "SET captions_downloaded = :ok, caption_error_kind = :kind "
                    "WHERE file_id = :fid"
                ),
                {
                    "ok": captions_ok,
                    "kind": None if captions_ok else caption_error_kind,
                    "fid": item.file_id,
                },
            )
            db.commit()

            if captions_ok:
                event_hooks.emit_sync(
                    "scan.complete", {"drive": file_record.drive}
                )

            if _should_run_stt(
                item.stt_mode,
                has_captions=bool(meta.get("has_captions")),
                captions_downloaded=captions_ok,
            ):
                self._download_stt_and_notify(item)

            # Through event_hooks, not straight to the broadcaster. Core
            # derives the browser event (``drive.file_updated``) from the
            # emit, so a direct broadcast is invisible to the file list.
            # The drive is passed explicitly to save core a lookup — we
            # already know it.
            event_hooks.emit_sync(
                "files.updated",
                {"file_ids": [item.file_id]},
                drives=[file_record.drive],
            )

        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _download_stt_and_notify(self, item: LoftFetchItem) -> Path:
        db = SessionLocal()
        output_stem: Path | None = None
        try:
            file_record = (
                db.query(File)
                .filter(
                    File.id == item.file_id,
                    File.drive == item.drive,
                    File.deleted_at.is_(None),
                    File.missing_since.is_(None),
                )
                .first()
            )
            if not file_record or file_record.mime_type != _LOFT_MIME:
                raise FileNotFoundError(item.file_id)

            loft_path = _resolve_drive_file_path(
                file_record.drive, file_record.file_path
            )
            output_stem = loft_path.with_suffix("")
            temp_path = _download_stt_audio_sync(item.url, output_stem)

            # Handoff to Intelligence via the existing scan-complete hook.
            # Its reconcile pass detects the adjacent .stt_temp audio and
            # queues the normal whisper task for this .loft.
            event_hooks.emit_sync("scan.complete", {"drive": file_record.drive})
            event_hooks.emit_sync(
                "files.updated",
                {"file_ids": [item.file_id]},
                drives=[file_record.drive],
            )
            return temp_path
        except Exception:
            if output_stem is not None:
                _cleanup_stt_temp(output_stem)
            raise
        finally:
            db.close()


def _ensure_loft_table() -> None:
    """Create loft_metadata table if it doesn't exist.

    Migrates legacy hvlink_metadata table via RENAME when present so
    existing installs keep their fetched metadata after the .hvlink →
    .loft rename. RENAME is atomic in SQLite; the follow-up CREATE IF
    NOT EXISTS covers the fresh-install case.
    """
    db = SessionLocal()
    try:
        legacy_exists = db.execute(
            text(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name='hvlink_metadata'"
            )
        ).first()
        new_exists = db.execute(
            text(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name='loft_metadata'"
            )
        ).first()
        if legacy_exists and not new_exists:
            db.execute(text("ALTER TABLE hvlink_metadata RENAME TO loft_metadata"))
            db.commit()
            logger.info("Migrated hvlink_metadata → loft_metadata")

        db.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS loft_metadata (
                    file_id TEXT PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                    provider TEXT NOT NULL,
                    provider_item_id TEXT,
                    url TEXT NOT NULL,
                    description TEXT,
                    channel TEXT,
                    published_at TEXT,
                    language TEXT,
                    has_captions BOOLEAN DEFAULT FALSE,
                    captions_downloaded BOOLEAN DEFAULT FALSE,
                    caption_error_kind TEXT,
                    fetched_at TEXT,
                    fetch_error TEXT
                )
                """
            )
        )
        try:
            db.execute(
                text(
                    "ALTER TABLE loft_metadata ADD COLUMN "
                    "captions_downloaded BOOLEAN DEFAULT FALSE"
                )
            )
        except Exception:
            pass
        try:
            db.execute(
                text(
                    "ALTER TABLE loft_metadata ADD COLUMN "
                    "caption_error_kind TEXT"
                )
            )
        except Exception:
            pass
        try:
            db.execute(
                text(
                    "ALTER TABLE loft_metadata ADD COLUMN "
                    "provider_item_id TEXT"
                )
            )
        except Exception:
            pass
        db.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_loft_metadata_dedup "
                "ON loft_metadata(provider, provider_item_id)"
            )
        )
        db.commit()
        logger.info("loft_metadata table ensured")
    finally:
        db.close()


def _backfill_provider_item_ids() -> int:
    """Populate ``provider_item_id`` on rows that pre-date Phase 2.

    Scans rows where the column is NULL, dispatches each ``url`` through
    the SubscriptionProvider registry, and writes the resolved item_id
    when the URL points at a single video. Channel / playlist / unknown
    URLs are intentionally left NULL — they wouldn't have a per-video
    id anyway, and the dedup index treats NULLs as non-matching which
    is the correct behavior.

    Idempotent: rows already filled are skipped via the WHERE clause.
    Returns the number of rows updated, for logging / tests.
    """
    from .subscription.registry import (
        REF_KIND_VIDEO,
        find_subscription_provider_by_url,
    )

    updated = 0
    db = SessionLocal()
    try:
        rows = db.execute(
            text(
                "SELECT file_id, url FROM loft_metadata "
                "WHERE provider_item_id IS NULL"
            )
        ).mappings().all()
        for row in rows:
            match = find_subscription_provider_by_url(row["url"])
            if match is None:
                continue
            _, ref = match
            if ref.kind != REF_KIND_VIDEO:
                # Channel / playlist URLs don't yield a per-video id;
                # the .loft is for a video, so this row's url being
                # non-video is unusual but harmless. Leave NULL.
                continue
            db.execute(
                text(
                    "UPDATE loft_metadata SET provider_item_id = :iid "
                    "WHERE file_id = :fid"
                ),
                {"iid": ref.ref, "fid": row["file_id"]},
            )
            updated += 1
        if updated:
            db.commit()
            logger.info("backfilled provider_item_id on %d rows", updated)
    finally:
        db.close()
    return updated


def _ensure_subscription_tables() -> None:
    """Create ``subscriptions`` and ``subscription_videos`` if missing.

    Phase 2 introduces both tables as a single migration unit. Unlike
    ``_ensure_loft_table`` there is no legacy table to migrate from —
    this is brand-new in Phase 2 — so the body is just two
    ``CREATE TABLE IF NOT EXISTS`` statements. ``status`` and
    ``error_kind`` are deliberately stored as plain TEXT (no CHECK
    constraint) so the SubscriptionManager can extend the vocabulary
    without a follow-up migration; the registry module owns the
    canonical value list.

    Phase 4 adds ``avatar_url`` and ``display_title`` columns, and the
    Watch surface adds ``display_mode``. They are appended via
    ``ALTER TABLE ... ADD COLUMN`` wrapped in try/except so the call
    stays idempotent on installs that already created the table at
    Phase 2 schema.

    ``display_mode`` is plain TEXT with no CHECK constraint, matching
    ``status`` / ``error_kind``: the vocabulary
    (``library`` / ``feed`` / ``regular``) is owned by the application
    layer so it can grow without another migration.

    The ``file_id`` FK uses ``ON DELETE SET NULL`` so a user-deleted
    .loft preserves the subscription_videos row (history of seen items),
    while the ``subscription_id`` FK uses ``ON DELETE CASCADE`` so
    deleting a subscription drops every per-item row in one shot.
    """
    db = SessionLocal()
    try:
        db.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL,
                    source_kind TEXT NOT NULL,
                    source_ref TEXT NOT NULL,
                    drive TEXT NOT NULL,
                    folder_path TEXT NOT NULL DEFAULT '',
                    title TEXT,
                    is_enabled BOOLEAN NOT NULL DEFAULT 1,
                    cooldown_minutes INTEGER NOT NULL DEFAULT 60,
                    include_no_transcript BOOLEAN NOT NULL DEFAULT 0,
                    last_synced_at TEXT,
                    cooldown_until TEXT,
                    created_at TEXT NOT NULL,
                    avatar_url TEXT,
                    display_title TEXT,
                    display_mode TEXT NOT NULL DEFAULT 'library',
                    UNIQUE(provider, source_kind, source_ref, drive, folder_path)
                )
                """
            )
        )
        for column_sql in (
            "ALTER TABLE subscriptions ADD COLUMN avatar_url TEXT",
            "ALTER TABLE subscriptions ADD COLUMN display_title TEXT",
            # The DEFAULT is the whole migration for existing installs:
            # every subscription that predates the Watch surface becomes
            # 'library', so nothing a user already imported suddenly
            # turns into a viewing backlog. Spec
            # 2026-08-10-media-import-watch-surface.md §8.
            "ALTER TABLE subscriptions ADD COLUMN display_mode TEXT "
            "NOT NULL DEFAULT 'library'",
        ):
            try:
                db.execute(text(column_sql))
            except Exception:
                # SQLite raises ``OperationalError: duplicate column``
                # when the column already exists. Idempotency by
                # exception swallow mirrors the pattern in
                # ``_ensure_loft_table``.
                pass
        db.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS subscription_videos (
                    subscription_id INTEGER NOT NULL
                        REFERENCES subscriptions(id) ON DELETE CASCADE,
                    item_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    error_kind TEXT,
                    file_id TEXT REFERENCES files(id) ON DELETE SET NULL,
                    first_seen_at TEXT NOT NULL,
                    last_attempted_at TEXT,
                    fail_count INTEGER NOT NULL DEFAULT 0,
                    title TEXT,
                    published_at TEXT,
                    PRIMARY KEY(subscription_id, item_id)
                )
                """
            )
        )
        db.commit()
        _upgrade_subscription_videos(db.get_bind())
        logger.info("subscription tables ensured")
    finally:
        db.close()


def _upgrade_subscription_videos(engine) -> None:
    """Add the retry and title columns to a table created before them.

    The install that gains ``fail_count`` also moves its legacy
    ``fetch_failed`` / NULL failures to ``retry_pending`` once, so they
    are retried rather than left needing attention. Column and move
    share one transaction on the raw connection: the sqlite3 driver
    opens its implicit transaction only before DML, so an ``ALTER TABLE``
    through the session would commit on its own and survive a failed
    move.
    """
    raw = engine.raw_connection()
    try:
        cur = raw.cursor()
        columns = {
            r[1] for r in cur.execute(
                "PRAGMA table_info(subscription_videos)"
            ).fetchall()
        }
        missing = [
            (name, ddl) for name, ddl in (
                ("fail_count", "fail_count INTEGER NOT NULL DEFAULT 0"),
                ("title", "title TEXT"),
                ("published_at", "published_at TEXT"),
            )
            if name not in columns
        ]
        if not missing:
            return
        try:
            cur.execute("BEGIN")
            for _, ddl in missing:
                cur.execute(f"ALTER TABLE subscription_videos ADD COLUMN {ddl}")
            moved = 0
            if "fail_count" not in columns:
                cur.execute(
                    "UPDATE subscription_videos "
                    "SET error_kind = 'retry_pending', fail_count = 0 "
                    "WHERE status = 'failed' "
                    " AND (error_kind = 'fetch_failed' OR error_kind IS NULL)"
                )
                moved = cur.rowcount
            raw.commit()
        except Exception:
            raw.rollback()
            logger.exception("subscription_videos upgrade rolled back")
            raise
        logger.info(
            "subscription_videos upgraded: added %s, moved %d failed "
            "row(s) to retry_pending",
            ", ".join(name for name, _ in missing), moved,
        )
    finally:
        raw.close()


loft_manager = LoftManager()
