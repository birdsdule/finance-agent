from distillation_kol import config
from distillation_kol.automation import PlaylistVideo, RunOutcome, VideoStatus


def test_automation_defaults_match_approved_schedule_and_paths():
    assert config.AUTOMATION_PLAYLIST_URL == (
        "https://www.youtube.com/playlist?list=PLWlvs-IMtETjc_nxOd602B-k7kxfIDz-M"
    )
    assert config.AUTOMATION_ROOT == config.DATA_DIR / "automation"
    assert config.AUTOMATION_STATE_PATH == (
        config.AUTOMATION_ROOT / "youtube_playlist_state.json"
    )
    assert config.AUTOMATION_RUNS_DIR == config.AUTOMATION_ROOT / "runs"
    assert config.AUTOMATION_LOGS_DIR == config.AUTOMATION_ROOT / "logs"
    assert config.AUTOMATION_DIAGNOSTICS_DIR == config.AUTOMATION_ROOT / "diagnostics"
    assert config.AUTOMATION_EDGE_PROFILE_DIR == config.AUTOMATION_ROOT / "edge-profile"
    assert config.AUTOMATION_EDGE_EXTENSION_ID == "kdchaffofkjcknmfgaimnahkifbcipdf"
    assert config.AUTOMATION_KOL_ID == "yt_blogger"
    assert config.AUTOMATION_PLAYLIST_SCAN_LIMIT == 10
    assert config.AUTOMATION_MAX_VIDEOS_PER_RUN == 3
    assert config.AUTOMATION_SCHEDULER_TASK_NAME == "DistillationKOL-YouTubeDaily"
    assert config.AUTOMATION_DAILY_START == "10:00"
    assert config.AUTOMATION_DAILY_END == "14:00"
    assert config.AUTOMATION_REPEAT_MINUTES == 30
    assert config.AUTOMATION_PAGE_WAIT_SECONDS == 60
    assert config.AUTOMATION_SELECTOR_WAIT_SECONDS == 90
    assert config.AUTOMATION_DOWNLOAD_TIMEOUT_SECONDS == 30 * 60
    assert config.AUTOMATION_DOWNLOAD_STABLE_SECONDS == 10


def test_automation_public_types_are_value_oriented():
    video = PlaylistVideo(
        video_id="abc123",
        title="Daily update",
        url="https://www.youtube.com/watch?v=abc123",
        position=0,
    )

    assert video.video_id == "abc123"
    assert RunOutcome.NO_NEW_VIDEO == "no_new_video"
    assert VideoStatus.IMPORT_RUNNING == "import_running"
