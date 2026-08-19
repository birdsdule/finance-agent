from datetime import time
from pathlib import Path

import pytest

from distillation_kol import config
from distillation_kol.automation import PlaylistVideo, RunOutcome, VideoStatus


def test_automation_settings_defaults_match_approved_schedule_and_paths(tmp_path):
    settings = config.load_automation_settings({}, project_root=tmp_path)

    assert settings.playlist_url == (
        "https://www.youtube.com/playlist?list=PLWlvs-IMtETjc_nxOd602B-k7kxfIDz-M"
    )
    assert settings.root == tmp_path / "data" / "automation"
    assert settings.state_path == settings.root / "youtube_playlist_state.json"
    assert settings.runs_dir == settings.root / "runs"
    assert settings.logs_dir == settings.root / "logs"
    assert settings.diagnostics_dir == settings.root / "diagnostics"
    assert settings.edge_profile_dir == settings.root / "edge-profile"
    assert settings.chromium_profile_dir == settings.edge_profile_dir
    assert settings.edge_extension_id == "kdchaffofkjcknmfgaimnahkifbcipdf"
    assert settings.kol_id == "yt_blogger"
    assert settings.playlist_scan_limit == 10
    assert settings.max_videos_per_run == 3
    assert settings.import_retry_limit == 3
    assert settings.scheduler_task_name == "DistillationKOL-YouTubeDaily"
    assert settings.daily_start == time(10, 0)
    assert settings.daily_end == time(14, 0)
    assert settings.repeat_minutes == 30
    assert settings.page_wait_seconds == 60
    assert settings.selector_wait_seconds == 90
    assert settings.download_timeout_seconds == 30 * 60
    assert settings.download_stable_seconds == 10


def test_automation_settings_accept_valid_overrides(tmp_path):
    settings = config.load_automation_settings(
        {
            "DKOL_AUTOMATION_PLAYLIST_URL": (
                "https://www.youtube.com/playlist?list=PL-valid_123"
            ),
            "DKOL_AUTOMATION_EDGE_EXTENSION_ID": "abcdefghijklmnopabcdefghijklmnop",
            "DKOL_AUTOMATION_KOL_ID": "daily_video",
            "DKOL_AUTOMATION_PLAYLIST_SCAN_LIMIT": "25",
            "DKOL_AUTOMATION_MAX_VIDEOS_PER_RUN": "5",
            "DKOL_AUTOMATION_IMPORT_RETRY_LIMIT": "7",
            "DKOL_AUTOMATION_SCHEDULER_TASK_NAME": "Daily Video Import",
            "DKOL_AUTOMATION_DAILY_START": "08:05",
            "DKOL_AUTOMATION_DAILY_END": "17:45",
            "DKOL_AUTOMATION_REPEAT_MINUTES": "15",
            "DKOL_AUTOMATION_PAGE_WAIT_SECONDS": "45",
            "DKOL_AUTOMATION_SELECTOR_WAIT_SECONDS": "75",
            "DKOL_AUTOMATION_DOWNLOAD_TIMEOUT_SECONDS": "900",
            "DKOL_AUTOMATION_DOWNLOAD_STABLE_SECONDS": "20",
        },
        project_root=tmp_path,
    )

    assert settings.playlist_url.endswith("list=PL-valid_123")
    assert settings.edge_extension_id == "abcdefghijklmnopabcdefghijklmnop"
    assert settings.kol_id == "daily_video"
    assert settings.playlist_scan_limit == 25
    assert settings.max_videos_per_run == 5
    assert settings.import_retry_limit == 7
    assert settings.scheduler_task_name == "Daily Video Import"
    assert settings.daily_start == time(8, 5)
    assert settings.daily_end == time(17, 45)
    assert settings.repeat_minutes == 15
    assert settings.page_wait_seconds == 45
    assert settings.selector_wait_seconds == 75
    assert settings.download_timeout_seconds == 900
    assert settings.download_stable_seconds == 20


