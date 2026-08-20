"""Windows Task Scheduler integration for daily YouTube automation."""

from __future__ import annotations

import ctypes
import json
import ntpath
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from .. import config

TASK_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"
TASK_ACTION_ARGUMENTS = "-m distillation_kol.cli automate youtube-daily"
TASK_EXECUTION_TIME_LIMIT = "PT2H"
SCHEDULER_COMMAND_TIMEOUT_SECONDS = 60
_TASK_NAME_ENV = "DKOL_SCHEDULER_TASK_NAME"
_MAX_COMMAND_OUTPUT = 4_000
_SCHED_S_TASK_HAS_NOT_RUN = 0x00041303

Runner = Callable[..., Any]

ElementTree.register_namespace("", TASK_NAMESPACE)


class SchedulerError(RuntimeError):
    """A Task Scheduler operation failed safely."""

    def __init__(
        self,
        message: str,
        *,
        returncode: int | None = None,
        stdout: object = "",
        stderr: object = "",
    ) -> None:
        self.returncode = returncode
        self.stdout = _safe_command_output(stdout)
        self.stderr = _safe_command_output(stderr)
        details = []
        if self.stdout:
            details.append(f"stdout: {self.stdout}")
        if self.stderr:
            details.append(f"stderr: {self.stderr}")
        suffix = f" ({'; '.join(details)})" if details else ""
        super().__init__(f"{message}{suffix}")


class UnsupportedPlatformError(SchedulerError):
    """Task Scheduler operations are available only on Windows."""


@dataclass(frozen=True, slots=True)
class ScheduledTaskStatus:
    """Current registration and run information for the automation task."""

    installed: bool
    enabled: bool | None = None
    state: str | None = None
    next_run_time: datetime | None = None
    last_run_time: datetime | None = None
    last_result: int | None = None


def generate_scheduled_task_xml(
    settings: config.AutomationSettings | None = None,
    now: datetime | None = None,
    *,
    user_sid: str | None = None,
    executable: str | Path | None = None,
    working_directory: str | Path | None = None,
    db_path: str | Path | None = None,
) -> str:
    """Build a Task Scheduler 1.4 XML definition without registering it."""
    resolved = config.load_automation_settings() if settings is None else settings
    sid = user_sid
    if sid is None:
        _require_windows()
        sid = _current_user_sid()

    start_boundary = _next_start_boundary(resolved, now)
    executable_path = _absolute_path(sys.executable if executable is None else executable)
    working_path = _absolute_path(
        config.ROOT if working_directory is None else working_directory
    )

    task = ElementTree.Element(_tag("Task"), {"version": "1.4"})
    registration = ElementTree.SubElement(task, _tag("RegistrationInfo"))
    _text_element(
        registration,
        "Description",
        (
            f'Distillation KOL scheduled task "{resolved.scheduler_task_name}" '
            f"for YouTube playlist {resolved.playlist_url}."
        ),
    )

    triggers = ElementTree.SubElement(task, _tag("Triggers"))
    _append_schedule_triggers(triggers, resolved, start_boundary)

    principals = ElementTree.SubElement(task, _tag("Principals"))
    principal = ElementTree.SubElement(principals, _tag("Principal"), {"id": "Author"})
    _text_element(principal, "UserId", sid)
    _text_element(principal, "LogonType", "InteractiveToken")
    _text_element(principal, "RunLevel", "LeastPrivilege")

    task_settings = ElementTree.SubElement(task, _tag("Settings"))
    _text_element(task_settings, "MultipleInstancesPolicy", "IgnoreNew")
    _text_element(task_settings, "DisallowStartIfOnBatteries", "false")
    _text_element(task_settings, "StopIfGoingOnBatteries", "false")
    _text_element(task_settings, "AllowHardTerminate", "true")
    _text_element(task_settings, "StartWhenAvailable", "true")
    _text_element(task_settings, "RunOnlyIfNetworkAvailable", "false")
    idle = ElementTree.SubElement(task_settings, _tag("IdleSettings"))
    _text_element(idle, "StopOnIdleEnd", "false")
    _text_element(idle, "RestartOnIdle", "false")
    _text_element(task_settings, "AllowStartOnDemand", "true")
    _text_element(task_settings, "Enabled", "true")
    _text_element(task_settings, "Hidden", "false")
    _text_element(task_settings, "RunOnlyIfIdle", "false")
    _text_element(task_settings, "DisallowStartOnRemoteAppSession", "false")
    _text_element(task_settings, "UseUnifiedSchedulingEngine", "true")
    _text_element(task_settings, "WakeToRun", "true")
    _text_element(task_settings, "ExecutionTimeLimit", TASK_EXECUTION_TIME_LIMIT)
    _text_element(task_settings, "Priority", "7")

    actions = ElementTree.SubElement(task, _tag("Actions"), {"Context": "Author"})
    action = ElementTree.SubElement(actions, _tag("Exec"))
    _text_element(action, "Command", executable_path)
    _text_element(action, "Arguments", _task_action_arguments(db_path))
    _text_element(action, "WorkingDirectory", working_path)

    # Register-ScheduledTask receives a .NET string, not encoded bytes. An encoding
    # declaration makes Task Scheduler try to switch encodings and reject the XML.
    return ElementTree.tostring(task, encoding="unicode", short_empty_elements=False)


