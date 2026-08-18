from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from distillation_kol import config
from distillation_kol.automation import (
    AutomationLaunchError,
    InProgressRunRecord,
    LaunchCleanupError,
    RunOutcome,
    RunRecord,
    RunStatus,
    ScheduledTaskStatus,
    StateStore,
    VideoRecord,
    VideoStatus,
)
from distillation_kol.automation import control
from distillation_kol.automation.launch_handoff import (
    LAUNCH_STARTUP_GRACE_SECONDS,
    LAUNCH_TOKEN_ENV,
    LaunchMarker,
    LaunchMarkerError,
    launch_marker_path,
    load_launch_cleanup_markers,
    load_launch_marker,
    save_launch_marker,
)
from distillation_kol.automation.state import (
    save_in_progress_run_record,
    save_run_record,
)


def _settings(tmp_path):
    return config.load_automation_settings(
        {"DKOL_AUTOMATION_ROOT": str(tmp_path / "automation")},
        project_root=tmp_path,
    )


def _make_coordinator_lock_held(monkeypatch):
    real_lock = control.advisory_file_lock

    @contextmanager
    def fake_lock(path, message, **kwargs):
        if path.name == ".youtube-daily.lock":
            raise TimeoutError(message)
        with real_lock(path, message, **kwargs):
            yield

    monkeypatch.setattr(control, "advisory_file_lock", fake_lock)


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
    _make_coordinator_lock_held(monkeypatch)

    status = control.get_automation_status(settings, db_path=tmp_path / "selected.db")

    assert status.scheduler == scheduler
    assert status.latest_run.run_id == "run-1"
    assert status.latest_video == newest
    assert status.latest_import_job["id"] == "job-2"
    assert status.active_run.run_id == "run-2"
    assert status.active_pid_running is True
    assert status.errors == ()


def test_status_reports_held_coordinator_lock_when_marker_is_missing(
    tmp_path,
    monkeypatch,
):
    settings = _settings(tmp_path)
    monkeypatch.setattr(control, "get_scheduled_task_status", lambda value: None)
    monkeypatch.setattr(control, "latest_job", lambda kol_id, db_path=None: None)
    _make_coordinator_lock_held(monkeypatch)

    status = control.get_automation_status(settings)

    assert status.active_run is None
    assert status.active_pid_running is True
    assert status.errors == ()


def test_status_removes_stale_marker_when_coordinator_lock_is_free(
    tmp_path,
    monkeypatch,
):
    settings = _settings(tmp_path)
    save_in_progress_run_record(
        InProgressRunRecord(
            run_id="stale-run",
            started_at="2026-08-18T02:00:00+00:00",
            playlist_url=settings.playlist_url,
            pid=os.getpid(),
        ),
        settings,
    )
    monkeypatch.setattr(control, "get_scheduled_task_status", lambda value: None)
    monkeypatch.setattr(control, "latest_job", lambda kol_id, db_path=None: None)

    status = control.get_automation_status(settings)

    assert status.active_run is None
    assert status.active_pid_running is False
    assert not list(settings.runs_dir.glob("*.in-progress.json"))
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


