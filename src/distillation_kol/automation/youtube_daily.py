"""Single-run coordinator for idempotent daily YouTube automation."""

from __future__ import annotations

import asyncio
import inspect
import os
import re
import uuid
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import config
from ..file_lock import advisory_file_lock
from ..import_center import active_job, load_job, start_import_job
from . import (
    AutomationState,
    ChromiumExtensionDownloader,
    DownloaderConfigError,
    DownloaderError,
    PlaylistVideo,
    RunOutcome,
    RunRecord,
    RunStatus,
    StateStore,
    VideoRecord,
    VideoStatus,
)
from .playlist import discover_playlist_videos, select_playlist_videos
from .state import AutomationStateError, ensure_automation_directories, save_run_record

_ACTIVE_IMPORT_STATUSES = {"queued", "running"}
_TERMINAL_IMPORT_STATUSES = {"completed", "completed_with_errors", "failed"}
_SAFE_BASELINE_DOWNLOAD_STATUSES = {
    VideoStatus.DOWNLOADED,
    VideoStatus.FAILED,
    VideoStatus.FORMAT_UNAVAILABLE,
}
_SAFE_BASELINE_FINAL_STATUSES = {
    VideoStatus.DOWNLOADED,
    VideoStatus.IMPORT_RUNNING,
    VideoStatus.COMPLETED,
    VideoStatus.COMPLETED_WITH_ERRORS,
    VideoStatus.FAILED,
    VideoStatus.FORMAT_UNAVAILABLE,
}
_URL_PATTERN = re.compile(r"https?://[^\s<>'\"]+")
_SENSITIVE_PATTERN = re.compile(
    r"(?i)\b(authorization|cookie|token|signature|sig|key|credential)"
    r"\s*[:=]\s*[^\s,;]+"
)


@dataclass(frozen=True, slots=True)
class RunResult:
    """Typed result and immutable persisted summary for one attempted run."""

    run_id: str
    started_at: str
    finished_at: str
    outcome: RunOutcome
    status: RunStatus
    discovered_video_ids: tuple[str, ...] = ()
    selected_video_ids: tuple[str, ...] = ()
    downloaded_video_ids: tuple[str, ...] = ()
    import_job_id: str | None = None
    errors: tuple[str, ...] = ()
    retryable: bool = False

    def to_run_record(self, playlist_url: str) -> RunRecord:
        return RunRecord(
            run_id=self.run_id,
            started_at=self.started_at,
            completed_at=self.finished_at,
            outcome=self.outcome,
            status=self.status,
            playlist_url=playlist_url,
            discovered_video_ids=self.discovered_video_ids,
            selected_video_ids=self.selected_video_ids,
            downloaded_video_ids=self.downloaded_video_ids,
            import_job_id=self.import_job_id,
            errors=self.errors,
            retryable=self.retryable,
            error=self.errors[0] if self.errors else None,
        )


@dataclass(slots=True)
class _RunProgress:
    discovered: list[str]
    selected: list[str]
    downloaded: list[str]
    errors: list[str]
    retryable: bool = False
    import_job_id: str | None = None


class _AsyncPlaylistPage:
    """Adapt the downloader's sync Playwright page to Task-2's async protocol."""

    def __init__(self, page: Any) -> None:
        self._page = page

    async def goto(self, url: str, **kwargs: object) -> object:
        return self._page.goto(url, **kwargs)

    async def wait_for_selector(self, selector: str, **kwargs: object) -> object:
        return self._page.wait_for_selector(selector, **kwargs)

    async def eval_on_selector_all(
        self,
        selector: str,
        expression: str,
    ) -> object:
        return self._page.eval_on_selector_all(selector, expression)


