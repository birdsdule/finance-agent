import asyncio

import pytest

from distillation_kol import config
from distillation_kol.automation import AutomationState, PlaylistVideo, VideoRecord, VideoStatus
from distillation_kol.automation.playlist import (
    MAIN_CONTENT_SELECTOR,
    WATCH_LINK_SELECTOR,
    discover_playlist_videos,
    parse_playlist_anchors,
    parse_youtube_video_id,
    select_playlist_videos,
)


def _video(video_id, position):
    return PlaylistVideo(
        video_id=video_id,
        title=f"Video {video_id}",
        url=f"https://www.youtube.com/watch?v={video_id}",
        position=position,
    )


def _record(
    video_id,
    *,
    download_status=VideoStatus.DISCOVERED,
    final_status=VideoStatus.DISCOVERED,
    retryable=False,
):
    return VideoRecord(
        video_id=video_id,
        title=f"Video {video_id}",
        url=f"https://www.youtube.com/watch?v={video_id}",
        first_seen_at="2026-08-18T00:00:00Z",
        download_status=download_status,
        final_status=final_status,
        retryable=retryable,
    )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        (
            "https://www.youtube.com/watch?list=PL123&v=dQw4w9WgXcQ&index=1",
            "dQw4w9WgXcQ",
        ),
        ("/watch?v=abcdefghijk&pp=abc", "abcdefghijk"),
        ("https://m.youtube.com/watch/?v=AbCdEfGhI_0", "AbCdEfGhI_0"),
    ],
)
def test_parse_standard_youtube_watch_urls(url, expected):
    assert parse_youtube_video_id(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://youtu.be/dQw4w9WgXcQ",
        "https://www.youtube.com/shorts/dQw4w9WgXcQ",
        "https://www.youtube.com/watch?list=PL123",
        "https://www.youtube.com/watch?v=too-short",
        "https://example.com/watch?v=dQw4w9WgXcQ",
        "https://youtube.com.example.com/watch?v=dQw4w9WgXcQ",
        "watch?v=dQw4w9WgXcQ",
    ],
)
def test_parse_rejects_non_watch_or_invalid_video_ids(url):
    assert parse_youtube_video_id(url) is None


def test_anchor_parsing_deduplicates_preserves_order_and_caps_unique_entries():
    anchors = [
        {"href": "/watch?v=AAAAAAAAAAA&list=PL123", "title": ""},
        {"href": "/watch?v=AAAAAAAAAAA&index=1", "title": "Newest"},
        {
            "href": "https://www.youtube.com/watch?v=BBBBBBBBBBB&list=PL123",
            "title": "Second",
        },
        {"href": "/watch?v=invalid", "title": "Invalid"},
        {"href": "/watch?v=CCCCCCCCCCC", "title": "Third"},
    ]

    entries = parse_playlist_anchors(anchors, limit=2)

    assert [entry.video_id for entry in entries] == ["AAAAAAAAAAA", "BBBBBBBBBBB"]
    assert [entry.title for entry in entries] == ["Newest", "Second"]
    assert [entry.position for entry in entries] == [0, 1]
    assert entries[0].url == "https://www.youtube.com/watch?v=AAAAAAAAAAA&list=PL123"


class FakePage:
    def __init__(self, anchors):
        self.anchors = anchors
        self.goto_call = None
        self.wait_calls = []
        self.extract_selector = None

    async def goto(self, url, **kwargs):
        self.goto_call = (url, kwargs)

    async def wait_for_selector(self, selector, **kwargs):
        self.wait_calls.append((selector, kwargs))

    async def eval_on_selector_all(self, selector, expression):
        self.extract_selector = selector
        assert "getAttribute" in expression
        return self.anchors


def test_page_discovery_uses_stable_href_selector_and_configured_cap(tmp_path):
    settings = config.load_automation_settings(
        {
            "DKOL_AUTOMATION_ROOT": str(tmp_path / "automation"),
            "DKOL_AUTOMATION_PLAYLIST_SCAN_LIMIT": "2",
        },
        project_root=tmp_path,
    )
    page = FakePage(
        [
            {"href": "/watch?v=AAAAAAAAAAA", "title": "Newest"},
            {"href": "/watch?v=AAAAAAAAAAA", "title": "Duplicate"},
            {"href": "/watch?v=BBBBBBBBBBB", "title": "Second"},
            {"href": "/watch?v=CCCCCCCCCCC", "title": "Beyond cap"},
        ]
    )

    entries = asyncio.run(discover_playlist_videos(page, settings))

    assert page.goto_call[0] == settings.playlist_url
    assert page.goto_call[1]["wait_until"] == "domcontentloaded"
    assert [call[0] for call in page.wait_calls] == [
        MAIN_CONTENT_SELECTOR,
        WATCH_LINK_SELECTOR,
    ]
    assert page.extract_selector == WATCH_LINK_SELECTOR
    assert [entry.video_id for entry in entries] == ["AAAAAAAAAAA", "BBBBBBBBBBB"]