def install_scheduled_task(
    settings: config.AutomationSettings | None = None,
    now: datetime | None = None,
    *,
    db_path: str | Path | None = None,
    runner: Runner = subprocess.run,
) -> None:
    """Register or replace the current user's daily automation task."""
    _require_windows()
    resolved = config.load_automation_settings() if settings is None else settings
    xml_text = generate_scheduled_task_xml(
        resolved,
        now=now,
        user_sid=_current_user_sid(),
        db_path=db_path,
    )

    environment = os.environ.copy()
    environment[_TASK_NAME_ENV] = resolved.scheduler_task_name
    try:
        result = _invoke(
            runner,
            [
                _windows_powershell(),
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                _REGISTER_POWERSHELL,
            ],
            input_text=xml_text,
            env=environment,
        )
    except SchedulerError as exc:
        raise SchedulerError(
            "Task registration command could not complete. Run from an interactive "
            "Windows user session and verify Task Scheduler availability; this tool "
            f"does not request elevation. {exc}",
            returncode=exc.returncode,
            stdout=exc.stdout,
            stderr=exc.stderr,
        ) from exc
    if result.returncode != 0:
        raise SchedulerError(
            "Task registration failed. Run from an interactive Windows user "
            "session and verify Task Scheduler permissions; this tool does not "
            "request elevation.",
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
        )


def uninstall_scheduled_task(
    settings: config.AutomationSettings | None = None,
    *,
    runner: Runner = subprocess.run,
) -> bool:
    """Remove only the registered task; return false when it is already absent."""
    _require_windows()
    resolved = config.load_automation_settings() if settings is None else settings
    if not get_scheduled_task_status(resolved, runner=runner).installed:
        return False

    result = _invoke(
        runner,
        [
            _windows_tool("schtasks.exe"),
            "/Delete",
            "/TN",
            resolved.scheduler_task_name,
            "/F",
        ],
    )
    if result.returncode != 0:
        try:
            missing_after_failure = not get_scheduled_task_status(
                resolved,
                runner=runner,
            ).installed
        except SchedulerError:
            missing_after_failure = False
        if missing_after_failure:
            return False
        raise SchedulerError(
            "Task removal failed; automation state and downloads were not changed.",
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
        )
    return True


def get_scheduled_task_status(
    settings: config.AutomationSettings | None = None,
    *,
    runner: Runner = subprocess.run,
) -> ScheduledTaskStatus:
    """Read task status through locale-independent Task Scheduler COM properties."""
    _require_windows()
    resolved = config.load_automation_settings() if settings is None else settings
    environment = os.environ.copy()
    environment[_TASK_NAME_ENV] = resolved.scheduler_task_name
    result = _invoke(
        runner,
        [
            _windows_powershell(),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            _STATUS_POWERSHELL,
        ],
        env=environment,
    )
    if result.returncode != 0:
        raise SchedulerError(
            "Task Scheduler status query failed.",
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
        )
    return _parse_status(result.stdout)


