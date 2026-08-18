"""Status aggregation and detached process launch for daily automation controls."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .. import config
from ..file_lock import advisory_file_lock
from ..import_center import latest_job
from .redaction import redact_credentials
from .scheduler import ScheduledTaskStatus, get_scheduled_task_status
from .state import (
    AutomationState,
    InProgressRunRecord,
    RunRecord,
    VideoRecord,
    ensure_automation_directories,
    load_latest_in_progress_run_record,
    load_latest_run_record,
    load_state,
)

ProcessLauncher = Callable[..., Any]


class AutomationLaunchError(RuntimeError):
    """A detached daily automation process could not be started safely."""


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
    active_run = _status_value(
        "process",
        lambda: load_latest_in_progress_run_record(resolved),
        errors,
    )
    import_job = _status_value(
        "import",
        lambda: latest_job(resolved.kol_id, db_path=db_path),
        errors,
    )
    latest_video = _latest_video(state) if state is not None else None
    active_pid_running = (
        _pid_running(active_run.pid)
        if active_run is not None and active_run.pid is not None
        else None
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
    argv = (
        python,
        "-m",
        "distillation_kol.cli",
        "automate",
        "youtube-daily",
        "--db",
        str(config.resolve_db_path(db_path)),
    )

    with advisory_file_lock(
        resolved.root / ".youtube-daily-launch.lock",
        "Timed out waiting to launch YouTube automation",
    ):
        active_run = load_latest_in_progress_run_record(resolved)
        if (
            active_run is not None
            and active_run.pid is not None
            and _pid_running(active_run.pid)
        ):
            return AutomationLaunch(
                launched=False,
                pid=active_run.pid,
                argv=argv,
                cwd=cwd,
                log_path=None,
                reason="active_marker",
                active_run=active_run,
            )

        coordinator_lock = advisory_file_lock(
            resolved.root / ".youtube-daily.lock",
            "Another YouTube automation run is already active",
            timeout_seconds=0,
        )
        try:
            coordinator_lock.__enter__()
        except TimeoutError:
            return AutomationLaunch(
                launched=False,
                pid=active_run.pid if active_run is not None else None,
                argv=argv,
                cwd=cwd,
                log_path=None,
                reason="coordinator_lock",
                active_run=active_run,
            )
        except OSError as exc:
            raise AutomationLaunchError(
                f"Cannot inspect the automation run lock: {safe_error_message(exc)}"
            ) from exc
        else:
            coordinator_lock.__exit__(None, None, None)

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
        kwargs: dict[str, Any] = {
            "cwd": str(cwd),
            "stdout": log_handle,
            "stderr": subprocess.STDOUT,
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
            raise AutomationLaunchError(
                "Detached YouTube automation launched without a valid process ID."
            )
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


def _pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        open_process.restype = wintypes.HANDLE
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = (wintypes.HANDLE,)
        close_handle.restype = wintypes.BOOL
        handle = open_process(0x1000, False, pid)
        if not handle:
            return False
        close_handle(handle)
        return True
    try:
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    return True


__all__ = [
    "AutomationLaunch",
    "AutomationLaunchError",
    "AutomationStatus",
    "AutomationStatusError",
    "get_automation_status",
    "launch_youtube_daily_process",
    "safe_error_message",
]
