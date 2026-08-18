"""Status aggregation and detached process launch for daily automation controls."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .. import config
from ..file_lock import advisory_file_lock
from ..import_center import latest_job
from .launch_handoff import (
    LAUNCH_STARTUP_GRACE_SECONDS,
    LAUNCH_TOKEN_ENV,
    LaunchCleanupMarker,
    LaunchMarker,
    LaunchMarkerError,
    launch_lock_path,
    load_launch_cleanup_markers,
    load_launch_marker,
    remove_launch_cleanup_marker,
    remove_launch_marker,
    save_launch_cleanup_marker,
    save_launch_marker,
)
from .redaction import redact_credentials
from .scheduler import ScheduledTaskStatus, get_scheduled_task_status
from .state import (
    AutomationState,
    InProgressRunRecord,
    RunRecord,
    VideoRecord,
    ensure_automation_directories,
    list_in_progress_run_ids,
    load_latest_in_progress_run_record,
    load_latest_run_record,
    load_state,
    remove_in_progress_run_record,
)

ProcessLauncher = Callable[..., Any]
_EXPECTED_LAUNCH_COMMAND = (
    "distillation_kol.cli",
    "automate",
    "youtube-daily",
)
_CHILD_STOP_TIMEOUT_SECONDS = 5
_STILL_ACTIVE = 259


class AutomationLaunchError(RuntimeError):
    """A detached daily automation process could not be started safely."""


class LaunchCleanupError(AutomationLaunchError):
    """A detached child could not be confirmed stopped after launch failed."""


class _ProcessCleanupFailure(RuntimeError):
    """The exact detached child could not be confirmed stopped."""


@dataclass(frozen=True, slots=True)
class AutomationStatusError:
    component: str
    message: str


@dataclass(frozen=True, slots=True)
class AutomationStatus:
    settings: config.AutomationSettings
    scheduler: ScheduledTaskStatus | None
    latest_run: RunRecord | None
    latest_video: VideoRecord | None
    latest_import_job: dict[str, Any] | None
    active_run: InProgressRunRecord | None
    active_pid_running: bool | None
    errors: tuple[AutomationStatusError, ...] = ()


@dataclass(frozen=True, slots=True)
class AutomationLaunch:
    launched: bool
    pid: int | None
    argv: tuple[str, ...]
    cwd: Path
    log_path: Path | None
    reason: str | None = None
    active_run: InProgressRunRecord | None = None


@dataclass(frozen=True, slots=True)
class _CoordinatorActivity:
    active: bool
    active_run: InProgressRunRecord | None = None
    marker_error: Exception | None = None


@dataclass(slots=True)
class _QuarantinedProcess:
    process: Any
    pid: int | None
    creation_identity: str | None
    token: str


_QUARANTINED_PROCESSES: dict[str, _QuarantinedProcess] = {}
_QUARANTINE_LOCK = threading.Lock()


def get_automation_status(
    settings: config.AutomationSettings | None = None,
    *,
    db_path: str | Path | None = None,
) -> AutomationStatus:
    """Collect independent scheduler, run, state, import, and process status."""
    resolved = config.load_automation_settings() if settings is None else settings
    errors: list[AutomationStatusError] = []

    scheduler = _status_value(
        "scheduler",
        lambda: get_scheduled_task_status(resolved),
        errors,
    )
    latest_run = _status_value(
        "runs",
        lambda: load_latest_run_record(resolved),
        errors,
    )
    state = _status_value(
        "state",
        lambda: load_state(resolved),
        errors,
    )
    coordinator_activity = _status_value(
        "process",
        lambda: _inspect_coordinator_activity(resolved),
        errors,
    )
    import_job = _status_value(
        "import",
        lambda: latest_job(resolved.kol_id, db_path=db_path),
        errors,
    )
    latest_video = _latest_video(state) if state is not None else None
    active_run = (
        coordinator_activity.active_run
        if coordinator_activity is not None
        else None
    )
    active_pid_running = (
        coordinator_activity.active
        if coordinator_activity is not None
        else None
    )
    if (
        coordinator_activity is not None
        and coordinator_activity.marker_error is not None
    ):
        errors.append(
            AutomationStatusError(
                component="process",
                message=safe_error_message(coordinator_activity.marker_error),
            )
        )
    return AutomationStatus(
        settings=resolved,
        scheduler=scheduler,
        latest_run=latest_run,
        latest_video=latest_video,
        latest_import_job=import_job,
        active_run=active_run,
        active_pid_running=active_pid_running,
        errors=tuple(errors),
    )


def launch_youtube_daily_process(
    settings: config.AutomationSettings | None = None,
    *,
    db_path: str | Path | None = None,
    launcher: ProcessLauncher = subprocess.Popen,
    executable: str | Path | None = None,
    working_directory: str | Path | None = None,
) -> AutomationLaunch:
    """Launch one detached CLI process unless an active coordinator already exists."""
    resolved = config.load_automation_settings() if settings is None else settings
    resolved = ensure_automation_directories(resolved)
    cwd = Path(
        config.ROOT if working_directory is None else working_directory
    ).expanduser().resolve()
    if not cwd.is_dir():
        raise AutomationLaunchError(f"Automation working directory does not exist: {cwd}")
    python = str(
        Path(sys.executable if executable is None else executable).expanduser().resolve()
    )
    resolved_db_path = config.resolve_db_path(db_path)
    argv = (
        python,
        "-m",
        "distillation_kol.cli",
        "automate",
        "youtube-daily",
        "--db",
        str(resolved_db_path),
    )

    with advisory_file_lock(
        launch_lock_path(resolved),
        "Timed out waiting to launch YouTube automation",
    ):
        _reconcile_launch_cleanup_blocks(resolved)
        try:
            coordinator_activity = _inspect_coordinator_activity(resolved)
        except Exception as exc:
            raise AutomationLaunchError(
                f"Cannot inspect the automation run lock: {safe_error_message(exc)}"
            ) from exc
        active_run = coordinator_activity.active_run
        if coordinator_activity.active:
            _discard_launch_marker(resolved)
            return AutomationLaunch(
                launched=False,
                pid=active_run.pid if active_run is not None else None,
                argv=argv,
                cwd=cwd,
                log_path=None,
                reason=(
                    "active_marker"
                    if active_run is not None
                    else "coordinator_lock"
                ),
                active_run=active_run,
            )

        launch_marker = _load_or_discard_launch_marker(resolved)
        if launch_marker is not None:
            if _launch_marker_is_active(
                launch_marker,
                now=datetime.now(timezone.utc),
            ):
                return AutomationLaunch(
                    launched=False,
                    pid=launch_marker.child_pid,
                    argv=argv,
                    cwd=cwd,
                    log_path=None,
                    reason="launch_marker",
                )
            _discard_launch_marker(resolved)

        launch_id = (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            + "-"
            + uuid.uuid4().hex[:8]
        )
        log_path = resolved.logs_dir / f"manual-launch-{launch_id}.log"
        try:
            log_handle = log_path.open("a", encoding="utf-8")
        except OSError as exc:
            raise AutomationLaunchError(
                f"Cannot open the automation launch log: {safe_error_message(exc)}"
            ) from exc
        launch_token = uuid.uuid4().hex
        kwargs: dict[str, Any] = {
            "cwd": str(cwd),
            "stdout": log_handle,
            "stderr": subprocess.STDOUT,
            "env": {
                **os.environ,
                LAUNCH_TOKEN_ENV: launch_token,
            },
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP
                | subprocess.DETACHED_PROCESS
                | subprocess.CREATE_NO_WINDOW
            )
        else:
            kwargs["start_new_session"] = True
        try:
            process = launcher(list(argv), **kwargs)
        except Exception as exc:
            raise AutomationLaunchError(
                f"Cannot launch detached YouTube automation: {safe_error_message(exc)}"
            ) from exc
        finally:
            log_handle.close()
        pid = getattr(process, "pid", None)
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            try:
                _stop_unhanded_process(process)
            except _ProcessCleanupFailure as cleanup_failure:
                _raise_launch_cleanup_error(
                    process=process,
                    pid=None,
                    creation_identity=None,
                    token=launch_token,
                    settings=resolved,
                    cleanup_failure=cleanup_failure,
                )
            raise AutomationLaunchError(
                "Detached YouTube automation launched without a valid process ID."
            )
        child_creation_identity = _process_creation_identity(pid, process=process)
        try:
            save_launch_marker(
                LaunchMarker(
                    token=launch_token,
                    child_pid=pid,
                    created_at=datetime.now(timezone.utc).isoformat(),
                    expected_command=_EXPECTED_LAUNCH_COMMAND,
                    expected_db=str(resolved_db_path),
                    child_creation_identity=child_creation_identity,
                ),
                resolved,
            )
        except Exception as exc:
            cleanup_error: Exception | None = None
            try:
                _stop_unhanded_process(process)
            except _ProcessCleanupFailure as process_cleanup_failure:
                try:
                    remove_launch_marker(resolved)
                except Exception as marker_cleanup_error:
                    cleanup_error = marker_cleanup_error
                _raise_launch_cleanup_error(
                    process=process,
                    pid=pid,
                    creation_identity=child_creation_identity,
                    token=launch_token,
                    settings=resolved,
                    cleanup_failure=process_cleanup_failure,
                    marker_cleanup_error=cleanup_error,
                )
            try:
                remove_launch_marker(resolved)
            except Exception as marker_cleanup_error:
                cleanup_error = marker_cleanup_error
            message = (
                f"Cannot persist the automation launch handoff: {safe_error_message(exc)}"
            )
            if cleanup_error is not None:
                message += (
                    " Marker cleanup also failed: "
                    f"{safe_error_message(cleanup_error)}"
                )
            raise AutomationLaunchError(message) from exc
        return AutomationLaunch(
            launched=True,
            pid=pid,
            argv=argv,
            cwd=cwd,
            log_path=log_path,
        )


def safe_error_message(error: object) -> str:
    """Return bounded, one-line, credential-redacted text for user-facing errors."""
    text = str(error).strip() or type(error).__name__
    text = redact_credentials(text)
    text = "".join(
        character if character.isprintable() or character.isspace() else "?"
        for character in text
    )
    text = " ".join(text.split())
    return text[:1000]


def _status_value(
    component: str,
    loader: Callable[[], Any],
    errors: list[AutomationStatusError],
) -> Any:
    try:
        return loader()
    except Exception as exc:
        errors.append(
            AutomationStatusError(
                component=component,
                message=safe_error_message(exc),
            )
        )
        return None


def _latest_video(state: AutomationState) -> VideoRecord | None:
    return max(
        state.videos.values(),
        key=lambda record: (
            record.first_seen_at,
            record.updated_at or "",
            record.video_id,
        ),
        default=None,
    )


def _inspect_coordinator_activity(
    settings: config.AutomationSettings,
) -> _CoordinatorActivity:
    coordinator_lock = advisory_file_lock(
        settings.root / ".youtube-daily.lock",
        "Another YouTube automation run is already active",
        timeout_seconds=0,
    )
    try:
        coordinator_lock.__enter__()
    except TimeoutError:
        try:
            active_run = load_latest_in_progress_run_record(settings)
        except Exception as exc:
            return _CoordinatorActivity(active=True, marker_error=exc)
        return _CoordinatorActivity(active=True, active_run=active_run)
    try:
        for run_id in list_in_progress_run_ids(settings):
            remove_in_progress_run_record(run_id, settings)
    finally:
        coordinator_lock.__exit__(None, None, None)
    return _CoordinatorActivity(active=False)


def _reconcile_launch_cleanup_blocks(
    settings: config.AutomationSettings,
) -> None:
    _reconcile_quarantined_processes()
    try:
        markers = load_launch_cleanup_markers(settings)
    except Exception as exc:
        raise LaunchCleanupError(
            "Cannot inspect the durable failed-cleanup marker; automation launch "
            f"remains blocked: {safe_error_message(exc)}"
        ) from exc

    active_pids: list[int] = []
    for path, marker in markers:
        if _process_identity_is_active(marker.pid, marker.creation_identity):
            active_pids.append(marker.pid)
            continue
        try:
            remove_launch_cleanup_marker(path)
        except Exception as exc:
            raise LaunchCleanupError(
                "Cannot clear a stale failed-cleanup marker; automation launch "
                f"remains blocked: {safe_error_message(exc)}"
            ) from exc
    if active_pids:
        rendered_pids = ", ".join(str(pid) for pid in sorted(set(active_pids)))
        raise LaunchCleanupError(
            "A previous automation child cleanup failed and the exact process "
            f"identity is still active (PID {rendered_pids}); launch is blocked."
        )


def _reconcile_quarantined_processes() -> None:
    active_pids: list[str] = []
    with _QUARANTINE_LOCK:
        for token, quarantined in tuple(_QUARANTINED_PROCESSES.items()):
            if _quarantined_process_is_active(quarantined):
                active_pids.append(
                    str(quarantined.pid)
                    if quarantined.pid is not None
                    else "unknown"
                )
            else:
                del _QUARANTINED_PROCESSES[token]
    if active_pids:
        rendered_pids = ", ".join(sorted(set(active_pids)))
        raise LaunchCleanupError(
            "CRITICAL: a previous automation child could not be confirmed stopped "
            "and no durable cleanup marker was available. Its exact process handle "
            f"remains quarantined (PID {rendered_pids}); launch is blocked."
        )


def _quarantined_process_is_active(
    quarantined: _QuarantinedProcess,
) -> bool:
    poll = getattr(quarantined.process, "poll", None)
    if callable(poll):
        try:
            return poll() is None
        except Exception:
            pass
    if (
        quarantined.pid is not None
        and quarantined.creation_identity is not None
    ):
        return _process_identity_is_active(
            quarantined.pid,
            quarantined.creation_identity,
        )
    if quarantined.pid is not None and not _pid_running(quarantined.pid):
        return False
    return True


def _load_or_discard_launch_marker(
    settings: config.AutomationSettings,
) -> LaunchMarker | None:
    try:
        return load_launch_marker(settings)
    except LaunchMarkerError:
        _discard_launch_marker(settings)
        return None


def _discard_launch_marker(settings: config.AutomationSettings) -> None:
    try:
        remove_launch_marker(settings)
    except LaunchMarkerError as exc:
        raise AutomationLaunchError(
            f"Cannot clear the automation launch handoff: {safe_error_message(exc)}"
        ) from exc


def _launch_marker_is_active(
    marker: LaunchMarker,
    *,
    now: datetime,
) -> bool:
    created_at = datetime.fromisoformat(marker.created_at)
    age_seconds = (
        now.astimezone(timezone.utc) - created_at.astimezone(timezone.utc)
    ).total_seconds()
    return (
        0 <= age_seconds <= LAUNCH_STARTUP_GRACE_SECONDS
        and (
            _process_identity_is_active(
                marker.child_pid,
                marker.child_creation_identity,
            )
            if marker.child_creation_identity is not None
            else _pid_running(marker.child_pid)
        )
    )


def _stop_unhanded_process(process: Any) -> None:
    failures: list[str] = []
    terminate = getattr(process, "terminate", None)
    if callable(terminate):
        try:
            terminate()
        except Exception as exc:
            failures.append(f"terminate: {safe_error_message(exc)}")
    else:
        failures.append("terminate: unavailable")

    wait = getattr(process, "wait", None)
    if callable(wait):
        try:
            wait(timeout=_CHILD_STOP_TIMEOUT_SECONDS)
        except Exception as exc:
            failures.append(f"wait after terminate: {safe_error_message(exc)}")
        else:
            return
    elif _process_object_exit_confirmed(process):
        return
    else:
        failures.append("wait after terminate: unavailable")

    kill = getattr(process, "kill", None)
    kill_failed = False
    if callable(kill):
        try:
            kill()
        except Exception as exc:
            kill_failed = True
            failures.append(f"kill: {safe_error_message(exc)}")
    else:
        kill_failed = True
        failures.append("kill: unavailable")

    if kill_failed and os.name == "nt":
        try:
            _terminate_windows_process_handle(process)
        except Exception as exc:
            failures.append(
                f"TerminateProcess fallback: {safe_error_message(exc)}"
            )

    if callable(wait):
        try:
            wait(timeout=_CHILD_STOP_TIMEOUT_SECONDS)
        except Exception as exc:
            failures.append(f"wait after kill: {safe_error_message(exc)}")
        else:
            return

    if _process_object_exit_confirmed(process):
        return
    detail = "; ".join(failures) or "no supported shutdown operation"
    raise _ProcessCleanupFailure(
        f"Could not confirm that the detached automation child exited: {detail}"
    )


def _process_object_exit_confirmed(process: Any) -> bool:
    poll = getattr(process, "poll", None)
    if callable(poll):
        try:
            return poll() is not None
        except Exception:
            pass
    pid = getattr(process, "pid", None)
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    identity = _process_creation_identity(pid, process=process)
    if identity is not None:
        return not _process_identity_is_active(pid, identity)
    return not _pid_running(pid)


def _raise_launch_cleanup_error(
    *,
    process: Any,
    pid: int | None,
    creation_identity: str | None,
    token: str,
    settings: config.AutomationSettings,
    cleanup_failure: _ProcessCleanupFailure,
    marker_cleanup_error: Exception | None = None,
) -> None:
    if pid is not None and creation_identity is None:
        creation_identity = _process_creation_identity(pid, process=process)
    if pid is not None and creation_identity is not None:
        marker = LaunchCleanupMarker(
            pid=pid,
            creation_identity=creation_identity,
            token=token,
            cleanup_failed=True,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        try:
            marker_path = save_launch_cleanup_marker(marker, settings)
        except Exception as persistence_error:
            _quarantine_process(
                process=process,
                pid=pid,
                creation_identity=creation_identity,
                token=token,
            )
            error = LaunchCleanupError(
                "CRITICAL: automation child cleanup failed and the durable "
                "blocking marker could not be persisted. The exact process handle "
                "is quarantined in this launcher process, and subsequent launches "
                "are blocked."
            )
            error.add_note(
                f"Cleanup failure: {safe_error_message(cleanup_failure)}"
            )
            error.add_note(
                f"Marker persistence failure: {safe_error_message(persistence_error)}"
            )
            if marker_cleanup_error is not None:
                error.add_note(
                    "Launch marker cleanup failure: "
                    f"{safe_error_message(marker_cleanup_error)}"
                )
            raise error from persistence_error
        error = LaunchCleanupError(
            "Automation child cleanup failed and exit could not be confirmed. "
            f"A durable emergency marker was stored at {marker_path}; launch is "
            f"blocked while the exact PID {pid} process identity remains active."
        )
        if marker_cleanup_error is not None:
            error.add_note(
                "Launch marker cleanup failure: "
                f"{safe_error_message(marker_cleanup_error)}"
            )
        raise error from cleanup_failure

    _quarantine_process(
        process=process,
        pid=pid,
        creation_identity=creation_identity,
        token=token,
    )
    error = LaunchCleanupError(
        "CRITICAL: automation child cleanup failed, but no reliable PID creation "
        "identity was available for a durable marker. The exact process handle is "
        "quarantined in this launcher process, and subsequent launches are blocked."
    )
    if marker_cleanup_error is not None:
        error.add_note(
            f"Launch marker cleanup failure: {safe_error_message(marker_cleanup_error)}"
        )
    raise error from cleanup_failure


def _quarantine_process(
    *,
    process: Any,
    pid: int | None,
    creation_identity: str | None,
    token: str,
) -> None:
    with _QUARANTINE_LOCK:
        _QUARANTINED_PROCESSES[token] = _QuarantinedProcess(
            process=process,
            pid=pid,
            creation_identity=creation_identity,
            token=token,
        )


def _terminate_windows_process_handle(process: Any) -> None:
    handle_value = getattr(process, "_handle", None)
    if handle_value is None:
        raise RuntimeError("exact Windows process handle is unavailable")
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    terminate_process = kernel32.TerminateProcess
    terminate_process.argtypes = (wintypes.HANDLE, wintypes.UINT)
    terminate_process.restype = wintypes.BOOL
    if not terminate_process(wintypes.HANDLE(int(handle_value)), 1):
        raise ctypes.WinError(ctypes.get_last_error())


def _pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        open_process.restype = wintypes.HANDLE
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = (wintypes.HANDLE,)
        close_handle.restype = wintypes.BOOL
        get_exit_code = kernel32.GetExitCodeProcess
        get_exit_code.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        )
        get_exit_code.restype = wintypes.BOOL
        handle = open_process(0x1000, False, pid)
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD()
            if not get_exit_code(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == _STILL_ACTIVE
        finally:
            close_handle(handle)
    try:
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    return True


def _process_creation_identity(
    pid: int,
    *,
    process: Any | None = None,
) -> str | None:
    if pid <= 0:
        return None
    if os.name == "nt":
        return _windows_process_creation_identity(pid, process=process)
    if sys.platform.startswith("linux"):
        return _linux_process_creation_identity(pid)
    return None


def _process_identity_is_active(
    pid: int,
    expected_identity: str,
) -> bool:
    current_identity = _process_creation_identity(pid)
    return current_identity is not None and current_identity == expected_identity


def _windows_process_creation_identity(
    pid: int,
    *,
    process: Any | None,
) -> str | None:
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    get_exit_code = kernel32.GetExitCodeProcess
    get_exit_code.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    )
    get_exit_code.restype = wintypes.BOOL
    get_process_times = kernel32.GetProcessTimes
    get_process_times.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    )
    get_process_times.restype = wintypes.BOOL

    borrowed_handle = getattr(process, "_handle", None)
    should_close = borrowed_handle is None
    if borrowed_handle is None:
        open_process = kernel32.OpenProcess
        open_process.argtypes = (
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        )
        open_process.restype = wintypes.HANDLE
        handle = open_process(0x1000, False, pid)
    else:
        handle = wintypes.HANDLE(int(borrowed_handle))
    if not handle:
        return None
    try:
        exit_code = wintypes.DWORD()
        if (
            not get_exit_code(handle, ctypes.byref(exit_code))
            or exit_code.value != _STILL_ACTIVE
        ):
            return None
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel_time = wintypes.FILETIME()
        user_time = wintypes.FILETIME()
        if not get_process_times(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        ):
            return None
        creation_ticks = (
            creation.dwHighDateTime << 32
        ) | creation.dwLowDateTime
        return f"windows-filetime:{creation_ticks}"
    finally:
        if should_close:
            close_handle(handle)


def _linux_process_creation_identity(pid: int) -> str | None:
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    command_end = stat_text.rfind(")")
    if command_end < 0:
        return None
    fields = stat_text[command_end + 2 :].split()
    if len(fields) <= 19 or fields[0] == "Z":
        return None
    return f"linux-starttime:{fields[19]}"


__all__ = [
    "AutomationLaunch",
    "AutomationLaunchError",
    "AutomationStatus",
    "AutomationStatusError",
    "LaunchCleanupError",
    "get_automation_status",
    "launch_youtube_daily_process",
    "safe_error_message",
]
