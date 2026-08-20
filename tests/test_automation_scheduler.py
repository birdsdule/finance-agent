from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

from distillation_kol import config
from distillation_kol.automation import scheduler

TASK_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"
NS = {"task": TASK_NAMESPACE}
USER_SID = "S-1-5-21-1000-2000-3000-1001"


def _settings(tmp_path, **overrides):
    settings = config.load_automation_settings(
        {"DKOL_AUTOMATION_ROOT": str(tmp_path / "automation")},
        project_root=tmp_path,
    )
    return replace(settings, **overrides)


def _parse(xml_text):
    return ElementTree.fromstring(xml_text)


def _find_text(root, path):
    element = root.find(path, NS)
    assert element is not None
    return element.text


def _completed(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_task_xml_uses_v14_namespace_and_includes_final_daily_opportunity(tmp_path):
    settings = _settings(tmp_path)

    root = _parse(
        scheduler.generate_scheduled_task_xml(
            settings,
            now=datetime(2026, 8, 18, 9, 45),
            user_sid=USER_SID,
        )
    )

    assert root.tag == f"{{{TASK_NAMESPACE}}}Task"
    assert root.attrib["version"] == "1.4"
    triggers = root.findall("task:Triggers/task:CalendarTrigger", NS)
    assert len(triggers) == 1
    trigger = triggers[0]
    assert _find_text(trigger, "task:StartBoundary") == "2026-08-18T10:00:00"
    assert _find_text(trigger, "task:Repetition/task:Interval") == "PT30M"
    assert _find_text(trigger, "task:Repetition/task:Duration") == "PT4H"
    assert _find_text(trigger, "task:Repetition/task:StopAtDurationEnd") == "false"
    assert _find_text(trigger, "task:ScheduleByDay/task:DaysInterval") == "1"
    assert _find_text(trigger, "task:Enabled") == "true"


def test_task_xml_preserves_local_utc_offset_for_unified_scheduler(tmp_path):
    local_tz = timezone(timedelta(hours=8))
    root = _parse(
        scheduler.generate_scheduled_task_xml(
            _settings(tmp_path),
            now=datetime(2026, 8, 20, 9, 45, tzinfo=local_tz),
            user_sid=USER_SID,
        )
    )

    assert _find_text(
        root,
        "task:Triggers/task:CalendarTrigger/task:StartBoundary",
    ) == "2026-08-20T10:00:00+08:00"


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 8, 18, 9, 59, 59), "2026-08-18T10:00:00"),
        (datetime(2026, 8, 18, 10, 0), "2026-08-18T10:00:00"),
        (datetime(2026, 8, 18, 10, 0, 1), "2026-08-18T10:00:00"),
        (datetime(2026, 8, 18, 13, 59), "2026-08-18T10:00:00"),
        (datetime(2026, 8, 18, 14, 0), "2026-08-18T10:00:00"),
        (datetime(2026, 8, 18, 14, 0, 1), "2026-08-19T10:00:00"),
        (datetime(2026, 8, 18, 15, 0), "2026-08-19T10:00:00"),
    ],
)
def test_task_xml_chooses_safe_local_start_boundary(tmp_path, now, expected):
    root = _parse(
        scheduler.generate_scheduled_task_xml(
            _settings(tmp_path),
            now=now,
            user_sid=USER_SID,
        )
    )

    assert _find_text(
        root,
        "task:Triggers/task:CalendarTrigger/task:StartBoundary",
    ) == expected


def test_task_xml_adds_daily_end_trigger_when_interval_does_not_land_on_end(tmp_path):
    settings = _settings(
        tmp_path,
        daily_start=datetime.strptime("08:05", "%H:%M").time(),
        daily_end=datetime.strptime("17:45", "%H:%M").time(),
        repeat_minutes=15,
    )

    root = _parse(
        scheduler.generate_scheduled_task_xml(
            settings,
            now=datetime(2026, 8, 18, 7, 0),
            user_sid=USER_SID,
        )
    )

    triggers = root.findall("task:Triggers/task:CalendarTrigger", NS)
    assert len(triggers) == 2
    assert _find_text(triggers[0], "task:Repetition/task:Interval") == "PT15M"
    assert _find_text(triggers[0], "task:Repetition/task:Duration") == "PT9H30M"
    assert _find_text(triggers[1], "task:StartBoundary") == "2026-08-18T17:45:00"
    assert triggers[1].find("task:Repetition", NS) is None


