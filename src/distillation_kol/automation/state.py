"""Typed persistent state for daily YouTube automation."""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .. import config
from ..file_lock import advisory_file_lock
from . import RunOutcome, RunStatus, VideoStatus

STATE_VERSION = 1
RUN_RECORD_VERSION = 1
RUN_MARKER_VERSION = 1
MAX_CONSUMED_IMPORT_JOB_IDS = 20
RUN_MARKER_SUFFIX = ".in-progress.json"
_RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


class AutomationStateError(RuntimeError):
    """Persistent automation state could not be read or written safely."""


class PlaylistStateMismatchError(AutomationStateError):
    """Persisted automation state belongs to a different YouTube playlist."""


class StateRevisionConflictError(AutomationStateError):
    """A state snapshot is older than the currently persisted revision."""


class RunRecordAlreadyExistsError(AutomationStateError):
    """A run record cannot replace an immutable record with the same ID."""


@dataclass(frozen=True, slots=True)
class VideoRecord:
    video_id: str
    title: str
    url: str
    first_seen_at: str
    download_status: VideoStatus = VideoStatus.DISCOVERED
    download_path: str | None = None
    attempt_count: int = 0
    import_attempts: int = 0
    error: str | None = None
    import_job_id: str | None = None
    final_status: VideoStatus = VideoStatus.DISCOVERED
    completed_at: str | None = None
    retryable: bool = False
    updated_at: str | None = None
    processing_run_id: str | None = None
    consumed_import_job_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "video_id": self.video_id,
            "title": self.title,
            "url": self.url,
            "first_seen_at": self.first_seen_at,
            "download_status": self.download_status.value,
            "download_path": self.download_path,
            "attempt_count": self.attempt_count,
            "import_attempts": self.import_attempts,
            "error": self.error,
            "import_job_id": self.import_job_id,
            "final_status": self.final_status.value,
            "completed_at": self.completed_at,
            "retryable": self.retryable,
            "updated_at": self.updated_at,
            "processing_run_id": self.processing_run_id,
            "consumed_import_job_ids": list(
                _bounded_consumed_import_job_ids(self.consumed_import_job_ids)
            ),
        }

    @classmethod
    def from_dict(cls, data: object) -> VideoRecord:
        payload = _object(data, "video record")
        attempt_count = _integer(payload, "attempt_count")
        if attempt_count < 0:
            raise ValueError("video record attempt_count must not be negative")
        import_attempts = _integer(payload, "import_attempts", default=0)
        if import_attempts < 0:
            raise ValueError("video record import_attempts must not be negative")
        return cls(
            video_id=_string(payload, "video_id"),
            title=_string(payload, "title"),
            url=_string(payload, "url"),
            first_seen_at=_string(payload, "first_seen_at"),
            download_status=_video_status(payload, "download_status"),
            download_path=_optional_string(payload, "download_path"),
            attempt_count=attempt_count,
            import_attempts=import_attempts,
            error=_optional_string(payload, "error"),
            import_job_id=_optional_string(payload, "import_job_id"),
            final_status=_video_status(payload, "final_status"),
            completed_at=_optional_string(payload, "completed_at"),
            retryable=_boolean(payload, "retryable", default=False),
            updated_at=_optional_string(payload, "updated_at"),
            processing_run_id=_optional_string(payload, "processing_run_id"),
            consumed_import_job_ids=_bounded_consumed_import_job_ids(
                _string_tuple(
                    payload,
                    "consumed_import_job_ids",
                    default=(),
                )
            ),
        )