def _append_schedule_triggers(
    parent: ElementTree.Element,
    settings: config.AutomationSettings,
    start_boundary: datetime,
) -> None:
    start_minutes = settings.daily_start.hour * 60 + settings.daily_start.minute
    end_minutes = settings.daily_end.hour * 60 + settings.daily_end.minute
    window_minutes = end_minutes - start_minutes
    repeated_minutes = (window_minutes // settings.repeat_minutes) * settings.repeat_minutes

    trigger = _calendar_trigger(parent, start_boundary)
    if repeated_minutes:
        repetition = ElementTree.Element(_tag("Repetition"))
        _text_element(
            repetition,
            "Interval",
            _iso_duration(settings.repeat_minutes),
        )
        _text_element(repetition, "Duration", _iso_duration(repeated_minutes))
        _text_element(repetition, "StopAtDurationEnd", "false")
        trigger.insert(0, repetition)

    if repeated_minutes != window_minutes:
        final_boundary = datetime.combine(
            start_boundary.date(),
            settings.daily_end,
            tzinfo=start_boundary.tzinfo,
        )
        _calendar_trigger(parent, final_boundary)


def _calendar_trigger(
    parent: ElementTree.Element,
    boundary: datetime,
) -> ElementTree.Element:
    trigger = ElementTree.SubElement(parent, _tag("CalendarTrigger"))
    _text_element(trigger, "StartBoundary", boundary.isoformat(timespec="seconds"))
    _text_element(trigger, "Enabled", "true")
    schedule = ElementTree.SubElement(trigger, _tag("ScheduleByDay"))
    _text_element(schedule, "DaysInterval", "1")
    return trigger


def _next_start_boundary(
    settings: config.AutomationSettings,
    now: datetime | None,
) -> datetime:
    # Task Scheduler's unified engine treats a boundary without an offset as UTC
    # on this host. Preserve the local offset so 10:00 means 10:00 local time.
    current = datetime.now().astimezone() if now is None else now
    local_tz = current.tzinfo
    boundary = datetime.combine(
        current.date(),
        settings.daily_start,
        tzinfo=local_tz,
    )
    end_boundary = datetime.combine(
        current.date(),
        settings.daily_end,
        tzinfo=local_tz,
    )
    if current > end_boundary:
        boundary += timedelta(days=1)
    return boundary


def _iso_duration(minutes: int) -> str:
    hours, remaining_minutes = divmod(minutes, 60)
    parts = ["PT"]
    if hours:
        parts.append(f"{hours}H")
    if remaining_minutes:
        parts.append(f"{remaining_minutes}M")
    return "".join(parts)


def _absolute_path(value: str | Path) -> str:
    return str(Path(value).expanduser().resolve())


def _task_action_arguments(db_path: str | Path | None) -> str:
    if db_path is None:
        return TASK_ACTION_ARGUMENTS
    return subprocess.list2cmdline(
        [
            "-m",
            "distillation_kol.cli",
            "automate",
            "youtube-daily",
            "--db",
            str(config.resolve_db_path(db_path)),
        ]
    )


def _tag(name: str) -> str:
    return f"{{{TASK_NAMESPACE}}}{name}"


def _text_element(
    parent: ElementTree.Element,
    name: str,
    value: object,
) -> ElementTree.Element:
    element = ElementTree.SubElement(parent, _tag(name))
    element.text = str(value)
    return element


def _require_windows() -> None:
    if sys.platform != "win32":
        raise UnsupportedPlatformError(
            "Windows Task Scheduler is supported only on Windows."
        )


def _current_user_sid() -> str:
    """Return the current process token's SID without launching another process."""
    from ctypes import wintypes

    token_query = 0x0008
    token_user_class = 1
    error_insufficient_buffer = 122

    class SidAndAttributes(ctypes.Structure):
        _fields_ = [
            ("sid", wintypes.LPVOID),
            ("attributes", wintypes.DWORD),
        ]

    class TokenUser(ctypes.Structure):
        _fields_ = [("user", SidAndAttributes)]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    token = wintypes.HANDLE()
    sid_string = wintypes.LPWSTR()

    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.LPVOID]
    kernel32.LocalFree.restype = wintypes.LPVOID

    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(),
        token_query,
        ctypes.byref(token),
    ):
        raise SchedulerError(
            f"Could not read the current Windows user token (error {ctypes.get_last_error()})."
        )

    try:
        required = wintypes.DWORD()
        advapi32.GetTokenInformation(
            token,
            token_user_class,
            None,
            0,
            ctypes.byref(required),
        )
        if ctypes.get_last_error() != error_insufficient_buffer:
            raise SchedulerError(
                "Could not determine the current Windows user SID buffer size "
                f"(error {ctypes.get_last_error()})."
            )
        buffer = ctypes.create_string_buffer(required.value)
        if not advapi32.GetTokenInformation(
            token,
            token_user_class,
            buffer,
            required,
            ctypes.byref(required),
        ):
            raise SchedulerError(
                f"Could not read the current Windows user SID (error {ctypes.get_last_error()})."
            )
        token_user = ctypes.cast(buffer, ctypes.POINTER(TokenUser)).contents
        if not advapi32.ConvertSidToStringSidW(
            token_user.user.sid,
            ctypes.byref(sid_string),
        ):
            raise SchedulerError(
                "Could not format the current Windows user SID "
                f"(error {ctypes.get_last_error()})."
            )
        return sid_string.value
    finally:
        if sid_string:
            kernel32.LocalFree(sid_string)
        kernel32.CloseHandle(token)