def test_task_xml_sets_interactive_least_privilege_principal_and_safe_settings(tmp_path):
    root = _parse(
        scheduler.generate_scheduled_task_xml(
            _settings(tmp_path),
            now=datetime(2026, 8, 18, 9, 0),
            user_sid=USER_SID,
        )
    )

    principal = root.find("task:Principals/task:Principal", NS)
    assert principal is not None
    assert principal.attrib["id"] == "Author"
    assert _find_text(principal, "task:UserId") == USER_SID
    assert _find_text(principal, "task:LogonType") == "InteractiveToken"
    assert _find_text(principal, "task:RunLevel") == "LeastPrivilege"

    settings = root.find("task:Settings", NS)
    assert settings is not None
    assert _find_text(settings, "task:StartWhenAvailable") == "true"
    assert _find_text(settings, "task:WakeToRun") == "true"
    assert _find_text(settings, "task:MultipleInstancesPolicy") == "IgnoreNew"
    assert _find_text(settings, "task:Enabled") == "true"
    assert _find_text(settings, "task:ExecutionTimeLimit") == "PT2H"
    assert _find_text(settings, "task:DisallowStartIfOnBatteries") == "false"
    assert _find_text(settings, "task:StopIfGoingOnBatteries") == "false"


def test_task_xml_uses_absolute_python_working_directory_and_escaped_description(
    tmp_path,
):
    executable = (tmp_path / "Python & Tools" / "python.exe").resolve()
    working_directory = (tmp_path / "Project & Data").resolve()
    settings = _settings(
        tmp_path,
        scheduler_task_name='Daily <KOL> & "YouTube"',
        playlist_url="https://www.youtube.com/playlist?list=PL123&label=KOL%20%26%20News",
    )

    xml_text = scheduler.generate_scheduled_task_xml(
        settings,
        now=datetime(2026, 8, 18, 9, 0),
        user_sid=USER_SID,
        executable=executable,
        working_directory=working_directory,
    )
    root = _parse(xml_text)

    assert "&lt;KOL&gt;" in xml_text
    assert "&amp;" in xml_text
    assert str(executable).replace("&", "&amp;") in xml_text
    assert str(working_directory).replace("&", "&amp;") in xml_text
    description = _find_text(root, "task:RegistrationInfo/task:Description")
    assert settings.scheduler_task_name in description
    assert settings.playlist_url in description
    assert "Distillation KOL" in description
    assert _find_text(root, "task:Actions/task:Exec/task:Command") == str(executable)
    assert (
        _find_text(root, "task:Actions/task:Exec/task:Arguments")
        == "-m distillation_kol.cli automate youtube-daily"
    )
    assert _find_text(
        root,
        "task:Actions/task:Exec/task:WorkingDirectory",
    ) == str(working_directory)


def test_task_xml_embeds_selected_database_with_windows_safe_quoting(tmp_path):
    selected_db = tmp_path / "Data Files" / "selected dkol.db"

    root = _parse(
        scheduler.generate_scheduled_task_xml(
            _settings(tmp_path),
            now=datetime(2026, 8, 18, 9, 0),
            user_sid=USER_SID,
            db_path=selected_db,
        )
    )

    arguments = _find_text(root, "task:Actions/task:Exec/task:Arguments")
    assert arguments == subprocess.list2cmdline(
        [
            "-m",
            "distillation_kol.cli",
            "automate",
            "youtube-daily",
            "--db",
            str(selected_db.resolve()),
        ]
    )