@dataclass(frozen=True, slots=True)
class AutomationState:
    playlist_url: str
    last_known_video_id: str | None = None
    videos: dict[str, VideoRecord] = field(default_factory=dict)
    version: int = STATE_VERSION
    revision: int = 0

    @classmethod
    def empty(cls, playlist_url: str) -> AutomationState:
        return cls(playlist_url=playlist_url)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "revision": self.revision,
            "playlist_url": self.playlist_url,
            "last_known_video_id": self.last_known_video_id,
            "videos": {
                video_id: record.to_dict()
                for video_id, record in sorted(self.videos.items())
            },
        }

    @classmethod
    def from_dict(cls, data: object) -> AutomationState:
        payload = _object(data, "automation state")
        version = _integer(payload, "version")
        if version != STATE_VERSION:
            raise ValueError(f"unsupported automation state version: {version}")
        revision = _integer(payload, "revision", default=0)
        if revision < 0:
            raise ValueError("automation state revision must not be negative")
        raw_videos = _object(payload.get("videos"), "automation state videos")
        videos: dict[str, VideoRecord] = {}
        for video_id, raw_record in raw_videos.items():
            if not isinstance(video_id, str) or not video_id:
                raise ValueError("automation state video keys must be non-empty strings")
            record = VideoRecord.from_dict(raw_record)
            if record.video_id != video_id:
                raise ValueError(
                    f"automation state video key {video_id!r} does not match its record"
                )
            videos[video_id] = record
        return cls(
            version=version,
            revision=revision,
            playlist_url=_string(payload, "playlist_url"),
            last_known_video_id=_optional_string(payload, "last_known_video_id"),
            videos=videos,
        )


@dataclass(frozen=True, slots=True)
class RunRecord:
    run_id: str
    started_at: str
    outcome: RunOutcome
    playlist_url: str = ""
    completed_at: str | None = None
    discovered_video_ids: tuple[str, ...] = ()
    selected_video_ids: tuple[str, ...] = ()
    downloaded_video_ids: tuple[str, ...] = ()
    import_job_id: str | None = None
    errors: tuple[str, ...] = ()
    retryable: bool = False
    status: RunStatus = RunStatus.SUCCESS
    error: str | None = None
    version: int = RUN_RECORD_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "run_id": self.run_id,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "finished_at": self.completed_at,
            "outcome": self.outcome.value,
            "playlist_url": self.playlist_url,
            "discovered_video_ids": list(self.discovered_video_ids),
            "selected_video_ids": list(self.selected_video_ids),
            "downloaded_video_ids": list(self.downloaded_video_ids),
            "import_job_id": self.import_job_id,
            "errors": list(self.errors),
            "retryable": self.retryable,
            "status": self.status.value,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: object) -> RunRecord:
        payload = _object(data, "automation run record")
        version = _integer(payload, "version")
        if version != RUN_RECORD_VERSION:
            raise ValueError(f"unsupported automation run record version: {version}")
        try:
            outcome = RunOutcome(_string(payload, "outcome"))
        except ValueError as exc:
            raise ValueError("automation run record outcome is invalid") from exc
        try:
            status = RunStatus(payload.get("status", RunStatus.SUCCESS.value))
        except (TypeError, ValueError) as exc:
            raise ValueError("automation run record status is invalid") from exc
        return cls(
            version=version,
            run_id=_string(payload, "run_id"),
            started_at=_string(payload, "started_at"),
            completed_at=_optional_string_value(
                payload.get("completed_at", payload.get("finished_at")),
                "completed_at",
            ),
            outcome=outcome,
            playlist_url=_string(payload, "playlist_url"),
            discovered_video_ids=_string_tuple(payload, "discovered_video_ids"),
            selected_video_ids=_string_tuple(payload, "selected_video_ids"),
            downloaded_video_ids=_string_tuple(
                payload,
                "downloaded_video_ids",
                default=(),
            ),
            import_job_id=_optional_string(payload, "import_job_id"),
            errors=_string_tuple(payload, "errors", default=()),
            retryable=_boolean(payload, "retryable", default=False),
            status=status,
            error=_optional_string(payload, "error"),
        )


@dataclass(frozen=True, slots=True)
class InProgressRunRecord:
    run_id: str
    started_at: str
    playlist_url: str
    pid: int | None = None
    status: str = "in_progress"
    version: int = RUN_MARKER_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "run_id": self.run_id,
            "started_at": self.started_at,
            "playlist_url": self.playlist_url,
            "pid": self.pid,
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, data: object) -> InProgressRunRecord:
        payload = _object(data, "automation in-progress run record")
        version = _integer(payload, "version")
        if version != RUN_MARKER_VERSION:
            raise ValueError(
                f"unsupported automation in-progress run record version: {version}"
            )
        status = _string(payload, "status")
        if status != "in_progress":
            raise ValueError("automation in-progress run record status is invalid")
        return cls(
            version=version,
            run_id=_string(payload, "run_id"),
            started_at=_string(payload, "started_at"),
            playlist_url=_string(payload, "playlist_url"),
            pid=_optional_positive_integer(payload, "pid"),
            status=status,
        )


