from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from distillation_kol import automation, cli, config
from distillation_kol.automation import (
    AutomationBrowserSetupResult,
    AutomationBrowserSetupStatus,
    AutomationStatus,
    AutomationStatusError,
    InProgressRunRecord,
    RunOutcome,
    RunRecord,
    RunStatus,
    ScheduledTaskStatus,
    VideoRecord,
    VideoStatus,
)


def _result(outcome, status, *, retryable=False, errors=()):
    return SimpleNamespace(
        outcome=outcome,
        status=status,
        retryable=retryable,
        selected_video_ids=("AAAAAAAAAAA",),
        downloaded_video_ids=("AAAAAAAAAAA",),
        import_job_id="job-1",
        errors=errors,
    )


def _settings(tmp_path):
    return config.load_automation_settings(
        {"DKOL_AUTOMATION_ROOT": str(tmp_path / "automation")},
        project_root=tmp_path,
    )


def test_youtube_daily_action_parser_passes_dry_run_and_database(monkeypatch, capsys):
    calls = []

    def run_once(*, dry_run, db_path):
        calls.append((dry_run, db_path))
        return _result(RunOutcome.COMPLETED, RunStatus.SUCCESS)

    monkeypatch.setattr(automation, "run_youtube_daily", run_once)

    assert cli.main(
        ["automate", "youtube-daily", "--dry-run", "--db", "selected.db"]
    ) == 0
    assert calls == [(True, "selected.db")]
    assert capsys.readouterr().out == (
        "youtube-daily: outcome=completed status=success retryable=false\n"
        "selected=AAAAAAAAAAA downloaded=AAAAAAAAAAA import_job=job-1 errors=0\n"
    )


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (
            _result(
                RunOutcome.CONFIGURATION_ERROR,
                RunStatus.FAILURE,
                retryable=False,
                errors=("bad setting",),
            ),
            2,
        ),
        (
            _result(
                RunOutcome.RETRYABLE_FAILURE,
                RunStatus.FAILURE,
                retryable=True,
                errors=("token=secret transient",),
            ),
            75,
        ),
        (
            _result(
                RunOutcome.COMPLETED_WITH_ERRORS,
                RunStatus.SUCCESS,
                retryable=False,
                errors=("one item failed",),
            ),
            0,
        ),
        (
            _result(
                RunOutcome.ALREADY_RUNNING,
                RunStatus.ALREADY_RUNNING,
            ),
            0,
        ),
    ],
)
def test_youtube_daily_action_exit_code_and_safe_summary(
    monkeypatch,
    capsys,
    result,
    expected,
):
    monkeypatch.setattr(automation, "run_youtube_daily", lambda **kwargs: result)

    assert cli.main(["automate", "youtube-daily"]) == expected
    captured = capsys.readouterr()
    assert f"outcome={result.outcome.value}" in captured.out
    assert f"retryable={str(result.retryable).lower()}" in captured.out
    assert "secret" not in captured.out