def _invoke(
    runner: Runner,
    args: list[str],
    *,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float = SCHEDULER_COMMAND_TIMEOUT_SECONDS,
) -> Any:
    kwargs: dict[str, object] = {
        "capture_output": True,
        "text": True,
        "check": False,
        "timeout": timeout,
    }
    if input_text is not None:
        kwargs["input"] = input_text
        kwargs["encoding"] = "utf-8"
    if env is not None:
        kwargs["env"] = env
    try:
        return runner(args, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise SchedulerError(
            f"Task Scheduler command timed out after {timeout:g} seconds.",
            stdout=exc.stdout,
            stderr=exc.stderr,
        ) from exc
    except subprocess.SubprocessError as exc:
        raise SchedulerError(
            f"Task Scheduler command process failed: {exc}",
            returncode=getattr(exc, "returncode", None),
            stdout=getattr(exc, "stdout", getattr(exc, "output", "")),
            stderr=getattr(exc, "stderr", ""),
        ) from exc
    except (OSError, ValueError) as exc:
        raise SchedulerError(
            f"Task Scheduler command could not be started: {exc}"
        ) from exc


def _parse_status(raw_output: object) -> ScheduledTaskStatus:
    output = _safe_command_output(raw_output).lstrip("\ufeff").strip()
    try:
        payload = json.loads(output)
    except (json.JSONDecodeError, TypeError) as exc:
        raise SchedulerError("Task Scheduler returned invalid status JSON.") from exc
    if not isinstance(payload, dict) or type(payload.get("Installed")) is not bool:
        raise SchedulerError("Task Scheduler returned invalid status data.")
    if not payload["Installed"]:
        return ScheduledTaskStatus(installed=False)

    enabled = payload.get("Enabled")
    state = payload.get("State")
    last_result = payload.get("LastResult")
    if type(enabled) is not bool:
        raise SchedulerError("Task Scheduler returned invalid status data.")
    if state is not None and not isinstance(state, str):
        raise SchedulerError("Task Scheduler returned invalid status data.")
    if last_result is not None and type(last_result) is not int:
        raise SchedulerError("Task Scheduler returned invalid status data.")

    never_run = last_result == _SCHED_S_TASK_HAS_NOT_RUN
    return ScheduledTaskStatus(
        installed=True,
        enabled=enabled,
        state=state,
        next_run_time=_status_datetime(payload.get("NextRunTime")),
        last_run_time=None if never_run else _status_datetime(payload.get("LastRunTime")),
        last_result=None if never_run else last_result,
    )


def _status_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        if value == "":
            return None
        normalized = f"{value[:-1]}+00:00" if value.endswith("Z") else value
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise SchedulerError(
                "Task Scheduler returned invalid status data."
            ) from exc
    else:
        raise SchedulerError("Task Scheduler returned invalid status data.")
    if parsed.year <= 1900:
        return None
    return parsed


def _safe_command_output(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        text = value.decode(errors="replace")
    else:
        text = str(value)
    safe = "".join(
        character
        if character.isprintable() or character in {"\r", "\n", "\t", "\ufeff"}
        else "?"
        for character in text
    )
    return safe[:_MAX_COMMAND_OUTPUT].strip()


def _windows_tool(name: str) -> str:
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    return ntpath.join(system_root, "System32", name)


def _windows_powershell() -> str:
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    return ntpath.join(
        system_root,
        "System32",
        "WindowsPowerShell",
        "v1.0",
        "powershell.exe",
    )


_REGISTER_POWERSHELL = r"""
$ErrorActionPreference = "Stop"
$utf8 = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = $utf8
[Console]::OutputEncoding = $utf8
$reader = [System.IO.StreamReader]::new(
    [Console]::OpenStandardInput(),
    $utf8
)
try {
    $xml = $reader.ReadToEnd()
} finally {
    $reader.Dispose()
}
if ([string]::IsNullOrWhiteSpace($xml)) {
    throw "Scheduled task XML input is empty."
}
$configuredName = $env:DKOL_SCHEDULER_TASK_NAME
if ([string]::IsNullOrWhiteSpace($configuredName)) {
    throw "Scheduled task name is empty."
}
$separator = $configuredName.LastIndexOf("\")
if ($separator -lt 0) {
    $taskPath = "\"
    $taskName = $configuredName
} else {
    $taskPath = $configuredName.Substring(0, $separator + 1)
    $taskName = $configuredName.Substring($separator + 1)
    if (-not $taskPath.StartsWith("\")) { $taskPath = "\" + $taskPath }
}
if ([string]::IsNullOrWhiteSpace($taskName)) {
    throw "Scheduled task name is empty."
}
Register-ScheduledTask `
    -TaskName $taskName `
    -TaskPath $taskPath `
    -Xml $xml `
    -Force | Out-Null
""".strip()


_STATUS_POWERSHELL = r"""
$ErrorActionPreference = "Stop"
$service = New-Object -ComObject "Schedule.Service"
$service.Connect()
$taskPath = $env:DKOL_SCHEDULER_TASK_NAME
$separator = $taskPath.LastIndexOf("\")
if ($separator -lt 0) {
    $folderPath = "\"
    $taskName = $taskPath
} else {
    $folderPath = $taskPath.Substring(0, $separator)
    if ([string]::IsNullOrEmpty($folderPath)) { $folderPath = "\" }
    $taskName = $taskPath.Substring($separator + 1)
}
try {
    $folder = $service.GetFolder($folderPath)
    $task = $folder.GetTask($taskName)
} catch {
    if ($_.Exception.HResult -in @(-2147024894, -2147024893)) {
        [pscustomobject]@{ Installed = $false } | ConvertTo-Json -Compress
        exit 0
    }
    throw
}
function Convert-TaskDate($value) {
    if ($null -eq $value -or $value.Year -le 1900) { return $null }
    # Schedule.Service exposes trigger/run times as UTC values without a useful
    # DateTime kind. Convert explicitly so CLI/dashboard show local wall time.
    $utc = [DateTime]::SpecifyKind($value, [DateTimeKind]::Utc)
    return [TimeZoneInfo]::ConvertTimeFromUtc(
        $utc,
        [TimeZoneInfo]::Local
    ).ToString("o")
}
$states = @("Unknown", "Disabled", "Queued", "Ready", "Running")
$stateNumber = [int]$task.State
$stateName = if ($stateNumber -ge 0 -and $stateNumber -lt $states.Count) {
    $states[$stateNumber]
} else {
    "Unknown"
}
[pscustomobject]@{
    Installed = $true
    Enabled = [bool]$task.Enabled
    State = $stateName
    NextRunTime = Convert-TaskDate $task.NextRunTime
    LastRunTime = Convert-TaskDate $task.LastRunTime
    LastResult = [int]$task.LastTaskResult
} | ConvertTo-Json -Compress
""".strip()