def test_automation_settings_report_malformed_integer(tmp_path):
    with pytest.raises(config.AutomationConfigError) as exc_info:
        config.load_automation_settings(
            {"DKOL_AUTOMATION_PLAYLIST_SCAN_LIMIT": "many"},
            project_root=tmp_path,
        )

    assert exc_info.value.setting == "DKOL_AUTOMATION_PLAYLIST_SCAN_LIMIT"
    assert exc_info.value.value == "many"
    assert "positive integer" in str(exc_info.value)


@pytest.mark.parametrize(
    "setting",
    [
        "DKOL_AUTOMATION_PLAYLIST_SCAN_LIMIT",
        "DKOL_AUTOMATION_MAX_VIDEOS_PER_RUN",
        "DKOL_AUTOMATION_IMPORT_RETRY_LIMIT",
        "DKOL_AUTOMATION_REPEAT_MINUTES",
        "DKOL_AUTOMATION_PAGE_WAIT_SECONDS",
        "DKOL_AUTOMATION_SELECTOR_WAIT_SECONDS",
        "DKOL_AUTOMATION_DOWNLOAD_TIMEOUT_SECONDS",
        "DKOL_AUTOMATION_DOWNLOAD_STABLE_SECONDS",
    ],
)
@pytest.mark.parametrize("value", ["0", "-1"])
def test_automation_settings_require_positive_counts_and_timeouts(
    tmp_path,
    setting,
    value,
):
    with pytest.raises(config.AutomationConfigError) as exc_info:
        config.load_automation_settings({setting: value}, project_root=tmp_path)

    assert exc_info.value.setting == setting
    assert exc_info.value.value == value


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("DKOL_AUTOMATION_DAILY_START", "9:00"),
        ("DKOL_AUTOMATION_DAILY_START", "09:00:00"),
        ("DKOL_AUTOMATION_DAILY_END", "24:00"),
        ("DKOL_AUTOMATION_DAILY_END", "14:60"),
    ],
)
def test_automation_settings_parse_hhmm_strictly(tmp_path, setting, value):
    with pytest.raises(config.AutomationConfigError) as exc_info:
        config.load_automation_settings({setting: value}, project_root=tmp_path)

    assert exc_info.value.setting == setting
    assert exc_info.value.value == value
    assert "HH:MM" in str(exc_info.value)


@pytest.mark.parametrize("end", ["10:00", "09:59"])
def test_automation_settings_require_end_after_start(tmp_path, end):
    with pytest.raises(config.AutomationConfigError) as exc_info:
        config.load_automation_settings(
            {
                "DKOL_AUTOMATION_DAILY_START": "10:00",
                "DKOL_AUTOMATION_DAILY_END": end,
            },
            project_root=tmp_path,
        )

    assert exc_info.value.setting == "DKOL_AUTOMATION_DAILY_END"
    assert exc_info.value.value == end
    assert "after" in str(exc_info.value)


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("DKOL_AUTOMATION_PLAYLIST_URL", "https://example.com/playlist?list=abc"),
        ("DKOL_AUTOMATION_PLAYLIST_URL", "https://www.youtube.com/watch?v=abc"),
        ("DKOL_AUTOMATION_PLAYLIST_URL", "https://[invalid/playlist?list=abc"),
        ("DKOL_AUTOMATION_EDGE_EXTENSION_ID", "not-an-extension-id"),
    ],
)
def test_automation_settings_reject_invalid_external_identifiers(
    tmp_path,
    setting,
    value,
):
    with pytest.raises(config.AutomationConfigError) as exc_info:
        config.load_automation_settings({setting: value}, project_root=tmp_path)

    assert exc_info.value.setting == setting
    assert exc_info.value.value == value


def test_automation_settings_report_invalid_path_as_config_error(tmp_path):
    value = "invalid\0path"

    with pytest.raises(config.AutomationConfigError) as exc_info:
        config.load_automation_settings(
            {"DKOL_AUTOMATION_ROOT": value},
            project_root=tmp_path,
        )

    assert exc_info.value.setting == "DKOL_AUTOMATION_ROOT"
    assert exc_info.value.value == value