def run_youtube_daily(
    dry_run: bool = False,
    *,
    settings: config.AutomationSettings | None = None,
    db_path: str | Path | None = None,
    lock_timeout_seconds: float = 0.25,
) -> RunResult:
    """Run one locked discovery/download/import cycle."""
    started = _utc_now()
    run_id = _new_run_id(started)
    started_at = started.isoformat()
    try:
        resolved = (
            config.load_automation_settings() if settings is None else settings
        )
    except config.AutomationConfigError as exc:
        return RunResult(
            run_id=run_id,
            started_at=started_at,
            finished_at=_utc_now().isoformat(),
            outcome=RunOutcome.CONFIGURATION_ERROR,
            status=RunStatus.FAILURE,
            errors=(_safe_error(exc),),
            retryable=False,
        )

    run_lock = advisory_file_lock(
        resolved.root / ".youtube-daily.lock",
        "Another YouTube automation run is already active",
        timeout_seconds=lock_timeout_seconds,
    )
    try:
        run_lock.__enter__()
    except TimeoutError:
        return RunResult(
            run_id=run_id,
            started_at=started_at,
            finished_at=_utc_now().isoformat(),
            outcome=RunOutcome.ALREADY_RUNNING,
            status=RunStatus.ALREADY_RUNNING,
        )
    except OSError as exc:
        return RunResult(
            run_id=run_id,
            started_at=started_at,
            finished_at=_utc_now().isoformat(),
            outcome=RunOutcome.RETRYABLE_FAILURE,
            status=RunStatus.FAILURE,
            errors=(_safe_error(exc),),
            retryable=True,
        )

    try:
        return _run_locked(
            run_id=run_id,
            started_at=started_at,
            dry_run=dry_run,
            settings=resolved,
            db_path=db_path,
        )
    finally:
        run_lock.__exit__(None, None, None)


def _run_locked(
    *,
    run_id: str,
    started_at: str,
    dry_run: bool,
    settings: config.AutomationSettings,
    db_path: str | Path | None,
) -> RunResult:
    progress = _RunProgress(discovered=[], selected=[], downloaded=[], errors=[])
    try:
        ensure_automation_directories(settings)
        store = StateStore(settings)
        if not dry_run:
            sync_errors, sync_retryable = _synchronize_import_jobs(
                store,
                settings=settings,
                db_path=db_path,
            )
            progress.errors.extend(sync_errors)
            progress.retryable = sync_retryable
        state = store.load()
        first_state = state.last_known_video_id is None and not state.videos
        entries, selected, browser_error = _discover_and_download(
            store=store,
            state=state,
            first_state=first_state,
            run_id=run_id,
            dry_run=dry_run,
            settings=settings,
            progress=progress,
        )
        if browser_error is not None:
            outcome, status, retryable = browser_error
            return _finish(
                run_id,
                started_at,
                settings,
                progress,
                outcome=outcome,
                status=status,
                retryable=retryable,
            )
        if dry_run:
            return _finish(
                run_id,
                started_at,
                settings,
                progress,
                outcome=RunOutcome.DRY_RUN,
                status=RunStatus.SUCCESS,
                retryable=False,
            )

        if selected:
            _advance_baseline(store, entries, first_state=first_state)

        pending = _downloaded_records(store.load())
        for video_id, _ in pending:
            _append_unique(progress.downloaded, video_id)

        import_outcome = _start_or_defer_import(
            store=store,
            pending=pending,
            settings=settings,
            db_path=db_path,
            progress=progress,
        )
        if import_outcome is not None:
            outcome, status = import_outcome
            if progress.errors and outcome in {
                RunOutcome.COMPLETED,
                RunOutcome.DOWNLOADED_IMPORT_STARTED,
            }:
                outcome = RunOutcome.COMPLETED_WITH_ERRORS
            return _finish(
                run_id,
                started_at,
                settings,
                progress,
                outcome=outcome,
                status=status,
                retryable=progress.retryable,
            )

        if progress.errors:
            if progress.downloaded:
                outcome = RunOutcome.COMPLETED_WITH_ERRORS
                status = RunStatus.SUCCESS
            elif progress.retryable:
                outcome = RunOutcome.RETRYABLE_FAILURE
                status = RunStatus.FAILURE
            else:
                outcome = RunOutcome.COMPLETED_WITH_ERRORS
                status = RunStatus.SUCCESS
        elif _has_import_running(store.load()):
            outcome = RunOutcome.IMPORT_RUNNING
            status = RunStatus.DEFERRED
        else:
            outcome = RunOutcome.NO_NEW_VIDEO
            status = RunStatus.SUCCESS
        return _finish(
            run_id,
            started_at,
            settings,
            progress,
            outcome=outcome,
            status=status,
            retryable=progress.retryable,
        )
    except (AutomationStateError, OSError, ValueError) as exc:
        progress.errors.append(_safe_error(exc))
        progress.retryable = True
        return _finish(
            run_id,
            started_at,
            settings,
            progress,
            outcome=RunOutcome.RETRYABLE_FAILURE,
            status=RunStatus.FAILURE,
            retryable=True,
        )
    except Exception as exc:
        progress.errors.append(_safe_error(exc))
        progress.retryable = True
        return _finish(
            run_id,
            started_at,
            settings,
            progress,
            outcome=RunOutcome.RETRYABLE_FAILURE,
            status=RunStatus.FAILURE,
            retryable=True,
        )