def test_youtube_daily_action_hides_unexpected_error(monkeypatch, capsys):
    def fail(**kwargs):
        raise RuntimeError("secret unexpected detail")

    monkeypatch.setattr(automation, "run_youtube_daily", fail)

    assert cli.main(["automate", "youtube-daily"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "youtube-daily: unexpected failure\n"
    assert "secret" not in captured.err


def test_setup_browser_cli_passes_timeout_and_prints_typed_result(
    tmp_path,
    monkeypatch,
    capsys,
):
    settings = _settings(tmp_path)
    calls = []
    result = AutomationBrowserSetupResult(
        video_id="AAAAAAAAAAA",
        title="Latest update",
        url="https://www.youtube.com/watch?v=AAAAAAAAAAA",
        waited_seconds=30,
        extension_version="0.9.1",
    )
    monkeypatch.setattr(config, "load_automation_settings", lambda: settings)
    monkeypatch.setattr(
        automation,
        "setup_automation_browser",
        lambda value, *, timeout_seconds, verify_only: calls.append(
            (value, timeout_seconds, verify_only)
        )
        or result,
    )

    assert cli.main(
        ["automate", "setup-browser", "--verify", "--timeout-minutes", "3"]
    ) == 0
    assert calls == [(settings, 180, True)]
    assert capsys.readouterr().out == (
        "setup-browser: ready video=AAAAAAAAAAA title=Latest update extension=0.9.1\n"
    )


def test_recover_download_cli_requires_explicit_identity_and_path(
    tmp_path,
    monkeypatch,
    capsys,
):
    source = tmp_path / "016a405b-1349-4608-af04-166f53279f2f"
    finalized = tmp_path / "JmAgOc0hTwQ_State title.mp4"
    calls = []
    monkeypatch.setattr(
        automation,
        "recover_anonymous_download",
        lambda path, video_id, title: calls.append((path, video_id, title)) or finalized,
    )

    assert cli.main(
        [
            "automate",
            "recover-download",
            "--path",
            str(source),
            "--video-id",
            "JmAgOc0hTwQ",
            "--title",
            "State title",
        ]
    ) == 0

    assert calls == [(source, "JmAgOc0hTwQ", "State title")]
    assert capsys.readouterr().out == (
        f"recover-download: finalized video=JmAgOc0hTwQ path={finalized}\n"
    )


def test_setup_browser_cli_prints_normal_edge_setup_instructions(
    tmp_path,
    monkeypatch,
    capsys,
):
    settings = _settings(tmp_path)
    result = AutomationBrowserSetupResult(
        status=AutomationBrowserSetupStatus.LAUNCHED,
        profile_dir=settings.edge_profile_dir,
        process_id=1234,
        reason_code="extension_not_installed",
    )
    monkeypatch.setattr(config, "load_automation_settings", lambda: settings)
    monkeypatch.setattr(
        automation,
        "setup_automation_browser",
        lambda value, *, timeout_seconds, verify_only: result,
    )

    assert cli.main(["automate", "setup-browser"]) == 0
    output = capsys.readouterr().out
    assert "launched normal Microsoft Edge pid=1234" in output
    assert "Install the Video downloader extension" in output
    assert "Sign in to YouTube" in output
    assert "confirm DOWNLOAD AS" in output
    assert "Close every window" in output
    assert "setup-browser` again" in output
    assert "`--verify`" in output


def test_setup_browser_cli_verify_reports_locked_profile(
    tmp_path,
    monkeypatch,
    capsys,
):
    settings = _settings(tmp_path)
    result = AutomationBrowserSetupResult(
        status=AutomationBrowserSetupStatus.PROFILE_LOCKED,
        profile_dir=settings.edge_profile_dir,
        reason_code="edge_profile_in_use",
    )
    monkeypatch.setattr(config, "load_automation_settings", lambda: settings)
    monkeypatch.setattr(
        automation,
        "setup_automation_browser",
        lambda value, *, timeout_seconds, verify_only: result,
    )

    assert cli.main(["automate", "setup-browser", "--verify"]) == 1
    output = capsys.readouterr().out
    assert "setup window active" in output
    assert "close the dedicated Edge window" in output


def test_install_task_calls_scheduler_and_prints_schedule(tmp_path, monkeypatch, capsys):
    settings = _settings(tmp_path)
    calls = []
    monkeypatch.setattr(config, "load_automation_settings", lambda: settings)
    monkeypatch.setattr(
        automation,
        "install_scheduled_task",
        lambda value, *, db_path=None: calls.append((value, db_path)),
    )

    assert cli.main(["automate", "install-task", "--db", "selected.db"]) == 0
    assert calls == [(settings, "selected.db")]
    output = capsys.readouterr().out
    assert f"name={settings.scheduler_task_name}" in output
    assert "start=10:00" in output
    assert "repeat=30m" in output


@pytest.mark.parametrize(
    ("removed", "text"),
    [(True, "removed"), (False, "already absent")],
)
def test_uninstall_task_is_idempotent(
    tmp_path,
    monkeypatch,
    capsys,
    removed,
    text,
):
    settings = _settings(tmp_path)
    monkeypatch.setattr(config, "load_automation_settings", lambda: settings)
    monkeypatch.setattr(
        automation,
        "uninstall_scheduled_task",
        lambda value: removed,
    )

    assert cli.main(["automate", "uninstall-task"]) == 0
    assert text in capsys.readouterr().out


def test_automation_status_prints_typed_scheduler_run_video_import_and_pid(
    tmp_path,
    monkeypatch,
    capsys,
):
    settings = _settings(tmp_path)
    scheduler = ScheduledTaskStatus(
        installed=True,
        enabled=True,
        state="Ready",
        next_run_time=datetime(2026, 8, 19, 10, 0),
        last_run_time=datetime(2026, 8, 18, 10, 0),
        last_result=0,
    )
    run = RunRecord(
        run_id="run-1",
        started_at="2026-08-18T02:00:00+00:00",
        outcome=RunOutcome.COMPLETED,
        status=RunStatus.SUCCESS,
    )
    video = VideoRecord(
        video_id="AAAAAAAAAAA",
        title="Daily update",
        url="https://www.youtube.com/watch?v=AAAAAAAAAAA",
        first_seen_at="2026-08-18T02:00:00+00:00",
        download_status=VideoStatus.DOWNLOADED,
        import_job_id="job-1",
        final_status=VideoStatus.IMPORT_RUNNING,
    )
    active = InProgressRunRecord(
        run_id="run-2",
        started_at="2026-08-18T03:00:00+00:00",
        playlist_url=settings.playlist_url,
        pid=1234,
    )
    typed_status = AutomationStatus(
        settings=settings,
        scheduler=scheduler,
        latest_run=run,
        latest_video=video,
        latest_import_job={"id": "job-1", "status": "running", "stage": "ingest"},
        active_run=active,
        active_pid_running=True,
    )
    calls = []
    monkeypatch.setattr(config, "load_automation_settings", lambda: settings)
    monkeypatch.setattr(
        automation,
        "get_automation_status",
        lambda value, *, db_path=None: calls.append((value, db_path)) or typed_status,
    )

    assert cli.main(["automate", "status", "--db", "selected.db"]) == 0
    assert calls == [(settings, "selected.db")]
    output = capsys.readouterr().out
    assert "scheduler: installed=true enabled=true state=Ready" in output
    assert "latest-run: started=2026-08-18T02:00:00+00:00 outcome=completed" in output
    assert "latest-video: id=AAAAAAAAAAA title=Daily update download=downloaded" in output
    assert "latest-import: id=job-1 status=running stage=ingest" in output
    assert "active-run: id=run-2 pid=1234 running=true" in output


def test_automation_status_contains_component_errors_and_returns_nonzero(
    tmp_path,
    monkeypatch,
    capsys,
):
    settings = _settings(tmp_path)
    typed_status = AutomationStatus(
        settings=settings,
        scheduler=None,
        latest_run=None,
        latest_video=None,
        latest_import_job=None,
        active_run=None,
        active_pid_running=None,
        errors=(
            AutomationStatusError(
                component="scheduler",
                message="token=secret scheduler unavailable",
            ),
        ),
    )
    monkeypatch.setattr(config, "load_automation_settings", lambda: settings)
    monkeypatch.setattr(
        automation,
        "get_automation_status",
        lambda value, *, db_path=None: typed_status,
    )

    assert cli.main(["automate", "status"]) == 1
    captured = capsys.readouterr()
    assert "scheduler: unavailable" in captured.out
    assert "status-error[scheduler]=token=<redacted> scheduler unavailable" in captured.err
    assert "secret" not in captured.err
