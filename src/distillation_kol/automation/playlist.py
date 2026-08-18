"""Playlist DOM extraction and deterministic video selection."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Protocol, TypedDict
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse

from .. import config
from . import PlaylistVideo, VideoStatus
from .state import AutomationState, VideoRecord

WATCH_LINK_SELECTOR = 'a[href*="/watch?v="]'
MAIN_CONTENT_SELECTOR = "main, ytd-browse"
YOUTUBE_ORIGIN = "https://www.youtube.com"
_VIDEO_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{11}")


class PlaylistAnchor(TypedDict):
    href: str
    title: str


class PlaylistPage(Protocol):
    async def goto(self, url: str, **kwargs: object) -> object: ...

    async def wait_for_selector(self, selector: str, **kwargs: object) -> object: ...

    async def eval_on_selector_all(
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
        raw_title = anchor.get("title", "")
        title = raw_title.strip() if isinstance(raw_title, str) else ""
        existing_position = positions.get(video_id)
        if existing_position is not None:
            existing = entries[existing_position]
            if not existing.title and title:
                entries[existing_position] = replace(existing, title=title)
            continue
        positions[video_id] = len(entries)
        entries.append(
            PlaylistVideo(
                video_id=video_id,
                title=title,
                url=_absolute_watch_url(raw_href),
                position=len(entries),
            )
        )
    return entries[:limit]


async def discover_playlist_videos(
    page: PlaylistPage,
    settings: config.AutomationSettings | None = None,
) -> list[PlaylistVideo]:
    """Open the configured playlist and extract its newest entries."""
    resolved = config.load_automation_settings() if settings is None else settings
    timeout_ms = resolved.page_wait_seconds * 1000
    await page.goto(
        resolved.playlist_url,
        wait_until="domcontentloaded",
        timeout=timeout_ms,
    )
    await page.wait_for_selector(
        MAIN_CONTENT_SELECTOR,
        state="attached",
        timeout=timeout_ms,
    )
    await page.wait_for_selector(
        WATCH_LINK_SELECTOR,
        state="attached",
        timeout=timeout_ms,
    )
    anchors = await page.eval_on_selector_all(
        WATCH_LINK_SELECTOR,
        """elements => elements.map(element => ({
            href: element.getAttribute("href") || "",
            title: (element.getAttribute("title") || element.textContent || "").trim()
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
) -> list[PlaylistVideo]:
    """Select deterministic, retry-safe work without performing I/O."""
    ordered_entries = _deduplicate_entries(entries)
    if not ordered_entries:
        return []
    if state.last_known_video_id is None and not state.videos:
        return ordered_entries[:1]

    if max_videos is None:
        resolved = config.load_automation_settings() if settings is None else settings
        max_videos = resolved.max_videos_per_run
    if max_videos <= 0:
        raise ValueError("maximum videos per run must be positive")

    boundary = next(
        (
            position
            for position, entry in enumerate(ordered_entries)
            if entry.video_id == state.last_known_video_id
        ),
        None,
    )
    candidates = ordered_entries if boundary is None else ordered_entries[:boundary]
    selectable = [
        entry
        for entry in candidates
        if _record_is_selectable(state.videos.get(entry.video_id))
    ]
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


def _record_is_selectable(record: VideoRecord | None) -> bool:
    if record is None:
        return True
    if record.download_status in {VideoStatus.DOWNLOADING, VideoStatus.DOWNLOADED}:
        return False
    if record.final_status in {
        VideoStatus.IMPORT_RUNNING,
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
    return True


__all__ = [
    "MAIN_CONTENT_SELECTOR",
    "WATCH_LINK_SELECTOR",
    "PlaylistAnchor",
    "discover_playlist_videos",
    "parse_playlist_anchors",
    "parse_youtube_video_id",
    "select_playlist_videos",
]
