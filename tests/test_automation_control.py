from __future__ import annotations

import os
import subprocess
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from distillation_kol import config
from distillation_kol.automation import (
    AutomationLaunchError,
    InProgressRunRecord,
    RunOutcome,
    RunRecord,
    RunStatus,
    ScheduledTaskStatus,
    StateStore,
    VideoRecord,
    VideoStatus,
)
from distillation_kol.automation import control
from distillation_kol.automation.state import (
    save_in_progress_run_record,
    save_run_record,
)


def _settings(tmp_path):
    return config.load_automation_settings(
        {"DKOL_AUTOMATION_ROOT": str(tmp_path / "automation")},
        project_root=tmp_path,
    )


def test_status_aggregates_latest_run_video_import_and_active_pid(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    older = VideoRecord(
        video_id="AAAAAAAAAAA",
        title="Older",
        url="https://www.youtube.com/watch?v=AAAAAAAAAAA",
        first_seen_at="2026-08-17T00:00:00+00:00",
    )
    newest = VideoRecord(
        video_id="BBBBBBBBBBB",
        title="Newest",
        url="https://www.youtube.com/watch?v=BBBBBBBBBBB",
        first_seen_at="2026-08-18T00:00:00+00:00",
        download_status=VideoStatus.DOWNLOADED,
        import_job_id="job-2",
        final_status=VideoStatus.IMPORT_RUNNING,
    )
    StateStore(settings).update(
        lambda state: replace(
            state,
            videos={
                older.video_id: older,
                newest.video_id: newest,
            },
        )
    )
    save_run_record(
        RunRecord(
            run_id="run-1",
            started_at="2026-08-18T01:00:00+00:00",
            outcome=RunOutcome.COMPLETED,
            status=RunStatus.SUCCESS,
            playlist_url=settings.playlist_url,
        ),
        settings,
    )
    save_in_progress_run_record(
        InProgressRunRecord(
            run_id="run-2",
            started_at="2026-08-18T02:00:00+00:00",
            playlist_url=settings.playlist_url,
            pid=os.getpid(),
        ),
        settings,
    )
    scheduler = ScheduledTaskStatus(installed=True, enabled=True, state="Ready")
    monkeypatch.setattr(
        control,
        "get_scheduled_task_status",
        lambda value: scheduler,
    )
    monkeypatch.setattr(
        control,
        "latest_job",
        lambda kol_id, db_path=None: {
            "id": "job-2",
            "status": "running",
            "stage": "ingest",
        },
    )

    status = control.get_automation_status(settings, db_path=tmp_path / "selected.db")

    assert status.scheduler == scheduler
    assert status.latest_run.run_id == "run-1"
    assert status.latest_video == newest
    assert status.latest_import_job["id"] == "job-2"
    assert status.active_run.run_id == "run-2"
    assert status.active_pid_running is True
    assert status.errors == ()


def test_status_contains_independent_component_failures(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(
        control,
        "get_scheduled_task_status",
        lambda value: (_ for _ in ()).throw(RuntimeError("token=secret unavailable")),
    )
    monkeypatch.setattr(
        control,
        "latest_job",
        lambda kol_id, db_path=None: (_ for _ in ()).throw(OSError("import unavailable")),
    )

    status = control.get_automation_status(settings)

    assert status.latest_run is None
    assert status.latest_video is None
    assert {error.component for error in status.errors} == {"scheduler", "import"}
    assert all("secret" not in error.message for error in status.errors)


def test_launch_uses_argv_absolute_cwd_log_and_detached_options(tmp_path):
    settings = _settings(tmp_path)
    selected_db = tmp_path / "selected.db"
    calls = []

    def launcher(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(pid=4321)

    launched = control.launch_youtube_daily_process(
        settings,
        db_path=selected_db,
        launcher=launcher,
        executable=tmp_path / "python.exe",
        working_directory=tmp_path,
    )

    assert launched.launched is True
    assert launched.pid == 4321
    assert launched.cwd == tmp_path.resolve()
    assert launched.log_path.is_file()
    args, kwargs = calls[0]
    assert args == [
        str((tmp_path / "python.exe").resolve()),
        "-m",
        "distillation_kol.cli",
        "automate",
        "youtube-daily",
        "--db",
        str(selected_db.resolve()),
    ]
    assert kwargs["cwd"] == str(tmp_path.resolve())
    assert kwargs["stdout"].name == str(launched.log_path)
    assert kwargs["stdout"].closed is True
    assert kwargs["stderr"] == subprocess.STDOUT
    if os.name == "nt":
        assert kwargs["creationflags"] & subprocess.DETACHED_PROCESS
        assert kwargs["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
    else:
        assert kwargs["start_new_session"] is True


def test_launch_does_not_duplicate_live_active_marker(tmp_path):
    settings = _settings(tmp_path)
    marker = InProgressRunRecord(
        run_id="active-run",
        started_at="2026-08-18T02:00:00+00:00",
        playlist_url=settings.playlist_url,
        pid=os.getpid(),
    )
    save_in_progress_run_record(marker, settings)

    launched = control.launch_youtube_daily_process(
        settings,
        launcher=lambda *args, **kwargs: pytest.fail("must not launch"),
        working_directory=tmp_path,
    )

    assert launched.launched is False
    assert launched.reason == "active_marker"
    assert launched.pid == os.getpid()
    assert launched.active_run == marker


def test_launch_does_not_duplicate_held_coordinator_lock(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    real_lock = control.advisory_file_lock

    @contextmanager
    def fake_lock(path, message, **kwargs):
        if path.name == ".youtube-daily.lock":
            raise TimeoutError(message)
        with real_lock(path, message, **kwargs):
            yield

    monkeypatch.setattr(control, "advisory_file_lock", fake_lock)

    launched = control.launch_youtube_daily_process(
        settings,
        launcher=lambda *args, **kwargs: pytest.fail("must not launch"),
        working_directory=tmp_path,
    )

    assert launched.launched is False
    assert launched.reason == "coordinator_lock"


def test_launch_failure_is_safe_and_keeps_diagnostic_log(tmp_path):
    settings = _settings(tmp_path)

    def fail(args, **kwargs):
        raise OSError("token=secret process unavailable")

    with pytest.raises(AutomationLaunchError) as exc_info:
        control.launch_youtube_daily_process(
            settings,
            launcher=fail,
            working_directory=tmp_path,
        )

    assert "process unavailable" in str(exc_info.value)
    assert "secret" not in str(exc_info.value)
    logs = list(settings.logs_dir.glob("manual-launch-*.log"))
    assert len(logs) == 1
    assert logs[0].is_file()
