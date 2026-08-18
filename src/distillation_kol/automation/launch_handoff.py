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
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return LaunchMarker.from_dict(payload)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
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
        raise LaunchMarkerError(
            f"Cannot remove automation launch marker {path}: {exc}"
        ) from exc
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
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        raise LaunchMarkerError(f"Cannot write automation launch marker {path}: {exc}") from exc
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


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