def _discover_and_download(
    *,
    store: StateStore,
    state: AutomationState,
    first_state: bool,
    run_id: str,
    dry_run: bool,
    settings: config.AutomationSettings,
    progress: _RunProgress,
) -> tuple[
    list[PlaylistVideo],
    list[PlaylistVideo],
    tuple[RunOutcome, RunStatus, bool] | None,
]:
    entries: list[PlaylistVideo] = []
    selected: list[PlaylistVideo] = []
    configuration_failure = False
    try:
        with ChromiumExtensionDownloader(settings) as downloader:
            if downloader.context is None:
                raise DownloaderConfigError(
                    "browser_context_missing",
                    "Chromium started without an automation browser context.",
                )
            page = downloader.context.new_page()
            try:
                entries = _discover(page, settings)
            finally:
                with suppress(Exception):
                    page.close()
            progress.discovered.extend(entry.video_id for entry in entries)
            selected = select_playlist_videos(
                entries,
                state,
                settings,
                max_videos=settings.max_videos_per_run,
                now=_utc_now(),
            )
            progress.selected.extend(entry.video_id for entry in selected)
            if dry_run:
                return entries, selected, None

            for entry in selected:
                try:
                    reusable = _prepare_download(store, entry, run_id)
                except Exception as exc:
                    progress.errors.append(_safe_error(exc))
                    progress.retryable = True
                    break
                if reusable is not None:
                    _complete_download(store, entry.video_id, reusable)
                    _append_unique(progress.downloaded, entry.video_id)
                    continue
                try:
                    downloaded_path = downloader.download(entry)
                except DownloaderError as exc:
                    message = _downloader_error(exc)
                    _fail_download(store, entry.video_id, message, exc.retryable)
                    progress.errors.append(message)
                    progress.retryable = progress.retryable or exc.retryable
                    if isinstance(exc, DownloaderConfigError):
                        configuration_failure = True
                        break
                    continue
                except Exception as exc:
                    message = _safe_error(exc)
                    _fail_download(store, entry.video_id, message, True)
                    progress.errors.append(message)
                    progress.retryable = True
                    continue
                _complete_download(store, entry.video_id, downloaded_path)
                _append_unique(progress.downloaded, entry.video_id)
    except DownloaderConfigError as exc:
        message = _downloader_error(exc)
        progress.errors.append(message)
        return (
            entries,
            selected,
            (RunOutcome.CONFIGURATION_ERROR, RunStatus.FAILURE, False),
        )
    except DownloaderError as exc:
        message = _downloader_error(exc)
        progress.errors.append(message)
        return (
            entries,
            selected,
            (RunOutcome.RETRYABLE_FAILURE, RunStatus.FAILURE, exc.retryable),
        )
    except Exception as exc:
        progress.errors.append(_safe_error(exc))
        return (
            entries,
            selected,
            (RunOutcome.RETRYABLE_FAILURE, RunStatus.FAILURE, True),
        )
    if configuration_failure and not progress.downloaded:
        return (
            entries,
            selected,
            (RunOutcome.CONFIGURATION_ERROR, RunStatus.FAILURE, False),
        )
    return entries, selected, None


def _discover(
    page: Any,
    settings: config.AutomationSettings,
) -> list[PlaylistVideo]:
    result = discover_playlist_videos(_AsyncPlaylistPage(page), settings)
    if inspect.isawaitable(result):
        return list(asyncio.run(result))
    return list(result)