def test_generate_task_xml_loads_automation_settings_lazily(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    calls = []

    def fake_load():
        calls.append(True)
        return settings

    monkeypatch.setattr(scheduler.config, "load_automation_settings", fake_load)

    assert calls == []
    scheduler.generate_scheduled_task_xml(
        now=datetime(2026, 8, 18, 9, 0),
        user_sid=USER_SID,
    )
    assert calls == [True]


def test_install_registers_xml_from_stdin_with_safe_task_name(
    tmp_path,
    monkeypatch,
):
    task_name = "Daily '; throw 'injected' # & KOL"
    settings = _settings(tmp_path, scheduler_task_name=task_name)
    calls = []

    monkeypatch.setattr(scheduler.sys, "platform", "win32")
    monkeypatch.setattr(scheduler, "_current_user_sid", lambda: USER_SID)

    def runner(args, **kwargs):
        calls.append((args, kwargs))
        return _completed(stdout="SUCCESS")

    scheduler.install_scheduled_task(
        settings,
        now=datetime(2026, 8, 18, 9, 0),
        runner=runner,
    )

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert Path(args[0]).name.casefold() == "powershell.exe"
    assert "-NoProfile" in args
    assert "-NonInteractive" in args
    assert "Register-ScheduledTask" in args[-1]
    assert all(task_name not in argument for argument in args)
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    assert kwargs["check"] is False
    assert kwargs["encoding"] == "utf-8"
    assert kwargs["env"]["DKOL_SCHEDULER_TASK_NAME"] == task_name
    assert kwargs["timeout"] > 0
    assert "Daily '; throw 'injected' # &amp; KOL" in kwargs["input"]
    root = _parse(kwargs["input"])
    assert (
        _find_text(root, "task:Actions/task:Exec/task:Arguments")
        == "-m distillation_kol.cli automate youtube-daily"
    )
    assert list(tmp_path.rglob("*.xml")) == []


def test_install_passes_selected_database_to_registered_action(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    selected_db = tmp_path / "selected.db"
    calls = []

    monkeypatch.setattr(scheduler.sys, "platform", "win32")
    monkeypatch.setattr(scheduler, "_current_user_sid", lambda: USER_SID)

    def runner(args, **kwargs):
        calls.append((args, kwargs))
        return _completed(stdout="SUCCESS")

    scheduler.install_scheduled_task(
        settings,
        db_path=selected_db,
        runner=runner,
    )

    root = _parse(calls[0][1]["input"])
    assert "--db" in _find_text(root, "task:Actions/task:Exec/task:Arguments")
    assert str(selected_db.resolve()) in _find_text(
        root,
        "task:Actions/task:Exec/task:Arguments",
    )


def test_install_failure_reports_safe_output(tmp_path, monkeypatch):
    settings = _settings(tmp_path)

    monkeypatch.setattr(scheduler.sys, "platform", "win32")
    monkeypatch.setattr(scheduler, "_current_user_sid", lambda: USER_SID)

    def runner(args, **kwargs):
        assert kwargs["input"].startswith("<Task ")
        assert "encoding=" not in kwargs["input"]
        return _completed(
            returncode=5,
            stdout="registration denied\x00",
            stderr="access denied",
        )

    with pytest.raises(scheduler.SchedulerError) as exc_info:
        scheduler.install_scheduled_task(settings, runner=runner)

    assert exc_info.value.stdout == "registration denied?"
    assert exc_info.value.stderr == "access denied"
    assert "does not request elevation" in str(exc_info.value)
    assert "interactive Windows user session" in str(exc_info.value)


def test_install_runner_process_failure_is_scheduler_error(tmp_path, monkeypatch):
    settings = _settings(tmp_path)

    monkeypatch.setattr(scheduler.sys, "platform", "win32")
    monkeypatch.setattr(scheduler, "_current_user_sid", lambda: USER_SID)

    def runner(args, **kwargs):
        raise OSError("scheduler unavailable")

    with pytest.raises(scheduler.SchedulerError, match="could not be started"):
        scheduler.install_scheduled_task(settings, runner=runner)


def test_install_runner_timeout_is_scheduler_error(tmp_path, monkeypatch):
    settings = _settings(tmp_path)

    monkeypatch.setattr(scheduler.sys, "platform", "win32")
    monkeypatch.setattr(scheduler, "_current_user_sid", lambda: USER_SID)

    def runner(args, **kwargs):
        raise subprocess.TimeoutExpired(
            args,
            kwargs["timeout"],
            output="partial output",
            stderr="registration hung",
        )

    with pytest.raises(scheduler.SchedulerError, match="timed out") as exc_info:
        scheduler.install_scheduled_task(settings, runner=runner)

    assert exc_info.value.stdout == "partial output"
    assert exc_info.value.stderr == "registration hung"


def test_uninstall_missing_task_is_idempotent(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    calls = []

    monkeypatch.setattr(scheduler.sys, "platform", "win32")

    def runner(args, **kwargs):
        calls.append((args, kwargs))
        return _completed(stdout='{"Installed":false}')

    assert scheduler.uninstall_scheduled_task(settings, runner=runner) is False
    assert len(calls) == 1
    assert Path(calls[0][0][0]).name.casefold() == "powershell.exe"


def test_uninstall_deletes_installed_task_without_touching_automation_data(
    tmp_path,
    monkeypatch,
):
    settings = _settings(tmp_path)
    settings.root.mkdir(parents=True)
    state_path = settings.root / "keep-me.json"
    state_path.write_text("state", encoding="utf-8")
    calls = []

    monkeypatch.setattr(scheduler.sys, "platform", "win32")

    def runner(args, **kwargs):
        calls.append((args, kwargs))
        if Path(args[0]).name.casefold() == "powershell.exe":
            return _completed(
                stdout=json.dumps(
                    {
                        "Installed": True,
                        "Enabled": True,
                        "State": "Ready",
                        "NextRunTime": None,
                        "LastRunTime": None,
                        "LastResult": 0,
                    }
                )
            )
        return _completed(stdout="SUCCESS")

    assert scheduler.uninstall_scheduled_task(settings, runner=runner) is True
    assert Path(calls[1][0][0]).name.casefold() == "schtasks.exe"
    assert calls[1][0][1:] == [
        "/Delete",
        "/TN",
        settings.scheduler_task_name,
        "/F",
    ]
    assert state_path.read_text(encoding="utf-8") == "state"


def test_uninstall_failure_raises_scheduler_error(tmp_path, monkeypatch):
    settings = _settings(tmp_path)

    monkeypatch.setattr(scheduler.sys, "platform", "win32")

    def runner(args, **kwargs):
        if Path(args[0]).name.casefold() == "powershell.exe":
            return _completed(
                stdout=json.dumps(
                    {
                        "Installed": True,
                        "Enabled": True,
                        "State": "Ready",
                        "NextRunTime": None,
                        "LastRunTime": None,
                        "LastResult": 0,
                    }
                )
            )
        return _completed(returncode=1, stderr="delete failed")

    with pytest.raises(scheduler.SchedulerError) as exc_info:
        scheduler.uninstall_scheduled_task(settings, runner=runner)

    assert exc_info.value.stderr == "delete failed"


def test_uninstall_treats_task_disappearing_during_delete_as_missing(
    tmp_path,
    monkeypatch,
):
    settings = _settings(tmp_path)
    status_queries = 0

    monkeypatch.setattr(scheduler.sys, "platform", "win32")

    def runner(args, **kwargs):
        nonlocal status_queries
        if Path(args[0]).name.casefold() == "powershell.exe":
            status_queries += 1
            if status_queries == 1:
                return _completed(
                    stdout=json.dumps(
                        {
                            "Installed": True,
                            "Enabled": True,
                            "State": "Ready",
                            "NextRunTime": None,
                            "LastRunTime": None,
                            "LastResult": 0,
                        }
                    )
                )
            return _completed(stdout='{"Installed":false}')
        return _completed(returncode=1, stderr="task no longer exists")

    assert scheduler.uninstall_scheduled_task(settings, runner=runner) is False
    assert status_queries == 2


def test_status_parses_locale_independent_json_and_uses_task_name_environment(
    tmp_path,
    monkeypatch,
):
    task_name = "Daily 'KOL' & News"
    settings = _settings(tmp_path, scheduler_task_name=task_name)
    calls = []
    payload = {
        "Installed": True,
        "Enabled": False,
        "State": "Disabled",
        "NextRunTime": "2026-08-19T10:00:00+08:00",
        "LastRunTime": "2026-08-18T14:00:00+08:00",
        "LastResult": 267009,
    }

    monkeypatch.setattr(scheduler.sys, "platform", "win32")

    def runner(args, **kwargs):
        calls.append((args, kwargs))
        return _completed(stdout=json.dumps(payload))

    status = scheduler.get_scheduled_task_status(settings, runner=runner)

    assert status == scheduler.ScheduledTaskStatus(
        installed=True,
        enabled=False,
        state="Disabled",
        next_run_time=datetime.fromisoformat("2026-08-19T10:00:00+08:00"),
        last_run_time=datetime.fromisoformat("2026-08-18T14:00:00+08:00"),
        last_result=267009,
    )
    args, kwargs = calls[0]
    assert Path(args[0]).name.casefold() == "powershell.exe"
    assert "-NonInteractive" in args
    assert "ConvertTimeFromUtc" in args[-1]
    assert kwargs["env"]["DKOL_SCHEDULER_TASK_NAME"] == task_name
    assert kwargs["check"] is False


def test_status_maps_task_has_not_run_result_to_empty_history(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(scheduler.sys, "platform", "win32")
    payload = {
        "Installed": True,
        "Enabled": True,
        "State": "Ready",
        "NextRunTime": "2026-08-19T10:00:00",
        "LastRunTime": "1999-11-30T00:00:00",
        "LastResult": 0x00041303,
    }

    status = scheduler.get_scheduled_task_status(
        settings,
        runner=lambda *args, **kwargs: _completed(stdout=json.dumps(payload)),
    )

    assert status.last_run_time is None
    assert status.last_result is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("1899-12-30T00:00:00", None),
        (datetime(1899, 12, 30), None),
        ("1900-12-31T23:59:59+00:00", None),
        ("2026-08-18T14:00:00", datetime(2026, 8, 18, 14, 0)),
        (
            "2026-08-18T14:00:00+08:00",
            datetime.fromisoformat("2026-08-18T14:00:00+08:00"),
        ),
        (
            datetime.fromisoformat("2026-08-18T14:00:00+08:00"),
            datetime.fromisoformat("2026-08-18T14:00:00+08:00"),
        ),
    ],
)
def test_status_datetime_normalizes_scheduler_sentinels(value, expected):
    assert scheduler._status_datetime(value) == expected


def test_status_distinguishes_missing_task_from_command_failure(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    results = [
        _completed(stdout="\ufeff  {\"Installed\": false}\n"),
        _completed(returncode=1, stderr="COM unavailable"),
    ]

    monkeypatch.setattr(scheduler.sys, "platform", "win32")

    def runner(args, **kwargs):
        return results.pop(0)

    assert scheduler.get_scheduled_task_status(
        settings,
        runner=runner,
    ) == scheduler.ScheduledTaskStatus(installed=False)

    with pytest.raises(scheduler.SchedulerError) as exc_info:
        scheduler.get_scheduled_task_status(settings, runner=runner)
    assert exc_info.value.stderr == "COM unavailable"


@pytest.mark.parametrize(
    "stdout",
    [
        "not-json",
        "[]",
        "{}",
        '{"Installed": true, "Enabled": "yes", "State": "Ready"}',
        '{"Installed": true, "Enabled": true, "State": "Ready",'
        ' "NextRunTime": "tomorrow"}',
    ],
)
def test_status_rejects_malformed_or_invalid_json(tmp_path, monkeypatch, stdout):
    monkeypatch.setattr(scheduler.sys, "platform", "win32")

    with pytest.raises(scheduler.SchedulerError, match="invalid status"):
        scheduler.get_scheduled_task_status(
            _settings(tmp_path),
            runner=lambda *args, **kwargs: _completed(stdout=stdout),
        )


@pytest.mark.parametrize(
    "operation",
    [
        scheduler.install_scheduled_task,
        scheduler.uninstall_scheduled_task,
        scheduler.get_scheduled_task_status,
    ],
)
def test_scheduler_operations_fail_explicitly_off_windows(
    tmp_path,
    monkeypatch,
    operation,
):
    called = False

    def runner(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("runner must not be called")

    monkeypatch.setattr(scheduler.sys, "platform", "linux")

    with pytest.raises(scheduler.UnsupportedPlatformError, match="Windows"):
        operation(_settings(tmp_path), runner=runner)
    assert called is False


def test_pure_xml_generation_remains_available_off_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler.sys, "platform", "linux")

    xml_text = scheduler.generate_scheduled_task_xml(
        _settings(tmp_path),
        now=datetime(2026, 8, 18, 9, 0),
        user_sid=USER_SID,
    )

    assert _parse(xml_text).tag == f"{{{TASK_NAMESPACE}}}Task"


def test_xml_generation_without_explicit_sid_fails_off_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler.sys, "platform", "linux")

    with pytest.raises(scheduler.UnsupportedPlatformError, match="Windows"):
        scheduler.generate_scheduled_task_xml(
            _settings(tmp_path),
            now=datetime(2026, 8, 18, 9, 0),
        )