StateMutation = Callable[[AutomationState], AutomationState]


class StateStore:
    """Revisioned state persistence with lock-scoped transactional updates."""

    def __init__(
        self,
        settings: config.AutomationSettings | None = None,
    ) -> None:
        self.settings = _settings(settings)

    @property
    def path(self) -> Path:
        return self.settings.state_path

    def load(self) -> AutomationState:
        with advisory_file_lock(
            _state_lock_path(self.path),
            "Timed out waiting for the automation state lock",
        ):
            return _load_state_unlocked(self.settings)

    def save(self, state: AutomationState) -> AutomationState:
        with advisory_file_lock(
            _state_lock_path(self.path),
            "Timed out waiting for the automation state lock",
        ):
            current = _load_state_unlocked(self.settings)
            persisted = _next_revision(
                state,
                current_revision=current.revision,
                configured_playlist_url=self.settings.playlist_url,
            )
            _atomic_write_json(self.path, persisted.to_dict())
            return persisted

    def update(self, mutation: StateMutation) -> AutomationState:
        with advisory_file_lock(
            _state_lock_path(self.path),
            "Timed out waiting for the automation state lock",
        ):
            current = _load_state_unlocked(self.settings)
            candidate = mutation(current)
            if not isinstance(candidate, AutomationState):
                raise AutomationStateError(
                    "Automation state mutation must return an AutomationState"
                )
            persisted = _next_revision(
                candidate,
                current_revision=current.revision,
                configured_playlist_url=self.settings.playlist_url,
            )
            _atomic_write_json(self.path, persisted.to_dict())
            return persisted


def ensure_automation_directories(
    settings: config.AutomationSettings | None = None,
) -> config.AutomationSettings:
    resolved = _settings(settings)
    for path in (
        resolved.state_path.parent,
        resolved.runs_dir,
        resolved.logs_dir,
        resolved.diagnostics_dir,
        resolved.chromium_profile_dir,
    ):
        path.mkdir(parents=True, exist_ok=True)
    return resolved


def load_state(
    settings: config.AutomationSettings | None = None,
) -> AutomationState:
    return StateStore(settings).load()


def save_state(
    state: AutomationState,
    settings: config.AutomationSettings | None = None,
) -> Path:
    store = StateStore(settings)
    store.save(state)
    return store.path


def load_run_record(
    run_id: str,
    settings: config.AutomationSettings | None = None,
) -> RunRecord | None:
    resolved = _settings(settings)
    path = _run_record_path(resolved.runs_dir, run_id)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return RunRecord.from_dict(payload)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise AutomationStateError(f"Cannot read automation run record {path}: {exc}") from exc


def save_run_record(
    record: RunRecord,
    settings: config.AutomationSettings | None = None,
) -> Path:
    resolved = _settings(settings)
    path = _run_record_path(resolved.runs_dir, record.run_id)
    with advisory_file_lock(
        _run_lock_path(resolved.runs_dir, record.run_id),
        f"Timed out waiting for automation run record lock {record.run_id!r}",
    ):
        if path.exists():
            raise RunRecordAlreadyExistsError(
                f"Automation run record {record.run_id!r} already exists"
            )
        _atomic_write_json(path, record.to_dict())
    return path


def save_in_progress_run_record(
    record: InProgressRunRecord,
    settings: config.AutomationSettings | None = None,
) -> Path:
    resolved = _settings(settings)
    path = _in_progress_run_record_path(resolved.runs_dir, record.run_id)
    final_path = _run_record_path(resolved.runs_dir, record.run_id)
    with advisory_file_lock(
        _run_lock_path(resolved.runs_dir, record.run_id),
        f"Timed out waiting for automation run marker lock {record.run_id!r}",
    ):
        if path.exists() or final_path.exists():
            raise RunRecordAlreadyExistsError(
                f"Automation run marker {record.run_id!r} already exists"
            )
        _atomic_write_json(path, record.to_dict())
    return path


