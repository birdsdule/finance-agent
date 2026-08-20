"""Playlist DOM extraction and deterministic video selection."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol, TypedDict
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse

from .. import config
from . import PlaylistVideo, VideoStatus
from .state import AutomationState, VideoRecord

PLAYLIST_TITLE_SELECTOR = (
    'a.ytLockupMetadataViewModelTitle[href*="/watch?v="]'
)
WATCH_LINK_SELECTOR = 'a[href*="/watch?v="]'
MAIN_CONTENT_SELECTOR = "main, ytd-browse"
YOUTUBE_ORIGIN = "https://www.youtube.com"
_VIDEO_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{11}")
_DURATION_ONLY_PATTERN = re.compile(r"\d{1,3}:\d{2}(?::\d{2})?")
_GENERIC_PLAYLIST_TITLES = frozenset(
    {
        "play",
        "play all",
        "random play",
        "shuffle",
        "全部播放",
        "播放全部",
        "随机播放",
    }
)
_PLAYLIST_ENTRY_TITLE_CLASS = "ytlockupmetadataviewmodeltitle"
_NON_ENTRY_CLASS_MARKERS = (
    "content-image",
    "playlist-header",
    "playlist-title",
    "thumbnail",
    "time-status",
    "ytd-playlist-header-renderer",
)


class PlaylistAnchor(TypedDict, total=False):
    href: str
    title: str
    ariaLabel: str
    text: str
    className: str


class PlaylistPage(Protocol):
    def goto(self, url: str, **kwargs: object) -> object: ...

    def wait_for_selector(self, selector: str, **kwargs: object) -> object: ...

    def eval_on_selector_all(
        self,
        selector: str,
        expression: str,
    ) -> object: ...


def parse_youtube_video_id(url: str) -> str | None:
    """Return an ID from a standard YouTube watch URL, otherwise ``None``."""
    if not isinstance(url, str):
        return None
    candidate = url.strip()
    if not candidate:
        return None
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return None

    if parsed.netloc:
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if hostname != "youtube.com" and not hostname.endswith(".youtube.com"):
            return None
        if parsed.scheme and parsed.scheme not in {"http", "https"}:
            return None
    elif parsed.scheme or not candidate.startswith("/"):
        return None

    if parsed.path.rstrip("/") != "/watch":
        return None
    video_ids = parse_qs(parsed.query, keep_blank_values=True).get("v", [])
    if len(video_ids) != 1:
        return None
    video_id = video_ids[0]
    return video_id if _VIDEO_ID_PATTERN.fullmatch(video_id) else None


def parse_playlist_anchors(
    anchors: Iterable[Mapping[str, object]],
    *,
    limit: int,
) -> list[PlaylistVideo]:
    """Normalize and deduplicate watch anchors while preserving playlist order."""
    if limit <= 0:
        raise ValueError("playlist scan limit must be positive")

    entries: list[PlaylistVideo] = []
    positions: dict[str, int] = {}
    for anchor in anchors:
        raw_href = anchor.get("href")
        if not isinstance(raw_href, str):
            continue
        video_id = parse_youtube_video_id(raw_href)
        if video_id is None:
            continue
        title = _playlist_anchor_title(anchor)
        if not _is_playlist_entry_anchor(anchor, raw_href, title):
            continue
        url = _absolute_watch_url(raw_href)
        existing_position = positions.get(video_id)
        if existing_position is not None:
            existing = entries[existing_position]
            if _playlist_title_quality(title) > _playlist_title_quality(existing.title):
                entries[existing_position] = replace(existing, title=title, url=url)
            continue
        positions[video_id] = len(entries)
        entries.append(
            PlaylistVideo(
                video_id=video_id,
                title=title,
                url=url,
                position=len(entries),
            )
        )
    return entries[:limit]


def is_generic_playlist_title(title: object) -> bool:
    """Return whether a playlist label is an empty or generic playback action."""
    if not isinstance(title, str):
        return True
    normalized = " ".join(title.split()).casefold()
    return (
        not normalized
        or normalized in _GENERIC_PLAYLIST_TITLES
        or _DURATION_ONLY_PATTERN.fullmatch(normalized) is not None
    )


def _playlist_anchor_title(anchor: Mapping[str, object]) -> str:
    fallback = ""
    # YouTube's aria-label appends duration ("... 23分钟"); visible title text
    # is the canonical filename/report label for playlist entry anchors.
    for key in ("title", "text", "ariaLabel", "aria-label"):
        raw_title = anchor.get(key)
        title = raw_title.strip() if isinstance(raw_title, str) else ""
        if not title:
            continue
        if not fallback:
            fallback = title
        if not is_generic_playlist_title(title):
            return title
    return fallback


def _playlist_title_quality(title: str) -> int:
    if not title.strip():
        return 0
    return 1 if is_generic_playlist_title(title) else 2


def _is_playlist_entry_anchor(
    anchor: Mapping[str, object],
    href: str,
    title: str,
) -> bool:
    class_name = _anchor_class_name(anchor)
    if any(marker in class_name for marker in _NON_ENTRY_CLASS_MARKERS):
        return False
    if is_generic_playlist_title(title):
        return False
    if _PLAYLIST_ENTRY_TITLE_CLASS in class_name:
        return True
    if _has_explicit_playlist_index(href):
        return True
    return _has_strong_title_metadata(anchor)


def _anchor_class_name(anchor: Mapping[str, object]) -> str:
    raw_class_name = anchor.get("className")
    if not isinstance(raw_class_name, str):
        raw_class_name = anchor.get("class")
    return raw_class_name.casefold() if isinstance(raw_class_name, str) else ""


def _has_explicit_playlist_index(href: str) -> bool:
    try:
        indexes = parse_qs(
            urlparse(href).query,
            keep_blank_values=True,
        ).get("index", [])
    except ValueError:
        return False
    return any(index.isdigit() and int(index) > 0 for index in indexes)


def _has_strong_title_metadata(anchor: Mapping[str, object]) -> bool:
    return any(
        isinstance(value, str) and not is_generic_playlist_title(value)
        for value in (
            anchor.get("title"),
            anchor.get("ariaLabel"),
            anchor.get("aria-label"),
        )
    )


def discover_playlist_videos(
    page: PlaylistPage,
    settings: config.AutomationSettings | None = None,
) -> list[PlaylistVideo]:
    """Open the configured playlist and extract its newest entries."""
    resolved = config.load_automation_settings() if settings is None else settings
    page.goto(
        resolved.playlist_url,
        wait_until="domcontentloaded",
        timeout=resolved.page_wait_seconds * 1000,
    )
    page.wait_for_selector(
        MAIN_CONTENT_SELECTOR,
        state="attached",
        timeout=resolved.selector_wait_seconds * 1000,
    )
    selector = PLAYLIST_TITLE_SELECTOR
    try:
        page.wait_for_selector(
            selector,
            state="attached",
            timeout=resolved.selector_wait_seconds * 1000,
        )
    except Exception as exc:
        if type(exc).__name__ != "TimeoutError":
            raise
        selector = WATCH_LINK_SELECTOR
        page.wait_for_selector(
            selector,
            state="attached",
            timeout=resolved.selector_wait_seconds * 1000,
        )
    anchors = page.eval_on_selector_all(
        selector,
        """elements => elements.map(element => ({
            href: element.getAttribute("href") || "",
            title: (element.getAttribute("title") || "").trim(),
            ariaLabel: (element.getAttribute("aria-label") || "").trim(),
            text: (element.textContent || "").trim(),
            className: (element.getAttribute("class") || "").trim()
        }))""",
    )
    if not isinstance(anchors, list):
        raise TypeError("playlist anchor extraction did not return a list")
    return parse_playlist_anchors(anchors, limit=resolved.playlist_scan_limit)


def select_playlist_videos(
    entries: Iterable[PlaylistVideo],
    state: AutomationState,
    settings: config.AutomationSettings | None = None,
    *,
    max_videos: int | None = None,
    now: datetime | None = None,
) -> list[PlaylistVideo]:
    """Select deterministic, retry-safe work and verify reusable downloads."""
    ordered_entries = _deduplicate_entries(entries)
    if not ordered_entries:
        return []
    if state.last_known_video_id is None:
        return ordered_entries[:1]

    resolved = config.load_automation_settings() if settings is None else settings
    if max_videos is None:
        max_videos = resolved.max_videos_per_run
    if max_videos <= 0:
        raise ValueError("maximum videos per run must be positive")
    selection_time = datetime.now(timezone.utc) if now is None else now
    if selection_time.tzinfo is None:
        raise ValueError("selection time must be timezone-aware")
    selection_time = selection_time.astimezone(timezone.utc)
    recovery_after = timedelta(seconds=resolved.download_timeout_seconds)

    boundary = next(
        (
            position
            for position, entry in enumerate(ordered_entries)
            if entry.video_id == state.last_known_video_id
        ),
        None,
    )
    selectable = []
    for position, entry in enumerate(ordered_entries):
        record = state.videos.get(entry.video_id)
        is_newer_than_boundary = boundary is None or position < boundary
        record_is_selectable = _record_is_selectable(
            record,
            now=selection_time,
            recovery_after=recovery_after,
        )
        if not is_newer_than_boundary and not _record_needs_resume(record):
            continue
        if record_is_selectable:
            selectable.append(entry)
    selectable.reverse()
    return selectable[:max_videos]


def _absolute_watch_url(href: str) -> str:
    absolute = urljoin(YOUTUBE_ORIGIN, href)
    parsed = urlparse(absolute)
    return urlunparse(parsed._replace(scheme="https", fragment=""))


def _deduplicate_entries(entries: Iterable[PlaylistVideo]) -> list[PlaylistVideo]:
    deduplicated: list[PlaylistVideo] = []
    seen: set[str] = set()
    for entry in entries:
        if entry.video_id in seen:
            continue
        seen.add(entry.video_id)
        deduplicated.append(entry)
    return deduplicated


def _record_is_selectable(
    record: VideoRecord | None,
    *,
    now: datetime,
    recovery_after: timedelta,
) -> bool:
    if record is None:
        return True
    if record.download_status == VideoStatus.DOWNLOADING:
        updated_at = _parse_timestamp(record.updated_at or "")
        if updated_at is None:
            updated_at = _parse_timestamp(record.first_seen_at)
        return updated_at is not None and now - updated_at >= recovery_after
    if record.final_status == VideoStatus.IMPORT_RUNNING:
        return False
    if record.final_status in {
        VideoStatus.COMPLETED,
        VideoStatus.COMPLETED_WITH_ERRORS,
    }:
        return False
    failed_statuses = {VideoStatus.FAILED, VideoStatus.FORMAT_UNAVAILABLE}
    if (
        record.download_status in failed_statuses
        or record.final_status in failed_statuses
    ):
        return record.retryable
    if record.download_status == VideoStatus.DOWNLOADED:
        return bool(record.download_path and Path(record.download_path).is_file())
    return True


def _record_needs_resume(record: VideoRecord | None) -> bool:
    if record is None:
        return False
    failed_statuses = {VideoStatus.FAILED, VideoStatus.FORMAT_UNAVAILABLE}
    return (
        record.download_status
        in {VideoStatus.DOWNLOADING, VideoStatus.DOWNLOADED, *failed_statuses}
        or record.final_status in failed_statuses
    )


def _parse_timestamp(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


__all__ = [
    "MAIN_CONTENT_SELECTOR",
    "PLAYLIST_TITLE_SELECTOR",
    "WATCH_LINK_SELECTOR",
    "PlaylistAnchor",
    "discover_playlist_videos",
    "is_generic_playlist_title",
    "parse_playlist_anchors",
    "parse_youtube_video_id",
    "select_playlist_videos",
]
