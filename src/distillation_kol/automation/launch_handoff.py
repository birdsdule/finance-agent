"""Atomic handoff state between a detached launcher and the run coordinator."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import config
from ..file_lock import advisory_file_lock
from .redaction import redact_credentials

LAUNCH_MARKER_VERSION = 1
LAUNCH_MARKER_NAME = ".youtube-daily-launch.json"
LAUNCH_LOCK_NAME = ".youtube-daily-launch.lock"
LAUNCH_TOKEN_ENV = "DKOL_AUTOMATION_LAUNCH_TOKEN"
LAUNCH_STARTUP_GRACE_SECONDS = 30.0


class LaunchMarkerError(RuntimeError):
    """A launch handoff marker could not be read or persisted safely."""


@dataclass(frozen=True, slots=True)
class LaunchMarker:
    token: str
    child_pid: int
    created_at: str
    expected_command: tuple[str, ...]
    expected_db: str
    version: int = LAUNCH_MARKER_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "token": self.token,
            "child_pid": self.child_pid,
            "created_at": self.created_at,
            "expected_command": list(self.expected_command),
            "expected_db": self.expected_db,
        }

    @classmethod
    def from_dict(cls, data: object) -> LaunchMarker:
        if not isinstance(data, dict):
            raise ValueError("launch marker must be a JSON object")
        version = data.get("version")
        if isinstance(version, bool) or version != LAUNCH_MARKER_VERSION:
            raise ValueError("launch marker version is invalid")
        token = data.get("token")
        if not isinstance(token, str) or not token:
            raise ValueError("launch marker token must be a non-empty string")
        child_pid = data.get("child_pid")
        if (
            isinstance(child_pid, bool)
            or not isinstance(child_pid, int)
            or child_pid <= 0
        ):
            raise ValueError("launch marker child_pid must be a positive integer")
        created_at = data.get("created_at")
        if not isinstance(created_at, str):
            raise ValueError("launch marker created_at must be a string")
        try:
            created = datetime.fromisoformat(created_at)
        except ValueError as exc:
            raise ValueError("launch marker created_at must be an ISO timestamp") from exc
        if created.tzinfo is None or created.utcoffset() is None:
            raise ValueError("launch marker created_at must include a timezone")
        raw_command = data.get("expected_command")
        if (
            not isinstance(raw_command, list)
            or not raw_command
            or any(not isinstance(part, str) or not part for part in raw_command)
        ):
            raise ValueError(
                "launch marker expected_command must contain non-empty strings"
            )
        expected_db = data.get("expected_db")
        if not isinstance(expected_db, str) or not expected_db:
            raise ValueError("launch marker expected_db must be a non-empty string")
        return cls(
            version=version,
            token=token,
            child_pid=child_pid,
            created_at=created_at,
            expected_command=tuple(raw_command),
            expected_db=expected_db,
        )


def launch_lock_path(settings: config.AutomationSettings) -> Path:
    return settings.root / LAUNCH_LOCK_NAME


def launch_marker_path(settings: config.AutomationSettings) -> Path:
    return settings.root / LAUNCH_MARKER_NAME


def load_launch_marker(
    settings: config.AutomationSettings,
) -> LaunchMarker | None:
    path = launch_marker_path(settings)
    try:
        marker_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _filesystem_error("read", path, exc) from exc
    try:
        payload = json.loads(marker_text)
        return LaunchMarker.from_dict(payload)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise LaunchMarkerError(f"Cannot read automation launch marker {path}: {exc}") from exc


def save_launch_marker(
    marker: LaunchMarker,
    settings: config.AutomationSettings,
) -> Path:
    path = launch_marker_path(settings)
    _atomic_write_json(path, marker.to_dict())
    return path


def remove_launch_marker(settings: config.AutomationSettings) -> bool:
    path = launch_marker_path(settings)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _filesystem_error("remove", path, exc) from exc
    return True


def clear_matching_launch_marker(
    settings: config.AutomationSettings,
    token: str | None,
) -> bool:
    if not token:
        return False
    with advisory_file_lock(
        launch_lock_path(settings),
        "Timed out clearing the automation launch handoff",
    ):
        marker = load_launch_marker(settings)
        if marker is None or marker.token != token:
            return False
        return remove_launch_marker(settings)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    temporary: Path | None = None
    operation = "create the parent directory for"
    primary_error: BaseException | None = None
    primary_cause: OSError | None = None
    primary_traceback = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(
            f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        operation = "open the temporary file for"
        with temporary.open("w", encoding="utf-8") as handle:
            operation = "write the temporary file for"
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            operation = "flush the temporary file for"
            handle.flush()
            operation = "synchronize the temporary file for"
            os.fsync(handle.fileno())
            operation = "close the temporary file for"
        operation = "publish"
        os.replace(temporary, path)
    except BaseException as exc:
        primary_traceback = exc.__traceback__
        if isinstance(exc, OSError):
            primary_error = _filesystem_error(operation, path, exc)
            primary_cause = exc
        else:
            primary_error = exc

    cleanup_error: LaunchMarkerError | None = None
    cleanup_cause: OSError | None = None
    if temporary is not None:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            cleanup_error = _filesystem_error(
                "clean up the temporary file for",
                path,
                exc,
            )
            cleanup_cause = exc

    if primary_error is not None:
        if cleanup_error is not None:
            primary_error.add_note(f"Additional cleanup failure: {cleanup_error}")
        if primary_cause is not None:
            raise primary_error from primary_cause
        raise primary_error.with_traceback(primary_traceback)
    if cleanup_error is not None:
        raise cleanup_error from cleanup_cause


def _filesystem_error(
    operation: str,
    path: Path,
    error: OSError,
) -> LaunchMarkerError:
    safe_path = _safe_context(path)
    detail = _safe_context(error)
    return LaunchMarkerError(
        f"Cannot {operation} automation launch marker {safe_path}: {detail}"
    )


def _safe_context(value: object) -> str:
    text = redact_credentials(str(value).strip() or type(value).__name__)
    text = "".join(
        character if character.isprintable() or character.isspace() else "?"
        for character in text
    )
    return " ".join(text.split())[:1000]


__all__ = [
    "LAUNCH_MARKER_NAME",
    "LAUNCH_MARKER_VERSION",
    "LAUNCH_STARTUP_GRACE_SECONDS",
    "LAUNCH_TOKEN_ENV",
    "LaunchMarker",
    "LaunchMarkerError",
    "clear_matching_launch_marker",
    "launch_lock_path",
    "launch_marker_path",
    "load_launch_marker",
    "remove_launch_marker",
    "save_launch_marker",
]