def load_in_progress_run_record(
    run_id: str,
    settings: config.AutomationSettings | None = None,
) -> InProgressRunRecord | None:
    resolved = _settings(settings)
    path = _in_progress_run_record_path(resolved.runs_dir, run_id)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        record = InProgressRunRecord.from_dict(payload)
        if record.run_id != run_id:
            raise ValueError(
                f"automation run marker filename {run_id!r} does not match its record"
            )
        return record
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise AutomationStateError(f"Cannot read automation run marker {path}: {exc}") from exc


def load_latest_run_record(
    settings: config.AutomationSettings | None = None,
) -> RunRecord | None:
    resolved = _settings(settings)
    if not resolved.runs_dir.exists():
        return None
    records = [
        record
        for path in resolved.runs_dir.glob("*.json")
        if not path.name.endswith(RUN_MARKER_SUFFIX)
        and (record := load_run_record(path.stem, resolved)) is not None
    ]
    return max(records, key=lambda record: (record.started_at, record.run_id), default=None)


def load_latest_in_progress_run_record(
    settings: config.AutomationSettings | None = None,
) -> InProgressRunRecord | None:
    resolved = _settings(settings)
    records = [
        record
        for run_id in list_in_progress_run_ids(resolved)
        if (record := load_in_progress_run_record(run_id, resolved)) is not None
    ]
    return max(records, key=lambda record: (record.started_at, record.run_id), default=None)


def list_in_progress_run_ids(
    settings: config.AutomationSettings | None = None,
) -> tuple[str, ...]:
    resolved = _settings(settings)
    if not resolved.runs_dir.exists():
        return ()
    run_ids: list[str] = []
    for path in sorted(resolved.runs_dir.glob(f"*{RUN_MARKER_SUFFIX}")):
        run_id = path.name[: -len(RUN_MARKER_SUFFIX)]
        _validate_run_id(run_id)
        run_ids.append(run_id)
    return tuple(run_ids)


def remove_in_progress_run_record(
    run_id: str,
    settings: config.AutomationSettings | None = None,
) -> None:
    resolved = _settings(settings)
    path = _in_progress_run_record_path(resolved.runs_dir, run_id)
    with advisory_file_lock(
        _run_lock_path(resolved.runs_dir, run_id),
        f"Timed out waiting for automation run marker lock {run_id!r}",
    ):
        try:
            path.unlink()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise AutomationStateError(
                f"Cannot remove automation run marker {path}: {exc}"
            ) from exc


def _settings(
    settings: config.AutomationSettings | None,
) -> config.AutomationSettings:
    return config.load_automation_settings() if settings is None else settings


def _state_lock_path(state_path: Path) -> Path:
    return state_path.with_name(f".{state_path.name}.lock")


def _load_state_unlocked(settings: config.AutomationSettings) -> AutomationState:
    path = settings.state_path
    if not path.exists():
        return AutomationState.empty(settings.playlist_url)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        state = AutomationState.from_dict(payload)
        _ensure_playlist_matches(state.playlist_url, settings.playlist_url)
        return state
    except FileNotFoundError:
        return AutomationState.empty(settings.playlist_url)
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise AutomationStateError(f"Cannot read automation state {path}: {exc}") from exc


def _next_revision(
    state: AutomationState,
    *,
    current_revision: int,
    configured_playlist_url: str,
) -> AutomationState:
    if state.revision != current_revision:
        raise StateRevisionConflictError(
            "Cannot save stale automation state: "
            f"expected revision {current_revision}, got {state.revision}"
        )
    _ensure_playlist_matches(state.playlist_url, configured_playlist_url)
    try:
        validated = AutomationState.from_dict(state.to_dict())
    except (TypeError, ValueError) as exc:
        raise AutomationStateError(f"Cannot validate automation state: {exc}") from exc
    return replace(validated, revision=current_revision + 1)