def _prepare_download(
    store: StateStore,
    entry: PlaylistVideo,
    run_id: str,
) -> Path | None:
    reusable: Path | None = None

    def mutation(state: AutomationState) -> AutomationState:
        nonlocal reusable
        now = _utc_now().isoformat()
        current = state.videos.get(entry.video_id)
        if current is not None and current.download_path:
            candidate = Path(current.download_path)
            if candidate.is_file():
                reusable = candidate.resolve()
        record = VideoRecord(
            video_id=entry.video_id,
            title=entry.title,
            url=entry.url,
            first_seen_at=current.first_seen_at if current else now,
            download_status=VideoStatus.DOWNLOADING,
            download_path=str(reusable) if reusable is not None else None,
            attempt_count=(current.attempt_count if current else 0) + 1,
            error=None,
            import_job_id=None,
            final_status=VideoStatus.DOWNLOADING,
            completed_at=None,
            retryable=False,
            updated_at=now,
            processing_run_id=run_id,
        )
        videos = dict(state.videos)
        videos[entry.video_id] = record
        return replace(state, videos=videos)

    store.update(mutation)
    return reusable


def _complete_download(store: StateStore, video_id: str, path: Path) -> None:
    resolved_path = str(path.expanduser().resolve())

    def mutation(state: AutomationState) -> AutomationState:
        record = state.videos[video_id]
        videos = dict(state.videos)
        videos[video_id] = replace(
            record,
            download_status=VideoStatus.DOWNLOADED,
            download_path=resolved_path,
            error=None,
            final_status=VideoStatus.DOWNLOADED,
            completed_at=None,
            retryable=False,
            updated_at=_utc_now().isoformat(),
            processing_run_id=None,
        )
        return replace(state, videos=videos)

    store.update(mutation)


def _fail_download(
    store: StateStore,
    video_id: str,
    error: str,
    retryable: bool,
) -> None:
    def mutation(state: AutomationState) -> AutomationState:
        record = state.videos[video_id]
        videos = dict(state.videos)
        videos[video_id] = replace(
            record,
            download_status=VideoStatus.FAILED,
            download_path=None,
            error=error,
            final_status=VideoStatus.FAILED,
            completed_at=None,
            retryable=retryable,
            updated_at=_utc_now().isoformat(),
            processing_run_id=None,
        )
        return replace(state, videos=videos)

    store.update(mutation)


def _advance_baseline(
    store: StateStore,
    entries: list[PlaylistVideo],
    *,
    first_state: bool,
) -> None:
    def mutation(state: AutomationState) -> AutomationState:
        candidate = _safe_baseline_candidate(entries, state, first_state=first_state)
        if candidate is None or candidate == state.last_known_video_id:
            return state
        return replace(state, last_known_video_id=candidate)

    store.update(mutation)


def _safe_baseline_candidate(
    entries: list[PlaylistVideo],
    state: AutomationState,
    *,
    first_state: bool,
) -> str | None:
    if not entries:
        return state.last_known_video_id
    if first_state:
        newest = entries[0]
        return (
            newest.video_id
            if _record_is_safe_for_baseline(state.videos.get(newest.video_id))
            else state.last_known_video_id
        )

    boundary = next(
        (
            position
            for position, entry in enumerate(entries)
            if entry.video_id == state.last_known_video_id
        ),
        None,
    )
    position = len(entries) - 1 if boundary is None else boundary - 1
    candidate = state.last_known_video_id
    while position >= 0:
        entry = entries[position]
        if not _record_is_safe_for_baseline(state.videos.get(entry.video_id)):
            break
        candidate = entry.video_id
        position -= 1
    return candidate


def _record_is_safe_for_baseline(record: VideoRecord | None) -> bool:
    return record is not None and (
        record.download_status in _SAFE_BASELINE_DOWNLOAD_STATUSES
        or record.final_status in _SAFE_BASELINE_FINAL_STATUSES
    )


