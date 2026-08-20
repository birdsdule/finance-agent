from datetime import datetime, timezone

import pytest

from distillation_kol import config
from distillation_kol.automation import AutomationState, PlaylistVideo, VideoRecord, VideoStatus
from distillation_kol.automation.playlist import (
    MAIN_CONTENT_SELECTOR,
    PLAYLIST_TITLE_SELECTOR,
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
    download_path=None,
    updated_at=None,
):
    return VideoRecord(
        video_id=video_id,
        title=f"Video {video_id}",
        url=f"https://www.youtube.com/watch?v={video_id}",
        first_seen_at="2026-08-18T00:00:00Z",
        download_status=download_status,
        download_path=download_path,
        final_status=final_status,
        retryable=retryable,
        updated_at=updated_at,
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


def test_anchor_parsing_replaces_generic_first_duplicate_with_real_metadata():
    anchors = [
        {"href": "/watch?v=AAAAAAAAAAA&list=PL123", "title": "PLAY ALL"},
        {"href": "/watch?v=AAAAAAAAAAA&index=1", "title": "Newest update"},
    ]

    entries = parse_playlist_anchors(anchors, limit=10)

    assert len(entries) == 1
    assert entries[0].title == "Newest update"
    assert entries[0].url == "https://www.youtube.com/watch?v=AAAAAAAAAAA&index=1"
    assert entries[0].position == 0


def test_anchor_parsing_keeps_real_first_metadata_over_generic_or_shorter_duplicates():
    anchors = [
        {
            "href": "/watch?v=AAAAAAAAAAA&list=PL123",
            "title": "A complete daily market update",
        },
        {"href": "/watch?v=AAAAAAAAAAA&index=1", "title": "play"},
        {"href": "/watch?v=AAAAAAAAAAA&index=2", "title": "Short"},
    ]

    entries = parse_playlist_anchors(anchors, limit=10)

    assert len(entries) == 1
    assert entries[0].title == "A complete daily market update"
    assert entries[0].url == "https://www.youtube.com/watch?v=AAAAAAAAAAA&list=PL123"
    assert entries[0].position == 0


def test_anchor_parsing_rejects_playback_actions_without_a_real_entry():
    anchors = [
        {"href": "/watch?v=AAAAAAAAAAA&list=PL123", "title": " \t "},
        {"href": "/watch?v=AAAAAAAAAAA&index=1", "title": "播放全部"},
        {"href": "/watch?v=AAAAAAAAAAA&index=2", "title": "Play all"},
        {"href": "/watch?v=BBBBBBBBBBB&index=3", "ariaLabel": "随机播放"},
        {"href": "/watch?v=CCCCCCCCCCC&index=4", "text": "Shuffle"},
    ]

    entries = parse_playlist_anchors(anchors, limit=10)

    assert entries == []


def test_anchor_parsing_deduplicates_preserves_order_and_caps_unique_entries():
    anchors = [
        {"href": "/watch?v=AAAAAAAAAAA&list=PL123", "title": "Play all"},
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
    assert entries[0].url == "https://www.youtube.com/watch?v=AAAAAAAAAAA&index=1"


def test_anchor_title_prefers_meaningful_aria_label_over_generic_title_attribute():
    anchors = [
        {
            "href": "/watch?v=AAAAAAAAAAA",
            "title": "Play All",
            "ariaLabel": "Meaningful video title",
            "text": "Play",
        }
    ]

    entries = parse_playlist_anchors(anchors, limit=10)

    assert entries[0].title == "Meaningful video title"


class FakePage:
    def __init__(self, anchors, *, playlist_title_selector_available=True):
        self.anchors = anchors
        self.playlist_title_selector_available = playlist_title_selector_available
        self.goto_call = None
        self.wait_calls = []
        self.extract_selector = None

    def goto(self, url, **kwargs):
        self.goto_call = (url, kwargs)

    def wait_for_selector(self, selector, **kwargs):
        self.wait_calls.append((selector, kwargs))
        if (
            selector == PLAYLIST_TITLE_SELECTOR
            and not self.playlist_title_selector_available
        ):
            raise TimeoutError("playlist title selector not found")

    def eval_on_selector_all(self, selector, expression):
        self.extract_selector = selector
        assert "getAttribute" in expression
        assert 'getAttribute("aria-label")' in expression
        assert "textContent" in expression
        assert 'getAttribute("class")' in expression
        if selector == PLAYLIST_TITLE_SELECTOR:
            return [
                anchor
                for anchor in self.anchors
                if "ytLockupMetadataViewModelTitle"
                in str(anchor.get("className", ""))
            ]
        return self.anchors


def test_page_discovery_uses_playlist_title_anchors_and_configured_cap(tmp_path):
    settings = config.load_automation_settings(
        {
            "DKOL_AUTOMATION_ROOT": str(tmp_path / "automation"),
            "DKOL_AUTOMATION_PLAYLIST_SCAN_LIMIT": "2",
            "DKOL_AUTOMATION_PAGE_WAIT_SECONDS": "45",
            "DKOL_AUTOMATION_SELECTOR_WAIT_SECONDS": "75",
        },
        project_root=tmp_path,
    )
    page = FakePage(
        [
            {
                "href": "/watch?v=JmAgOc0hTwQ&list=PL123",
                "ariaLabel": "全部播放",
                "text": "全部播放",
                "className": "yt-simple-endpoint",
            },
            {
                "href": "/watch?v=ZZZZZZZZZZZ&list=PL123",
                "ariaLabel": "随机播放",
                "text": "随机播放",
                "className": "yt-simple-endpoint",
            },
            {
                "href": "/watch?v=JmAgOc0hTwQ&list=PL123",
                "title": "Playlist name",
                "text": "Playlist name",
                "className": "yt-simple-endpoint ytd-playlist-header-renderer",
            },
            {
                "href": "/watch?v=JmAgOc0hTwQ&list=PL123&index=1",
                "ariaLabel": "美股 AI数据中心违约风险一览！",
                "className": "yt-simple-endpoint ytd-thumbnail",
            },
            {
                "href": "/watch?v=JmAgOc0hTwQ&list=PL123&index=1",
                "text": "23:00",
                "className": "yt-simple-endpoint time-status",
            },
            {
                "href": "/watch?v=JmAgOc0hTwQ&list=PL123&index=1",
                "ariaLabel": (
                    "美股 AI数据中心违约风险一览！长债收益率19年新高！"
                    "SPY、QQQ、SOXX 、SMH重要位置！HD维持前瞻！ 23分钟"
                ),
                "text": (
                    "美股 AI数据中心违约风险一览！长债收益率19年新高！"
                    "SPY、QQQ、SOXX 、SMH重要位置！HD维持前瞻！"
                ),
                "className": "ytLockupMetadataViewModelTitle",
            },
            {
                "href": "/watch?v=Am7QxgzrUek&list=PL123&index=2",
                "text": "18:42",
                "className": "yt-simple-endpoint time-status",
            },
            {
                "href": "/watch?v=Am7QxgzrUek&list=PL123&index=2",
                "ariaLabel": (
                    "美股 对冲基金最新仓位，软件VS半导体！SOXX、IGV、QQQ！"
                    "META、MSFT正常回撤！"
                ),
                "text": (
                    "美股 对冲基金最新仓位，软件VS半导体！SOXX、IGV、QQQ！"
                    "META、MSFT正常回撤！"
                ),
                "className": "ytLockupMetadataViewModelTitle",
            },
            {
                "href": "/watch?v=CCCCCCCCCCC&list=PL123&index=3",
                "title": "Beyond cap",
                "className": "ytLockupMetadataViewModelTitle",
            },
        ]
    )

    entries = discover_playlist_videos(page, settings)

    assert page.goto_call[0] == settings.playlist_url
    assert page.goto_call[1]["wait_until"] == "domcontentloaded"
    assert page.goto_call[1]["timeout"] == 45_000
    assert [call[0] for call in page.wait_calls] == [
        MAIN_CONTENT_SELECTOR,
        PLAYLIST_TITLE_SELECTOR,
    ]
    assert [call[1]["timeout"] for call in page.wait_calls] == [75_000, 75_000]
    assert page.extract_selector == PLAYLIST_TITLE_SELECTOR
    assert [entry.video_id for entry in entries] == ["JmAgOc0hTwQ", "Am7QxgzrUek"]
    assert [entry.position for entry in entries] == [0, 1]
    assert [entry.title for entry in entries] == [
        (
            "美股 AI数据中心违约风险一览！长债收益率19年新高！"
            "SPY、QQQ、SOXX 、SMH重要位置！HD维持前瞻！"
        ),
        (
            "美股 对冲基金最新仓位，软件VS半导体！SOXX、IGV、QQQ！"
            "META、MSFT正常回撤！"
        ),
    ]


def test_page_discovery_fallback_rejects_controls_thumbnails_and_durations(tmp_path):
    settings = config.load_automation_settings(
        {
            "DKOL_AUTOMATION_ROOT": str(tmp_path / "automation"),
            "DKOL_AUTOMATION_PLAYLIST_SCAN_LIMIT": "10",
            "DKOL_AUTOMATION_SELECTOR_WAIT_SECONDS": "5",
        },
        project_root=tmp_path,
    )
    page = FakePage(
        [
            {
                "href": "/watch?v=JmAgOc0hTwQ&list=PL123",
                "text": "全部播放",
            },
            {
                "href": "/watch?v=ZZZZZZZZZZZ&list=PL123&index=99",
                "ariaLabel": "Shuffle",
            },
            {
                "href": "/watch?v=JmAgOc0hTwQ&list=PL123",
                "title": "Playlist name",
                "className": "ytd-playlist-header-renderer playlist-title",
            },
            {
                "href": "/watch?v=JmAgOc0hTwQ&list=PL123&index=1",
                "ariaLabel": "Newest market update",
                "className": "ytd-thumbnail",
            },
            {
                "href": "/watch?v=JmAgOc0hTwQ&list=PL123&index=1",
                "text": "23:00",
            },
            {
                "href": "/watch?v=JmAgOc0hTwQ&list=PL123&index=1",
                "text": "Newest market update",
            },
            {
                "href": "/watch?v=Am7QxgzrUek&list=PL123",
                "ariaLabel": "Second market update",
                "text": "Second market update",
            },
            {
                "href": "/watch?v=BBBBBBBBBBB&list=PL123",
                "text": "Weak text-only metadata",
            },
        ],
        playlist_title_selector_available=False,
    )

    entries = discover_playlist_videos(page, settings)

    assert [call[0] for call in page.wait_calls] == [
        MAIN_CONTENT_SELECTOR,
        PLAYLIST_TITLE_SELECTOR,
        WATCH_LINK_SELECTOR,
    ]
    assert page.extract_selector == WATCH_LINK_SELECTOR
    assert [entry.video_id for entry in entries] == ["JmAgOc0hTwQ", "Am7QxgzrUek"]
    assert [entry.title for entry in entries] == [
        "Newest market update",
        "Second market update",
    ]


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


def test_active_downloading_is_excluded_but_stale_download_is_recovered(tmp_path):
    entries = [
        _video("AAAAAAAAAAA", 0),
        _video("BBBBBBBBBBB", 1),
    ]
    state = AutomationState(
        playlist_url="https://www.youtube.com/playlist?list=PL123",
        last_known_video_id="BBBBBBBBBBB",
        videos={
            "AAAAAAAAAAA": _record(
                "AAAAAAAAAAA",
                download_status=VideoStatus.DOWNLOADING,
                updated_at="2026-08-18T09:45:00Z",
            ),
            "BBBBBBBBBBB": _record(
                "BBBBBBBBBBB",
                download_status=VideoStatus.DOWNLOADING,
                updated_at="2026-08-18T09:29:59Z",
            ),
        },
    )
    settings = config.load_automation_settings(
        {
            "DKOL_AUTOMATION_ROOT": str(tmp_path / "automation"),
            "DKOL_AUTOMATION_DOWNLOAD_TIMEOUT_SECONDS": "1800",
        },
        project_root=tmp_path,
    )

    selected = select_playlist_videos(
        entries,
        state,
        settings,
        now=datetime(2026, 8, 18, 10, 0, tzinfo=timezone.utc),
    )

    assert [video.video_id for video in selected] == ["BBBBBBBBBBB"]


def test_active_download_retry_ignores_stale_failure_metadata_until_lease_expires(
    tmp_path,
):
    entries = [
        _video("AAAAAAAAAAA", 0),
        _video("BBBBBBBBBBB", 1),
    ]
    state = AutomationState(
        playlist_url="https://www.youtube.com/playlist?list=PL123",
        last_known_video_id="BBBBBBBBBBB",
        videos={
            "AAAAAAAAAAA": _record(
                "AAAAAAAAAAA",
                download_status=VideoStatus.DOWNLOADING,
                final_status=VideoStatus.FAILED,
                retryable=True,
                updated_at="2026-08-18T09:45:00Z",
            ),
            "BBBBBBBBBBB": _record(
                "BBBBBBBBBBB",
                download_status=VideoStatus.DOWNLOADING,
                final_status=VideoStatus.FAILED,
                retryable=False,
                updated_at="2026-08-18T09:29:59Z",
            ),
        },
    )
    settings = config.load_automation_settings(
        {
            "DKOL_AUTOMATION_ROOT": str(tmp_path / "automation"),
            "DKOL_AUTOMATION_DOWNLOAD_TIMEOUT_SECONDS": "1800",
        },
        project_root=tmp_path,
    )

    selected = select_playlist_videos(
        entries,
        state,
        settings,
        now=datetime(2026, 8, 18, 10, 0, tzinfo=timezone.utc),
    )

    assert [video.video_id for video in selected] == ["BBBBBBBBBBB"]


def test_active_import_is_excluded_even_when_its_timestamp_is_old(tmp_path):
    entry = _video("AAAAAAAAAAA", 0)
    state = AutomationState(
        playlist_url="https://www.youtube.com/playlist?list=PL123",
        last_known_video_id=entry.video_id,
        videos={
            entry.video_id: _record(
                entry.video_id,
                download_status=VideoStatus.FAILED,
                download_path=str(tmp_path / "existing.mp4"),
                final_status=VideoStatus.IMPORT_RUNNING,
                retryable=True,
                updated_at="2026-08-17T00:00:00Z",
            )
        },
    )

    selected = select_playlist_videos(
        [entry],
        state,
        max_videos=3,
        now=datetime(2026, 8, 18, 10, 0, tzinfo=timezone.utc),
    )

    assert selected == []


def test_downloaded_file_at_boundary_is_selected_for_import_resume(tmp_path):
    downloaded = tmp_path / "AAAAAAAAAAA_Daily update.mp4"
    downloaded.write_bytes(b"already downloaded")
    entry = _video("AAAAAAAAAAA", 0)
    state = AutomationState(
        playlist_url="https://www.youtube.com/playlist?list=PL123",
        last_known_video_id=entry.video_id,
        videos={
            entry.video_id: _record(
                entry.video_id,
                download_status=VideoStatus.DOWNLOADED,
                download_path=str(downloaded),
            )
        },
    )

    selected = select_playlist_videos([entry], state, max_videos=3)

    assert selected == [entry]


def test_retryable_failure_at_boundary_remains_selectable():
    entry = _video("AAAAAAAAAAA", 0)
    state = AutomationState(
        playlist_url="https://www.youtube.com/playlist?list=PL123",
        last_known_video_id=entry.video_id,
        videos={
            entry.video_id: _record(
                entry.video_id,
                download_status=VideoStatus.FAILED,
                final_status=VideoStatus.FAILED,
                retryable=True,
            )
        },
    )

    selected = select_playlist_videos([entry], state, max_videos=3)

    assert selected == [entry]