def _ensure_playlist_matches(persisted_url: str, configured_url: str) -> None:
    persisted_id = _youtube_playlist_id(persisted_url)
    configured_id = _youtube_playlist_id(configured_url)
    if persisted_id is None or persisted_id != configured_id:
        raise PlaylistStateMismatchError(
            "Persisted playlist state "
            f"{persisted_id or persisted_url!r} does not match configured playlist "
            f"{configured_id or configured_url!r}"
        )


def _youtube_playlist_id(url: str) -> str | None:
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if hostname != "youtube.com" and not hostname.endswith(".youtube.com"):
        return None
    playlist_ids = {
        value.strip()
        for value in parse_qs(
            parsed.query,
            keep_blank_values=True,
        ).get("list", [])
        if value.strip()
    }
    if len(playlist_ids) != 1:
        return None
    return playlist_ids.pop()


def _run_record_path(runs_dir: Path, run_id: str) -> Path:
    _validate_run_id(run_id)
    return runs_dir / f"{run_id}.json"


def _in_progress_run_record_path(runs_dir: Path, run_id: str) -> Path:
    _validate_run_id(run_id)
    return runs_dir / f"{run_id}{RUN_MARKER_SUFFIX}"


def _run_lock_path(runs_dir: Path, run_id: str) -> Path:
    digest = sha256(run_id.encode("utf-8")).hexdigest()[:16]
    return runs_dir / f".run-{digest}.lock"


def _validate_run_id(run_id: str) -> None:
    if _RUN_ID_PATTERN.fullmatch(run_id) is None or run_id in {".", ".."}:
        raise AutomationStateError(
            "Automation run ID must be 1-128 filename-safe letters, digits, dots, "
            "underscores, or hyphens"
        )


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
        raise AutomationStateError(f"Cannot write automation state {path}: {exc}") from exc
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _object(data: object, description: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError(f"{description} must be a JSON object")
    return data


def _string(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value


def _optional_string(data: dict[str, Any], key: str) -> str | None:
    return _optional_string_value(data.get(key), key)


def _optional_string_value(value: object, key: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{key} must be a string or null")
    return value


def _integer(
    data: dict[str, Any],
    key: str,
    *,
    default: int | None = None,
) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{key} must be an integer")
    return value


def _optional_positive_integer(data: dict[str, Any], key: str) -> int | None:
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{key} must be a positive integer or null")
    return value


def _boolean(data: dict[str, Any], key: str, *, default: bool) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _video_status(data: dict[str, Any], key: str) -> VideoStatus:
    try:
        return VideoStatus(_string(data, key))
    except ValueError as exc:
        raise ValueError(f"{key} is not a recognized video status") from exc


def _string_tuple(
    data: dict[str, Any],
    key: str,
    *,
    default: tuple[str, ...] | None = None,
) -> tuple[str, ...]:
    value = data.get(key, list(default) if default is not None else None)
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{key} must be an array of strings")
    return tuple(value)


def _bounded_consumed_import_job_ids(job_ids: tuple[str, ...]) -> tuple[str, ...]:
    unique_recent: list[str] = []
    seen: set[str] = set()
    for job_id in reversed(job_ids):
        if job_id in seen:
            continue
        seen.add(job_id)
        unique_recent.append(job_id)
        if len(unique_recent) == MAX_CONSUMED_IMPORT_JOB_IDS:
            break
    return tuple(reversed(unique_recent))


__all__ = [
    "AutomationState",
    "AutomationStateError",
    "InProgressRunRecord",
    "MAX_CONSUMED_IMPORT_JOB_IDS",
    "PlaylistStateMismatchError",
    "RunRecord",
    "RunRecordAlreadyExistsError",
    "StateRevisionConflictError",
    "StateStore",
    "VideoRecord",
    "ensure_automation_directories",
    "list_in_progress_run_ids",
    "load_in_progress_run_record",
    "load_latest_in_progress_run_record",
    "load_latest_run_record",
    "load_run_record",
    "load_state",
    "remove_in_progress_run_record",
    "save_in_progress_run_record",
    "save_run_record",
    "save_state",
]