def _synchronize_import_jobs(
    store: StateStore,
    *,
    settings: config.AutomationSettings,
    db_path: str | Path | None,
) -> tuple[list[str], bool]:
    errors: list[str] = []
    retryable = False
    state = store.load()
    job_ids = {
        record.import_job_id
        for record in state.videos.values()
        if record.import_job_id
    }
    for job_id in sorted(job_ids):
        try:
            job = load_job(job_id)
            if job is None:
                raise RuntimeError(f"Import job {job_id} could not be loaded.")
            if not _job_matches_scope(job, settings=settings, db_path=db_path):
                raise RuntimeError(
                    f"Import job {job_id} does not belong to the configured KOL and database."
                )
            status = str(job.get("status", ""))
            if status not in _ACTIVE_IMPORT_STATUSES | _TERMINAL_IMPORT_STATUSES:
                raise RuntimeError(
                    f"Import job {job_id} has unsupported status {status!r}."
                )
            file_paths = _job_file_paths(job)
            missing_paths = [
                record.download_path
                for record in state.videos.values()
                if record.import_job_id == job_id
                and _normalized_path(record.download_path) not in file_paths
            ]
            if missing_paths:
                raise RuntimeError(
                    f"Import job {job_id} did not include every assigned downloaded file."
                )
            error = _job_error(job, status)
            _apply_import_status(
                store,
                job_id=job_id,
                status=status,
                file_paths=file_paths,
                error=error,
                completed_at=_job_finished_at(job),
            )
            if status == "failed":
                errors.append(error)
                retryable = True
            elif status == "completed_with_errors":
                errors.append(error)
        except Exception as exc:
            message = _safe_error(exc)
            _apply_import_status(
                store,
                job_id=job_id,
                status="failed",
                file_paths=None,
                error=message,
                completed_at=None,
            )
            errors.append(message)
            retryable = True
    return errors, retryable


def _apply_import_status(
    store: StateStore,
    *,
    job_id: str,
    status: str,
    file_paths: set[str] | None,
    error: str | None,
    completed_at: str | None,
) -> None:
    def mutation(state: AutomationState) -> AutomationState:
        videos = dict(state.videos)
        now = _utc_now().isoformat()
        for video_id, record in state.videos.items():
            if record.import_job_id != job_id:
                continue
            normalized_path = _normalized_path(record.download_path)
            record_status = status
            record_error = error
            if file_paths is not None and (
                normalized_path is None or normalized_path not in file_paths
            ):
                record_status = "failed"
                record_error = (
                    f"Import job {job_id} did not include downloaded file "
                    f"for video {video_id}."
                )
            if record_status in _ACTIVE_IMPORT_STATUSES:
                videos[video_id] = replace(
                    record,
                    download_status=VideoStatus.DOWNLOADED,
                    final_status=VideoStatus.IMPORT_RUNNING,
                    error=None,
                    completed_at=None,
                    retryable=False,
                    updated_at=now,
                    processing_run_id=None,
                )
            elif record_status == "completed":
                videos[video_id] = replace(
                    record,
                    download_status=VideoStatus.DOWNLOADED,
                    final_status=VideoStatus.COMPLETED,
                    error=None,
                    completed_at=completed_at or now,
                    retryable=False,
                    updated_at=now,
                    processing_run_id=None,
                )
            elif record_status == "completed_with_errors":
                videos[video_id] = replace(
                    record,
                    download_status=VideoStatus.DOWNLOADED,
                    final_status=VideoStatus.COMPLETED_WITH_ERRORS,
                    error=record_error,
                    completed_at=completed_at or now,
                    retryable=False,
                    updated_at=now,
                    processing_run_id=None,
                )
            else:
                videos[video_id] = replace(
                    record,
                    download_status=VideoStatus.DOWNLOADED,
                    final_status=VideoStatus.FAILED,
                    error=record_error or f"Import job {job_id} failed.",
                    completed_at=completed_at,
                    retryable=True,
                    updated_at=now,
                    processing_run_id=None,
                )
        return replace(state, videos=videos)

    store.update(mutation)


def _downloaded_records(state: AutomationState) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str, str]] = []
    terminal = {
        VideoStatus.IMPORT_RUNNING,
        VideoStatus.COMPLETED,
        VideoStatus.COMPLETED_WITH_ERRORS,
    }
    for video_id, record in state.videos.items():
        if (
            record.download_status != VideoStatus.DOWNLOADED
            or record.final_status in terminal
            or not record.download_path
        ):
            continue
        path = Path(record.download_path)
        if not path.is_file():
            continue
        candidates.append((record.first_seen_at, video_id, str(path.resolve())))
    candidates.sort()
    return [(video_id, path) for _, video_id, path in candidates]