def test_launch_uses_argv_absolute_cwd_log_and_detached_options(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    selected_db = tmp_path / "selected.db"
    calls = []
    monkeypatch.setenv("DKOL_TEST_SECRET", "do-not-persist")
    monkeypatch.setattr(
        control,
        "_process_creation_identity",
        lambda pid, process=None: f"test-creation:{pid}",
    )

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
    marker = load_launch_marker(settings)
    assert marker is not None
    assert marker.child_pid == 4321
    assert len(marker.token) == 32
    assert datetime.fromisoformat(marker.created_at).tzinfo is not None
    assert marker.expected_command == (
        "distillation_kol.cli",
        "automate",
        "youtube-daily",
    )
    assert marker.expected_db == str(selected_db.resolve())
    assert marker.child_creation_identity == "test-creation:4321"
    assert kwargs["env"][LAUNCH_TOKEN_ENV] == marker.token
    marker_text = launch_marker_path(settings).read_text(encoding="utf-8")
    assert "do-not-persist" not in marker_text
    if os.name == "nt":
        assert kwargs["creationflags"] & subprocess.DETACHED_PROCESS
        assert kwargs["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
    else:
        assert kwargs["start_new_session"] is True


def test_concurrent_launches_spawn_exactly_one_process(tmp_path):
    settings = _settings(tmp_path)
    start = threading.Barrier(3)
    calls_lock = threading.Lock()
    popen_calls = 0

    def launcher(args, **kwargs):
        nonlocal popen_calls
        with calls_lock:
            popen_calls += 1
        return SimpleNamespace(pid=os.getpid())

    def launch():
        start.wait()
        return control.launch_youtube_daily_process(
            settings,
            launcher=launcher,
            working_directory=tmp_path,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(launch) for _ in range(2)]
        start.wait()
        results = [future.result(timeout=5) for future in futures]

    assert popen_calls == 1
    assert sorted(result.launched for result in results) == [False, True]
    not_launched = next(result for result in results if not result.launched)
    assert not_launched.reason == "launch_marker"
    assert not_launched.pid == os.getpid()


def test_launch_replaces_stale_marker_even_when_pid_was_reused(tmp_path):
    settings = _settings(tmp_path)
    stale_token = "a" * 32
    save_launch_marker(
        LaunchMarker(
            token=stale_token,
            child_pid=os.getpid(),
            created_at=(
                datetime.now(timezone.utc)
                - timedelta(seconds=LAUNCH_STARTUP_GRACE_SECONDS + 1)
            ).isoformat(),
            expected_command=("distillation_kol.cli", "automate", "youtube-daily"),
            expected_db=str((tmp_path / "old.db").resolve()),
        ),
        settings,
    )

    launched = control.launch_youtube_daily_process(
        settings,
        launcher=lambda *args, **kwargs: SimpleNamespace(pid=4321),
        working_directory=tmp_path,
    )

    marker = load_launch_marker(settings)
    assert launched.launched is True
    assert marker is not None
    assert marker.token != stale_token
    assert marker.child_pid == 4321


def test_launch_replaces_fresh_marker_for_dead_child(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    dead_token = "b" * 32
    save_launch_marker(
        LaunchMarker(
            token=dead_token,
            child_pid=987654,
            created_at=datetime.now(timezone.utc).isoformat(),
            expected_command=("distillation_kol.cli", "automate", "youtube-daily"),
            expected_db=str((tmp_path / "old.db").resolve()),
        ),
        settings,
    )
    monkeypatch.setattr(control, "_pid_running", lambda pid: pid != 987654)

    launched = control.launch_youtube_daily_process(
        settings,
        launcher=lambda *args, **kwargs: SimpleNamespace(pid=4321),
        working_directory=tmp_path,
    )

    marker = load_launch_marker(settings)
    assert launched.launched is True
    assert marker is not None
    assert marker.token != dead_token
    assert marker.child_pid == 4321


def test_launch_replaces_fresh_marker_when_pid_creation_identity_was_reused(
    tmp_path,
):
    settings = _settings(tmp_path)
    current_identity = control._process_creation_identity(os.getpid())
    assert current_identity is not None
    stale_token = "e" * 32
    save_launch_marker(
        LaunchMarker(
            token=stale_token,
            child_pid=os.getpid(),
            created_at=datetime.now(timezone.utc).isoformat(),
            expected_command=("distillation_kol.cli", "automate", "youtube-daily"),
            expected_db=str((tmp_path / "old.db").resolve()),
            child_creation_identity=f"{current_identity}-previous",
        ),
        settings,
    )

    launched = control.launch_youtube_daily_process(
        settings,
        launcher=lambda *args, **kwargs: SimpleNamespace(pid=4321),
        working_directory=tmp_path,
    )

    marker = load_launch_marker(settings)
    assert launched.launched is True
    assert marker is not None
    assert marker.token != stale_token


def test_launch_does_not_duplicate_live_active_marker(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    marker = InProgressRunRecord(
        run_id="active-run",
        started_at="2026-08-18T02:00:00+00:00",
        playlist_url=settings.playlist_url,
        pid=os.getpid(),
    )
    save_in_progress_run_record(marker, settings)
    save_launch_marker(
        LaunchMarker(
            token="d" * 32,
            child_pid=os.getpid(),
            created_at=datetime.now(timezone.utc).isoformat(),
            expected_command=("distillation_kol.cli", "automate", "youtube-daily"),
            expected_db=str((tmp_path / "selected.db").resolve()),
        ),
        settings,
    )
    _make_coordinator_lock_held(monkeypatch)

    launched = control.launch_youtube_daily_process(
        settings,
        launcher=lambda *args, **kwargs: pytest.fail("must not launch"),
        working_directory=tmp_path,
    )

    assert launched.launched is False
    assert launched.reason == "active_marker"
    assert launched.pid == os.getpid()
    assert launched.active_run == marker
    assert load_launch_marker(settings) is None


def test_launch_reconciles_live_pid_marker_when_coordinator_lock_is_free(tmp_path):
    settings = _settings(tmp_path)
    save_in_progress_run_record(
        InProgressRunRecord(
            run_id="stale-reused-run",
            started_at="2026-08-18T02:00:00+00:00",
            playlist_url=settings.playlist_url,
            pid=os.getpid(),
        ),
        settings,
    )

    launched = control.launch_youtube_daily_process(
        settings,
        launcher=lambda *args, **kwargs: SimpleNamespace(pid=4321),
        working_directory=tmp_path,
    )

    assert launched.launched is True
    assert launched.pid == 4321
    assert not list(settings.runs_dir.glob("*.in-progress.json"))


def test_launch_does_not_duplicate_held_coordinator_lock(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    _make_coordinator_lock_held(monkeypatch)

    launched = control.launch_youtube_daily_process(
        settings,
        launcher=lambda *args, **kwargs: pytest.fail("must not launch"),
        working_directory=tmp_path,
    )

    assert launched.launched is False
    assert launched.reason == "coordinator_lock"
    assert launched.pid is None


def test_launch_failure_is_safe_and_keeps_diagnostic_log(tmp_path):
    settings = _settings(tmp_path)
    save_launch_marker(
        LaunchMarker(
            token="c" * 32,
            child_pid=os.getpid(),
            created_at=(
                datetime.now(timezone.utc)
                - timedelta(seconds=LAUNCH_STARTUP_GRACE_SECONDS + 1)
            ).isoformat(),
            expected_command=("distillation_kol.cli", "automate", "youtube-daily"),
            expected_db=str((tmp_path / "old.db").resolve()),
        ),
        settings,
    )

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
    assert load_launch_marker(settings) is None


@pytest.mark.parametrize(
    "marker_error",
    [
        LaunchMarkerError("token=secret domain marker unavailable"),
        OSError("token=secret filesystem marker unavailable"),
    ],
    ids=["domain-error", "unexpected-oserror"],
)
def test_marker_failure_stops_exact_child_before_next_launch(
    tmp_path,
    monkeypatch,
    marker_error,
):
    settings = _settings(tmp_path)
    real_save_launch_marker = control.save_launch_marker
    save_lock = threading.Lock()
    save_calls = 0
    launch_lock = threading.Lock()
    launch_calls = 0
    log_handles = []
    process_calls = []
    shutdown_waiting = threading.Event()
    release_shutdown = threading.Event()
    child_killed = threading.Event()
    second_started = threading.Event()
    second_launcher_called = threading.Event()
    second_launch_overlapped = []

    class HungProcess:
        pid = 4321

        def terminate(self):
            process_calls.append("terminate")

        def wait(self, *, timeout):
            process_calls.append(("wait", timeout))
            if not child_killed.is_set():
                shutdown_waiting.set()
                release_shutdown.wait(timeout=2)
                raise subprocess.TimeoutExpired("youtube-daily", timeout)
            return 0

        def kill(self):
            process_calls.append("kill")
            child_killed.set()

    def launcher(args, **kwargs):
        nonlocal launch_calls
        with launch_lock:
            launch_calls += 1
            call_number = launch_calls
        log_handles.append(kwargs["stdout"])
        if call_number == 1:
            return HungProcess()
        second_launch_overlapped.append(not child_killed.is_set())
        second_launcher_called.set()
        return SimpleNamespace(pid=os.getpid())

    def flaky_save(marker, launch_settings):
        nonlocal save_calls
        with save_lock:
            save_calls += 1
            call_number = save_calls
        if call_number == 1:
            raise marker_error
        return real_save_launch_marker(marker, launch_settings)

    monkeypatch.setattr(control, "save_launch_marker", flaky_save)

    def launch_again():
        second_started.set()
        return control.launch_youtube_daily_process(
            settings,
            launcher=launcher,
            working_directory=tmp_path,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            control.launch_youtube_daily_process,
            settings,
            launcher=launcher,
            working_directory=tmp_path,
        )
        assert shutdown_waiting.wait(timeout=2)
        second = pool.submit(launch_again)
        assert second_started.wait(timeout=2)
        launched_during_shutdown = second_launcher_called.wait(timeout=0.1)
        release_shutdown.set()
        first_error = first.exception(timeout=5)
        second_result = second.result(timeout=5)

    assert isinstance(first_error, AutomationLaunchError)
    assert "marker unavailable" in str(first_error)
    assert "secret" not in str(first_error)
    assert launched_during_shutdown is False
    assert second_launch_overlapped == [False]
    assert process_calls == [
        "terminate",
        ("wait", 5),
        "kill",
        ("wait", 5),
    ]
    assert all(handle.closed for handle in log_handles)
    assert second_result.launched is True
    assert second_result.pid == os.getpid()
    marker = load_launch_marker(settings)
    assert marker is not None
    assert marker.child_pid == os.getpid()


@pytest.mark.skipif(os.name != "nt", reason="Windows process-handle behavior")
def test_pid_running_is_false_for_exited_child_with_open_handle():
    child = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    child.wait(timeout=5)

    assert child._handle is not None
    assert control._pid_running(child.pid) is False


def test_failed_cleanup_persists_emergency_marker_blocks_and_clears(
    tmp_path,
    monkeypatch,
):
    settings = _settings(tmp_path)
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    calls = []

    class UnstoppableProcess:
        pid = child.pid

        def terminate(self):
            calls.append("terminate")
            raise OSError("terminate failed")

        def wait(self, *, timeout):
            calls.append(("wait", timeout))
            raise subprocess.TimeoutExpired("youtube-daily", timeout)

        def kill(self):
            calls.append("kill")
            raise OSError("kill failed")

        def poll(self):
            return child.poll()

    process = UnstoppableProcess()
    real_save_launch_marker = control.save_launch_marker
    save_calls = 0

    def fail_first_marker_save(marker, launch_settings):
        nonlocal save_calls
        save_calls += 1
        if save_calls == 1:
            raise LaunchMarkerError("handoff storage failed")
        return real_save_launch_marker(marker, launch_settings)

    monkeypatch.setattr(control, "save_launch_marker", fail_first_marker_save)

    try:
        with pytest.raises(LaunchCleanupError) as exc_info:
            control.launch_youtube_daily_process(
                settings,
                launcher=lambda *args, **kwargs: process,
                working_directory=tmp_path,
            )

        assert "durable emergency marker" in str(exc_info.value)
        markers = load_launch_cleanup_markers(settings)
        assert len(markers) == 1
        _, marker = markers[0]
        assert marker.pid == child.pid
        assert marker.creation_identity
        assert marker.cleanup_failed is True
        assert len(marker.token) == 32
        assert datetime.fromisoformat(marker.timestamp).tzinfo is not None
        marker_payload = json.loads(markers[0][0].read_text(encoding="utf-8"))
        assert {
            "pid",
            "creation_identity",
            "token",
            "cleanup_failed",
            "timestamp",
        } <= marker_payload.keys()
        assert calls == [
            "terminate",
            ("wait", 5),
            "kill",
            ("wait", 5),
        ]

        with pytest.raises(LaunchCleanupError, match="still active"):
            control.launch_youtube_daily_process(
                settings,
                launcher=lambda *args, **kwargs: pytest.fail("must not launch"),
                working_directory=tmp_path,
            )

        child.kill()
        child.wait(timeout=5)
        launched = control.launch_youtube_daily_process(
            settings,
            launcher=lambda *args, **kwargs: SimpleNamespace(pid=4321),
            working_directory=tmp_path,
        )

        assert launched.launched is True
        assert load_launch_cleanup_markers(settings) == ()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_cleanup_marker_persistence_failure_quarantines_exact_process(
    tmp_path,
    monkeypatch,
):
    settings = _settings(tmp_path)
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    class UnstoppableProcess:
        pid = child.pid

        def terminate(self):
            raise OSError("terminate failed")

        def wait(self, *, timeout):
            raise subprocess.TimeoutExpired("youtube-daily", timeout)

        def kill(self):
            raise OSError("kill failed")

        def poll(self):
            return child.poll()

    process = UnstoppableProcess()
    real_save_launch_marker = control.save_launch_marker
    save_calls = 0

    def fail_first_marker_save(marker, launch_settings):
        nonlocal save_calls
        save_calls += 1
        if save_calls == 1:
            raise LaunchMarkerError("handoff storage failed")
        return real_save_launch_marker(marker, launch_settings)

    def fail_cleanup_marker_save(marker, launch_settings):
        raise LaunchMarkerError("primary and fallback storage failed")

    monkeypatch.setattr(control, "save_launch_marker", fail_first_marker_save)
    monkeypatch.setattr(
        control,
        "save_launch_cleanup_marker",
        fail_cleanup_marker_save,
    )

    try:
        with pytest.raises(LaunchCleanupError, match="CRITICAL"):
            control.launch_youtube_daily_process(
                settings,
                launcher=lambda *args, **kwargs: process,
                working_directory=tmp_path,
            )

        assert control._QUARANTINED_PROCESSES
        with pytest.raises(LaunchCleanupError, match="quarantined"):
            control.launch_youtube_daily_process(
                settings,
                launcher=lambda *args, **kwargs: pytest.fail("must not launch"),
                working_directory=tmp_path,
            )

        child.kill()
        child.wait(timeout=5)
        launched = control.launch_youtube_daily_process(
            settings,
            launcher=lambda *args, **kwargs: SimpleNamespace(pid=4321),
            working_directory=tmp_path,
        )

        assert launched.launched is True
        assert control._QUARANTINED_PROCESSES == {}
    finally:
        control._QUARANTINED_PROCESSES.clear()
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