def test_automation_relative_paths_use_explicit_stable_bases(tmp_path, monkeypatch):
    project_root = tmp_path / "project"
    first_cwd = tmp_path / "first-cwd"
    second_cwd = tmp_path / "second-cwd"
    project_root.mkdir()
    first_cwd.mkdir()
    second_cwd.mkdir()
    env = {
        "DKOL_DATA_DIR": "runtime-data",
        "DKOL_AUTOMATION_ROOT": "var/automation",
        "DKOL_AUTOMATION_STATE_PATH": "state/current.json",
        "DKOL_AUTOMATION_RUNS_DIR": "history/runs",
        "DKOL_AUTOMATION_LOGS_DIR": "history/logs",
        "DKOL_AUTOMATION_DIAGNOSTICS_DIR": "history/diagnostics",
        "DKOL_AUTOMATION_EDGE_PROFILE_DIR": "browser/profile",
    }

    monkeypatch.chdir(first_cwd)
    first = config.load_automation_settings(env, project_root=project_root)
    monkeypatch.chdir(second_cwd)
    second = config.load_automation_settings(env, project_root=project_root)

    expected_root = project_root / "var" / "automation"
    assert first == second
    assert first.root == expected_root
    assert first.state_path == expected_root / "state" / "current.json"
    assert first.runs_dir == expected_root / "history" / "runs"
    assert first.logs_dir == expected_root / "history" / "logs"
    assert first.diagnostics_dir == expected_root / "history" / "diagnostics"
    assert first.edge_profile_dir == expected_root / "browser" / "profile"
    assert first.chromium_profile_dir == first.edge_profile_dir


def test_automation_legacy_chromium_profile_override_remains_compatible(tmp_path):
    settings = config.load_automation_settings(
        {"DKOL_AUTOMATION_CHROMIUM_PROFILE_DIR": "legacy-profile"},
        project_root=tmp_path,
    )

    assert settings.edge_profile_dir == (
        tmp_path / "data" / "automation" / "legacy-profile"
    )
    assert settings.chromium_profile_dir == settings.edge_profile_dir


def test_automation_edge_profile_override_wins_over_deprecated_name(tmp_path):
    settings = config.load_automation_settings(
        {
            "DKOL_AUTOMATION_EDGE_PROFILE_DIR": "edge-profile",
            "DKOL_AUTOMATION_CHROMIUM_PROFILE_DIR": "old-profile",
        },
        project_root=tmp_path,
    )

    assert settings.edge_profile_dir == (
        tmp_path / "data" / "automation" / "edge-profile"
    )


def test_automation_default_root_honors_relative_data_dir(tmp_path):
    settings = config.load_automation_settings(
        {"DKOL_DATA_DIR": "runtime-data"},
        project_root=tmp_path,
    )

    assert settings.root == tmp_path / "runtime-data" / "automation"


def test_automation_paths_expand_tilde(tmp_path):
    settings = config.load_automation_settings(
        {
            "DKOL_AUTOMATION_ROOT": "~/dkol-automation",
            "DKOL_AUTOMATION_STATE_PATH": "~/dkol-state.json",
        },
        project_root=tmp_path,
    )

    assert settings.root == Path.home() / "dkol-automation"
    assert settings.state_path == Path.home() / "dkol-state.json"
    assert settings.runs_dir == settings.root / "runs"


def test_automation_absolute_paths_remain_absolute(tmp_path):
    root = tmp_path / "absolute-root"
    state_path = tmp_path / "absolute-state.json"

    settings = config.load_automation_settings(
        {
            "DKOL_AUTOMATION_ROOT": str(root),
            "DKOL_AUTOMATION_STATE_PATH": str(state_path),
        },
        project_root=tmp_path / "other-project",
    )

    assert settings.root == root
    assert settings.state_path == state_path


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