def _start_or_defer_import(
    *,
    store: StateStore,
    pending: list[tuple[str, str]],
    settings: config.AutomationSettings,
    db_path: str | Path | None,
    progress: _RunProgress,
) -> tuple[RunOutcome, RunStatus] | None:
    try:
        current = active_job(settings.kol_id, db_path=db_path)
        if current is not None and not _job_matches_scope(
            current,
            settings=settings,
            db_path=db_path,
        ):
            raise RuntimeError(
                "Import center returned an active job for a different KOL or database."
            )
    except Exception as exc:
        message = _safe_error(exc)
        progress.errors.append(message)
        progress.retryable = True
        if pending:
            _mark_import_start_failed(store, pending, message)
        return RunOutcome.RETRYABLE_FAILURE, RunStatus.FAILURE

    if current is not None:
        if pending:
            return RunOutcome.DEFERRED, RunStatus.DEFERRED
        return RunOutcome.IMPORT_RUNNING, RunStatus.DEFERRED
    if not pending:
        return None

    paths = [path for _, path in pending]
    try:
        job = start_import_job(settings.kol_id, paths, db_path=db_path)
        if not isinstance(job, dict) or not isinstance(job.get("id"), str):
            raise RuntimeError("Import center returned an invalid job.")
        if not _job_matches_scope(job, settings=settings, db_path=db_path):
            raise RuntimeError(
                "Import center returned a job for a different KOL or database."
            )
        requested_paths = {_normalized_path(path) for path in paths}
        job_paths = _job_file_paths(job)
        if None in requested_paths or not requested_paths.issubset(job_paths):
            return RunOutcome.DEFERRED, RunStatus.DEFERRED
        progress.import_job_id = job["id"]
        _mark_import_running(store, pending, job["id"])
    except Exception as exc:
        message = _safe_error(exc)
        progress.errors.append(message)
        progress.retryable = True
        _mark_import_start_failed(store, pending, message)
        return RunOutcome.RETRYABLE_FAILURE, RunStatus.FAILURE

    try:
        refreshed = load_job(progress.import_job_id)
        if refreshed is not None:
            if not _job_matches_scope(refreshed, settings=settings, db_path=db_path):
                raise RuntimeError(
                    "The started import job was reloaded from a different KOL or database."
                )
            status = str(refreshed.get("status", ""))
            if status in _ACTIVE_IMPORT_STATUSES:
                return RunOutcome.DOWNLOADED_IMPORT_STARTED, RunStatus.SUCCESS
            if status not in _TERMINAL_IMPORT_STATUSES:
                raise RuntimeError(
                    f"Started import job has unsupported status {status!r}."
                )
            _apply_import_status(
                store,
                job_id=progress.import_job_id,
                status=status,
                file_paths=_job_file_paths(refreshed),
                error=_job_error(refreshed, status),
                completed_at=_job_finished_at(refreshed),
            )
            if status == "completed":
                return RunOutcome.COMPLETED, RunStatus.SUCCESS
            if status == "completed_with_errors":
                progress.errors.append(_job_error(refreshed, status))
                return RunOutcome.COMPLETED_WITH_ERRORS, RunStatus.SUCCESS
            progress.errors.append(_job_error(refreshed, status))
            progress.retryable = True
            return RunOutcome.RETRYABLE_FAILURE, RunStatus.FAILURE
    except Exception as exc:
        progress.errors.append(_safe_error(exc))
        progress.retryable = True
        return RunOutcome.COMPLETED_WITH_ERRORS, RunStatus.SUCCESS
    return RunOutcome.DOWNLOADED_IMPORT_STARTED, RunStatus.SUCCESS


def _mark_import_running(
    store: StateStore,
    pending: list[tuple[str, str]],
    job_id: str,
) -> None:
    video_ids = {video_id for video_id, _ in pending}

    def mutation(state: AutomationState) -> AutomationState:
        videos = dict(state.videos)
        now = _utc_now().isoformat()
        for video_id in video_ids:
            record = state.videos[video_id]
            videos[video_id] = replace(
                record,
                import_job_id=job_id,
                final_status=VideoStatus.IMPORT_RUNNING,
                error=None,
                completed_at=None,
                retryable=False,
                updated_at=now,
                processing_run_id=None,
            )
        return replace(state, videos=videos)

    store.update(mutation)