def test_first_empty_state_selects_newest_only_without_creating_history():
    entries = [_video("AAAAAAAAAAA", 0), _video("BBBBBBBBBBB", 1)]
    state = AutomationState.empty("https://www.youtube.com/playlist?list=PL123")

    selected = select_playlist_videos(entries, state, max_videos=3)

    assert selected == [entries[0]]
    assert state.last_known_video_id is None
    assert state.videos == {}


def test_established_state_catches_up_two_days_oldest_first():
    entries = [
        _video("AAAAAAAAAAA", 0),
        _video("BBBBBBBBBBB", 1),
        _video("CCCCCCCCCCC", 2),
        _video("DDDDDDDDDDD", 3),
    ]
    state = AutomationState(
        playlist_url="https://www.youtube.com/playlist?list=PL123",
        last_known_video_id="CCCCCCCCCCC",
        videos={
            "CCCCCCCCCCC": _record(
                "CCCCCCCCCCC",
                final_status=VideoStatus.COMPLETED,
            )
        },
    )

    selected = select_playlist_videos(entries, state, max_videos=3)

    assert [video.video_id for video in selected] == ["BBBBBBBBBBB", "AAAAAAAAAAA"]


def test_last_known_outside_scan_selects_untracked_oldest_first():
    entries = [
        _video("AAAAAAAAAAA", 0),
        _video("BBBBBBBBBBB", 1),
        _video("CCCCCCCCCCC", 2),
        _video("DDDDDDDDDDD", 3),
    ]
    state = AutomationState(
        playlist_url="https://www.youtube.com/playlist?list=PL123",
        last_known_video_id="ZZZZZZZZZZZ",
        videos={
            "BBBBBBBBBBB": _record(
                "BBBBBBBBBBB",
                final_status=VideoStatus.COMPLETED,
            )
        },
    )

    selected = select_playlist_videos(entries, state, max_videos=3)

    assert [video.video_id for video in selected] == [
        "DDDDDDDDDDD",
        "CCCCCCCCCCC",
        "AAAAAAAAAAA",
    ]


def test_catch_up_is_capped_at_three_oldest_entries():
    entries = [
        _video("AAAAAAAAAAA", 0),
        _video("BBBBBBBBBBB", 1),
        _video("CCCCCCCCCCC", 2),
        _video("DDDDDDDDDDD", 3),
        _video("EEEEEEEEEEE", 4),
        _video("FFFFFFFFFFF", 5),
    ]
    state = AutomationState(
        playlist_url="https://www.youtube.com/playlist?list=PL123",
        last_known_video_id="FFFFFFFFFFF",
        videos={"FFFFFFFFFFF": _record("FFFFFFFFFFF")},
    )

    selected = select_playlist_videos(entries, state, max_videos=3)

    assert [video.video_id for video in selected] == [
        "EEEEEEEEEEE",
        "DDDDDDDDDDD",
        "CCCCCCCCCCC",
    ]


def test_status_filtering_skips_active_or_finished_and_allows_explicit_retry():
    entries = [
        _video("AAAAAAAAAAA", 0),
        _video("BBBBBBBBBBB", 1),
        _video("CCCCCCCCCCC", 2),
        _video("DDDDDDDDDDD", 3),
        _video("EEEEEEEEEEE", 4),
        _video("FFFFFFFFFFF", 5),
        _video("GGGGGGGGGGG", 6),
    ]
    state = AutomationState(
        playlist_url="https://www.youtube.com/playlist?list=PL123",
        last_known_video_id="GGGGGGGGGGG",
        videos={
            "AAAAAAAAAAA": _record(
                "AAAAAAAAAAA",
                download_status=VideoStatus.FAILED,
                final_status=VideoStatus.FAILED,
                retryable=True,
            ),
            "BBBBBBBBBBB": _record(
                "BBBBBBBBBBB",
                download_status=VideoStatus.FAILED,
                final_status=VideoStatus.FAILED,
            ),
            "CCCCCCCCCCC": _record(
                "CCCCCCCCCCC",
                download_status=VideoStatus.DOWNLOADED,
            ),
            "DDDDDDDDDDD": _record(
                "DDDDDDDDDDD",
                final_status=VideoStatus.IMPORT_RUNNING,
            ),
            "EEEEEEEEEEE": _record(
                "EEEEEEEEEEE",
                final_status=VideoStatus.COMPLETED,
            ),
            "FFFFFFFFFFF": _record("FFFFFFFFFFF"),
        },
    )

    selected = select_playlist_videos(entries, state, max_videos=3)

    assert [video.video_id for video in selected] == ["FFFFFFFFFFF", "AAAAAAAAAAA"]