def _mark_import_start_failed(
    store: StateStore,
    pending: list[tuple[str, str]],
    error: str,
) -> None:
    video_ids = {video_id for video_id, _ in pending}

    def mutation(state: AutomationState) -> AutomationState:
        videos = dict(state.videos)
        now = _utc_now().isoformat()
        for video_id in video_ids:
            record = state.videos[video_id]
            videos[video_id] = replace(
                record,
                download_status=VideoStatus.DOWNLOADED,
                import_job_id=None,
                final_status=VideoStatus.DOWNLOADED,
                error=error,
                completed_at=None,
                retryable=True,
                updated_at=now,
                processing_run_id=None,
            )
        return replace(state, videos=videos)

    store.update(mutation)


def _has_import_running(state: AutomationState) -> bool:
    return any(
        record.final_status == VideoStatus.IMPORT_RUNNING
        for record in state.videos.values()
    )


def _job_matches_scope(
    job: dict[str, Any],
    *,
    settings: config.AutomationSettings,
    db_path: str | Path | None,
) -> bool:
    if job.get("kol_id") != settings.kol_id:
        return False
    try:
        job_db_path = job.get("db_path") or config.DB_PATH
        return config.db_path_identity(job_db_path) == config.db_path_identity(db_path)
    except (OSError, TypeError, ValueError):
        return False


def _job_file_paths(job: dict[str, Any]) -> set[str]:
    files = job.get("files")
    if not isinstance(files, list):
        return set()
    paths: set[str] = set()
    for item in files:
        if not isinstance(item, dict):
            continue
        normalized = _normalized_path(item.get("path"))
        if normalized is not None:
            paths.add(normalized)
    return paths


def _job_finished_at(job: dict[str, Any]) -> str | None:
    value = job.get("finished_at")
    return value if isinstance(value, str) else None


def _job_error(job: dict[str, Any], status: str) -> str:
    raw_errors = job.get("errors")
    if isinstance(raw_errors, list):
        messages = [_safe_error(item) for item in raw_errors if isinstance(item, str)]
        if messages:
            return "; ".join(messages)
    return f"Import job {job.get('id', '<unknown>')} finished with status {status}."


def _normalized_path(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return os.path.normcase(str(Path(value).expanduser().resolve()))
    except (OSError, RuntimeError, ValueError):
        return None


def _finish(
    run_id: str,
    started_at: str,
    settings: config.AutomationSettings,
    progress: _RunProgress,
    *,
    outcome: RunOutcome,
    status: RunStatus,
    retryable: bool,
) -> RunResult:
    result = RunResult(
        run_id=run_id,
        started_at=started_at,
        finished_at=_utc_now().isoformat(),
        outcome=outcome,
        status=status,
        discovered_video_ids=tuple(progress.discovered),
        selected_video_ids=tuple(progress.selected),
        downloaded_video_ids=tuple(progress.downloaded),
        import_job_id=progress.import_job_id,
        errors=tuple(progress.errors),
        retryable=retryable,
    )
    try:
        save_run_record(result.to_run_record(settings.playlist_url), settings)
    except Exception as exc:
        return replace(
            result,
            outcome=RunOutcome.RETRYABLE_FAILURE,
            status=RunStatus.FAILURE,
            errors=(*result.errors, _safe_error(exc)),
            retryable=True,
        )
    return result


def _downloader_error(error: DownloaderError) -> str:
    return _safe_error(f"{error.code}: {error}")


def _safe_error(error: object) -> str:
    text = str(error).strip() or type(error).__name__
    text = _SENSITIVE_PATTERN.sub(lambda match: f"{match.group(1)}=<redacted>", text)

    def redact_url(match: re.Match[str]) -> str:
        value = match.group(0)
        return value if "youtube.com/watch?v=" in value and "&" not in value else "<redacted-url>"

    return _URL_PATTERN.sub(redact_url, text)[:2000]


def _append_unique(values: list[str], value: str) -> None:
    if value not in values:
        values.append(value)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _new_run_id(started: datetime) -> str:
    return f"{started.strftime('%Y%m%dT%H%M%S%fZ')}-{uuid.uuid4().hex[:8]}"


__all__ = ["RunResult", "run_youtube_daily"]
