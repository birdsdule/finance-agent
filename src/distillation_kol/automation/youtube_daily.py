"""Single-run coordinator for idempotent daily YouTube automation."""

from __future__ import annotations

import os
import re
import uuid
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .. import config
from ..file_lock import advisory_file_lock
from ..import_center import (
    active_job,
    find_jobs_for_paths,
    load_job,
    refresh_job,
    start_import_job,
)
from . import (
    AutomationState,
    ChromiumExtensionDownloader,
    DownloaderConfigError,
    DownloaderError,
    InProgressRunRecord,
    MAX_CONSUMED_IMPORT_JOB_IDS,
    PlaylistVideo,
    RunOutcome,
    RunRecord,
    RunStatus,
    StateStore,
    VideoRecord,
    VideoStatus,
)
from .launch_handoff import LAUNCH_TOKEN_ENV, clear_matching_launch_marker
from .playlist import (
    discover_playlist_videos,
    is_generic_playlist_title,
    select_playlist_videos,
)
from .redaction import redact_credentials
from .state import (
    AutomationStateError,
    ensure_automation_directories,
    list_in_progress_run_ids,
    load_in_progress_run_record,
    load_run_record,
    remove_in_progress_run_record,
    save_in_progress_run_record,
    save_run_record,
)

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
_AUTHORIZATION_PATTERN = re.compile(
    r"(?i)\bauthorization(?P<separator>\s*[:=]\s*)"
    r"(?:(?:bearer|basic)\s+)?[^\s,;]+"
)
_BEARER_PATTERN = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_COOKIE_PATTERN = re.compile(
    r"(?im)\b(?P<name>set-cookie|cookie)(?P<separator>\s*[:=]\s*)[^\r\n]*"
)
_SENSITIVE_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b(?P<name>"
    r"api[_-]?key|access[_-]?token|token|password|"
    r"sig(?:nature)?|credential|security[_-]?token"
    r")(?P<separator>\s*[:=]\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
)
_SENSITIVE_QUERY_KEYS = {
    "api_key",
    "api-key",
    "apikey",
    "access_token",
    "access-token",
    "token",
    "password",
    "authorization",
    "auth",
    "credential",
    "security_token",
    "security-token",
}
_SIGNED_QUERY_KEYS = {
    "sig",
    "signature",
    "policy",
    "expires",
    "key-pair-id",
    "x-amz-credential",
    "x-amz-security-token",
    "x-amz-signature",
    "x-goog-credential",
    "x-goog-signature",
}
RUN_LOG_MAX_BYTES = 16_384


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


def run_youtube_daily(
    dry_run: bool = False,
    *,
    settings: config.AutomationSettings | None = None,
    db_path: str | Path | None = None,
    lock_timeout_seconds: float = 0.25,
    launch_token: str | None = None,
) -> RunResult:
    """Run one locked discovery/download/import cycle."""
    started = _utc_now()
    run_id = _new_run_id(started)
    started_at = started.isoformat()
    launch_token = (
        os.environ.get(LAUNCH_TOKEN_ENV)
        if launch_token is None
        else launch_token
    )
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

    result: RunResult | None = None
    raised: BaseException | None = None
    traceback = None
    log_created = False
    marker_created = False
    try:
        try:
            _create_run_log(run_id, started_at, resolved)
            log_created = True
            save_in_progress_run_record(
                InProgressRunRecord(
                    run_id=run_id,
                    started_at=started_at,
                    playlist_url=resolved.playlist_url,
                    pid=os.getpid(),
                ),
                resolved,
            )
            marker_created = True
            _clear_launch_handoff(resolved, launch_token)
            _reconcile_stale_run_markers(resolved, current_run_id=run_id)
            result = _run_locked(
                run_id=run_id,
                started_at=started_at,
                dry_run=dry_run,
                settings=resolved,
                db_path=db_path,
            )
        except BaseException as exc:
            if not isinstance(exc, Exception):
                raised = exc
                traceback = exc.__traceback__
            result = RunResult(
                run_id=run_id,
                started_at=started_at,
                finished_at=_utc_now().isoformat(),
                outcome=RunOutcome.RETRYABLE_FAILURE,
                status=RunStatus.FAILURE,
                errors=(_safe_error(exc),),
                retryable=True,
            )
        finally:
            if result is not None:
                result = _finalize_owned_run(
                    result,
                    resolved,
                    log_created=log_created,
                    marker_created=marker_created,
                )
    finally:
        _clear_launch_handoff(resolved, launch_token)
        run_lock.__exit__(None, None, None)
    if raised is not None:
        raise raised.with_traceback(traceback)
    if result is None:
        raise RuntimeError("YouTube automation run ended without a result")
    return result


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
        if not dry_run:
            pending = _merge_pending_records(
                _downloaded_records(state),
                _pending_import_retries(state, settings.import_retry_limit),
            )
            if pending:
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
        first_state = state.last_known_video_id is None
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
            if selected and not dry_run:
                _advance_baseline(store, entries, first_state=first_state)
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

        pending_state = store.load()
        pending = _merge_pending_records(
            _downloaded_records(pending_state),
            _pending_import_retries(pending_state, settings.import_retry_limit),
        )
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
                entries = discover_playlist_videos(page, settings)
            finally:
                with suppress(Exception):
                    page.close()
            progress.discovered.extend(entry.video_id for entry in entries)
            if not dry_run:
                state = _refresh_discovered_video_metadata(store, state, entries)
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
                    if exc.code == "format_unavailable":
                        _fail_download(
                            store,
                            entry.video_id,
                            message,
                            False,
                            status=VideoStatus.FORMAT_UNAVAILABLE,
                        )
                    elif isinstance(exc, DownloaderConfigError) and first_state:
                        _rollback_download_configuration_failure(store, entry.video_id)
                    else:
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


def _refresh_discovered_video_metadata(
    store: StateStore,
    state: AutomationState,
    entries: list[PlaylistVideo],
) -> AutomationState:
    updates = {
        entry.video_id: entry
        for entry in entries
        if (
            (record := state.videos.get(entry.video_id)) is not None
            and record.final_status
            not in {VideoStatus.COMPLETED, VideoStatus.COMPLETED_WITH_ERRORS}
            and is_generic_playlist_title(record.title)
            and not is_generic_playlist_title(entry.title)
        )
    }
    if not updates:
        return state

    def mutation(current_state: AutomationState) -> AutomationState:
        videos = dict(current_state.videos)
        changed = False
        for video_id, entry in updates.items():
            record = videos.get(video_id)
            if (
                record is None
                or record.final_status
                in {VideoStatus.COMPLETED, VideoStatus.COMPLETED_WITH_ERRORS}
                or not is_generic_playlist_title(record.title)
                or is_generic_playlist_title(entry.title)
            ):
                continue
            videos[video_id] = replace(
                record,
                title=entry.title,
                url=entry.url,
            )
            changed = True
        return replace(current_state, videos=videos) if changed else current_state

    return store.update(mutation)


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
            import_attempts=current.import_attempts if current else 0,
            error=None,
            import_job_id=None,
            final_status=VideoStatus.DOWNLOADING,
            completed_at=None,
            retryable=False,
            updated_at=now,
            processing_run_id=run_id,
            consumed_import_job_ids=(
                current.consumed_import_job_ids if current is not None else ()
            ),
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
    *,
    status: VideoStatus = VideoStatus.FAILED,
) -> None:
    def mutation(state: AutomationState) -> AutomationState:
        record = state.videos[video_id]
        videos = dict(state.videos)
        videos[video_id] = replace(
            record,
            download_status=status,
            download_path=None,
            error=error,
            final_status=status,
            completed_at=None,
            retryable=retryable,
            updated_at=_utc_now().isoformat(),
            processing_run_id=None,
        )
        return replace(state, videos=videos)

    store.update(mutation)


def _rollback_download_configuration_failure(
    store: StateStore,
    video_id: str,
) -> None:
    def mutation(state: AutomationState) -> AutomationState:
        record = state.videos[video_id]
        videos = dict(state.videos)
        videos[video_id] = replace(
            record,
            download_status=VideoStatus.DISCOVERED,
            download_path=None,
            error=None,
            import_job_id=None,
            final_status=VideoStatus.DISCOVERED,
            completed_at=None,
            retryable=False,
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
        and record.import_job_id not in record.consumed_import_job_ids
    }
    for job_id in sorted(job_ids):
        try:
            job = refresh_job(load_job(job_id))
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
            file_entries = _job_file_entries(job)
            error = _job_error(job, status)
            failure_errors, failure_retryable = _apply_import_status(
                store,
                job_id=job_id,
                status=status,
                file_entries=file_entries,
                error=error,
                post_import_error=_job_post_import_error(job),
                completed_at=_job_finished_at(job),
                import_retry_limit=settings.import_retry_limit,
            )
            for failure_error in failure_errors:
                _append_unique(errors, failure_error)
            if status == "failed" and not failure_errors:
                _append_unique(errors, error)
            elif status == "completed_with_errors" and not failure_errors:
                errors.append(error)
            retryable = retryable or failure_retryable
        except Exception as exc:
            message = _safe_error(exc)
            _append_unique(errors, message)
            retryable = True
    return errors, retryable


def _apply_import_status(
    store: StateStore,
    *,
    job_id: str,
    status: str,
    file_entries: dict[str, dict[str, Any]] | None,
    error: str | None,
    post_import_error: str | None,
    completed_at: str | None,
    import_retry_limit: int,
) -> tuple[tuple[str, ...], bool]:
    failure_errors: list[str] = []
    retryable_failures: list[bool] = []

    def mutation(state: AutomationState) -> AutomationState:
        videos = dict(state.videos)
        now = _utc_now().isoformat()
        for video_id, record in state.videos.items():
            if record.import_job_id != job_id:
                continue
            normalized_path = _normalized_path(record.download_path)
            record_status = status
            record_error = error
            file_entry = (
                file_entries.get(normalized_path)
                if file_entries is not None and normalized_path is not None
                else None
            )
            file_status = (
                str(file_entry.get("status", "")).casefold()
                if file_entry is not None
                else ""
            )
            if file_entries is not None and file_entry is None:
                record_status = "failed"
                record_error = (
                    f"Import job {job_id} did not include downloaded file "
                    f"for video {video_id}."
                )
            elif status in _TERMINAL_IMPORT_STATUSES and file_status == "failed":
                record_status = "failed"
                raw_file_error = file_entry.get("error") if file_entry is not None else None
                record_error = (
                    _safe_error(raw_file_error)
                    if isinstance(raw_file_error, str) and raw_file_error.strip()
                    else f"Import job {job_id} failed to import video {video_id}."
                )
            elif (
                status in _TERMINAL_IMPORT_STATUSES
                and file_status in {"imported", "skipped"}
            ):
                if post_import_error:
                    record_status = "completed_with_errors"
                    record_error = post_import_error
                else:
                    record_status = "completed"
                    record_error = None
            elif status == "failed":
                record_status = "failed"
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
                base_error = record_error or f"Import job {job_id} failed."
                can_retry = record.import_attempts < import_retry_limit
                final_error = (
                    base_error
                    if can_retry
                    else _import_retry_exhausted_error(
                        base_error,
                        record.import_attempts,
                    )
                )
                _append_unique(failure_errors, final_error)
                retryable_failures.append(can_retry)
                videos[video_id] = replace(
                    record,
                    download_status=VideoStatus.DOWNLOADED,
                    final_status=VideoStatus.FAILED,
                    error=final_error,
                    completed_at=completed_at,
                    retryable=can_retry,
                    updated_at=now,
                    processing_run_id=None,
                    consumed_import_job_ids=_append_consumed_import_job_id(
                        record.consumed_import_job_ids,
                        job_id,
                    ),
                )
        return replace(state, videos=videos)

    store.update(mutation)
    return tuple(failure_errors), any(retryable_failures)


def _downloaded_records(state: AutomationState) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str, str]] = []
    for video_id, record in state.videos.items():
        if (
            record.download_status != VideoStatus.DOWNLOADED
            or record.final_status != VideoStatus.DOWNLOADED
            or record.import_job_id is not None
            or not record.download_path
        ):
            continue
        path = Path(record.download_path)
        if not path.is_file():
            continue
        candidates.append((record.first_seen_at, video_id, str(path.resolve())))
    candidates.sort()
    return [(video_id, path) for _, video_id, path in candidates]


def _pending_import_retries(
    state: AutomationState,
    import_retry_limit: int,
) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str, str]] = []
    for video_id, record in state.videos.items():
        if (
            record.download_status != VideoStatus.DOWNLOADED
            or record.final_status != VideoStatus.FAILED
            or not record.retryable
            or record.import_attempts >= import_retry_limit
            or not record.download_path
            or (
                record.import_job_id is not None
                and record.import_job_id not in record.consumed_import_job_ids
            )
        ):
            continue
        path = Path(record.download_path)
        if not path.is_file():
            continue
        candidates.append((record.first_seen_at, video_id, str(path.resolve())))
    candidates.sort()
    return [(video_id, path) for _, video_id, path in candidates]


def _merge_pending_records(
    *groups: list[tuple[str, str]],
) -> list[tuple[str, str]]:
    merged: list[tuple[str, str]] = []
    seen_video_ids: set[str] = set()
    for group in groups:
        for item in group:
            if item[0] in seen_video_ids:
                continue
            seen_video_ids.add(item[0])
            merged.append(item)
    return merged


def _partition_import_start_eligibility(
    state: AutomationState,
    pending: list[tuple[str, str]],
    import_retry_limit: int,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    eligible: list[tuple[str, str]] = []
    exhausted: list[tuple[str, str]] = []
    for item in pending:
        record = state.videos[item[0]]
        (eligible if record.import_attempts < import_retry_limit else exhausted).append(
            item
        )
    return eligible, exhausted


def _start_or_defer_import(
    *,
    store: StateStore,
    pending: list[tuple[str, str]],
    settings: config.AutomationSettings,
    db_path: str | Path | None,
    progress: _RunProgress,
) -> tuple[RunOutcome, RunStatus] | None:
    try:
        recovered_video_ids = _attach_persisted_import_jobs(
            store,
            pending=pending,
            settings=settings,
            db_path=db_path,
            progress=progress,
        )
    except Exception as exc:
        message = _safe_error(exc)
        progress.errors.append(message)
        progress.retryable = True
        if pending:
            _mark_import_start_failed(
                store,
                pending,
                message,
                import_retry_limit=settings.import_retry_limit,
            )
        return RunOutcome.RETRYABLE_FAILURE, RunStatus.FAILURE

    if recovered_video_ids:
        sync_errors, sync_retryable = _synchronize_import_jobs(
            store,
            settings=settings,
            db_path=db_path,
        )
        progress.errors.extend(sync_errors)
        progress.retryable = progress.retryable or sync_retryable
        synchronized_state = store.load()
        pending = _merge_pending_records(
            _downloaded_records(synchronized_state),
            _pending_import_retries(
                synchronized_state,
                settings.import_retry_limit,
            ),
        )
        if not pending:
            recovered_statuses = {
                synchronized_state.videos[video_id].final_status
                for video_id in recovered_video_ids
            }
            if VideoStatus.FAILED in recovered_statuses:
                recovered_retryable = any(
                    synchronized_state.videos[video_id].retryable
                    for video_id in recovered_video_ids
                )
                if recovered_retryable:
                    return RunOutcome.RETRYABLE_FAILURE, RunStatus.FAILURE
                return RunOutcome.COMPLETED_WITH_ERRORS, RunStatus.SUCCESS
            if VideoStatus.IMPORT_RUNNING in recovered_statuses:
                return RunOutcome.IMPORT_RUNNING, RunStatus.DEFERRED
            if VideoStatus.COMPLETED_WITH_ERRORS in recovered_statuses:
                return RunOutcome.COMPLETED_WITH_ERRORS, RunStatus.SUCCESS
            return RunOutcome.COMPLETED, RunStatus.SUCCESS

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
            _mark_import_start_failed(
                store,
                pending,
                message,
                import_retry_limit=settings.import_retry_limit,
            )
        return RunOutcome.RETRYABLE_FAILURE, RunStatus.FAILURE

    if current is not None:
        if pending:
            current_id = current.get("id")
            if not isinstance(current_id, str) or not current_id:
                message = "Import center returned an active job without a valid ID."
                progress.errors.append(message)
                progress.retryable = True
                return RunOutcome.RETRYABLE_FAILURE, RunStatus.FAILURE
            matched, unmatched = _partition_pending_for_job(pending, current)
            if matched:
                progress.import_job_id = current_id
                _mark_import_running(store, matched, current_id)
                if not unmatched:
                    return RunOutcome.IMPORT_RUNNING, RunStatus.DEFERRED
            return RunOutcome.DEFERRED, RunStatus.DEFERRED
        return RunOutcome.IMPORT_RUNNING, RunStatus.DEFERRED
    if not pending:
        return None

    pending, exhausted = _partition_import_start_eligibility(
        store.load(),
        pending,
        settings.import_retry_limit,
    )
    if exhausted:
        exhausted_errors = _mark_import_retries_exhausted(store, exhausted)
        for exhausted_error in exhausted_errors:
            _append_unique(progress.errors, exhausted_error)
        if not pending:
            return RunOutcome.COMPLETED_WITH_ERRORS, RunStatus.SUCCESS

    paths = [path for _, path in pending]
    attempt_reservations = _reserve_import_attempts(store, pending)
    try:
        job = start_import_job(settings.kol_id, paths, db_path=db_path)
        if not isinstance(job, dict) or not isinstance(job.get("id"), str):
            raise RuntimeError("Import center returned an invalid job.")
        if not _job_matches_scope(job, settings=settings, db_path=db_path):
            raise RuntimeError(
                "Import center returned a job for a different KOL or database."
            )
        matched, unmatched = _partition_pending_for_job(pending, job)
        if unmatched:
            _rollback_import_attempt_reservations(
                store,
                unmatched,
                attempt_reservations,
            )
        pending = matched
        if not matched:
            return RunOutcome.DEFERRED, RunStatus.DEFERRED
        progress.import_job_id = job["id"]
        _mark_import_running(store, matched, job["id"])
        if unmatched:
            return RunOutcome.DEFERRED, RunStatus.DEFERRED
    except Exception as exc:
        message = _safe_error(exc)
        failure_errors, failure_retryable = _mark_import_start_failed(
            store,
            pending,
            message,
            import_retry_limit=settings.import_retry_limit,
        )
        for failure_error in failure_errors or (message,):
            _append_unique(progress.errors, failure_error)
        progress.retryable = progress.retryable or failure_retryable
        if failure_retryable:
            return RunOutcome.RETRYABLE_FAILURE, RunStatus.FAILURE
        return RunOutcome.COMPLETED_WITH_ERRORS, RunStatus.SUCCESS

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
            failure_errors, failure_retryable = _apply_import_status(
                store,
                job_id=progress.import_job_id,
                status=status,
                file_entries=_job_file_entries(refreshed),
                error=_job_error(refreshed, status),
                post_import_error=_job_post_import_error(refreshed),
                completed_at=_job_finished_at(refreshed),
                import_retry_limit=settings.import_retry_limit,
            )
            if status == "completed":
                return RunOutcome.COMPLETED, RunStatus.SUCCESS
            if status == "completed_with_errors":
                for failure_error in failure_errors or (
                    _job_error(refreshed, status),
                ):
                    _append_unique(progress.errors, failure_error)
                progress.retryable = progress.retryable or failure_retryable
                return RunOutcome.COMPLETED_WITH_ERRORS, RunStatus.SUCCESS
            for failure_error in failure_errors or (_job_error(refreshed, status),):
                _append_unique(progress.errors, failure_error)
            progress.retryable = progress.retryable or failure_retryable
            if failure_retryable:
                return RunOutcome.RETRYABLE_FAILURE, RunStatus.FAILURE
            return RunOutcome.COMPLETED_WITH_ERRORS, RunStatus.SUCCESS
    except Exception as exc:
        progress.errors.append(_safe_error(exc))
        progress.retryable = True
        return RunOutcome.COMPLETED_WITH_ERRORS, RunStatus.SUCCESS
    return RunOutcome.DOWNLOADED_IMPORT_STARTED, RunStatus.SUCCESS


def _attach_persisted_import_jobs(
    store: StateStore,
    *,
    pending: list[tuple[str, str]],
    settings: config.AutomationSettings,
    db_path: str | Path | None,
    progress: _RunProgress,
) -> set[str]:
    if not pending:
        return set()
    jobs = [
        refreshed
        for job in find_jobs_for_paths(
            settings.kol_id,
            [path for _, path in pending],
            db_path=db_path,
        )
        if (refreshed := refresh_job(job)) is not None
    ]
    state = store.load()
    assignments: dict[str, tuple[dict[str, Any], list[tuple[str, str]]]] = {}
    for video_id, path in pending:
        record = state.videos[video_id]
        normalized = _normalized_path(path)
        if normalized is None:
            continue
        for job in jobs:
            job_id = job.get("id")
            status = str(job.get("status", ""))
            if (
                not isinstance(job_id, str)
                or not job_id
                or job_id in record.consumed_import_job_ids
                or status not in _ACTIVE_IMPORT_STATUSES | _TERMINAL_IMPORT_STATUSES
                or not _job_matches_scope(job, settings=settings, db_path=db_path)
                or normalized not in _job_file_paths(job)
            ):
                continue
            assigned_job, assigned_items = assignments.setdefault(job_id, (job, []))
            assigned_items.append((video_id, path))
            assignments[job_id] = (assigned_job, assigned_items)
            break

    recovered_video_ids: set[str] = set()
    for job_id, (_, items) in assignments.items():
        if progress.import_job_id is None:
            progress.import_job_id = job_id
        _mark_import_running(store, items, job_id)
        recovered_video_ids.update(video_id for video_id, _ in items)
    return recovered_video_ids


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
                consumed_import_job_ids=tuple(
                    consumed_job_id
                    for consumed_job_id in record.consumed_import_job_ids
                    if consumed_job_id != job_id
                ),
            )
        return replace(state, videos=videos)

    store.update(mutation)


def _reserve_import_attempts(
    store: StateStore,
    pending: list[tuple[str, str]],
) -> dict[str, int]:
    video_ids = {video_id for video_id, _ in pending}
    previous_attempts: dict[str, int] = {}

    def mutation(state: AutomationState) -> AutomationState:
        videos = dict(state.videos)
        now = _utc_now().isoformat()
        for video_id in video_ids:
            record = state.videos[video_id]
            previous_attempts[video_id] = record.import_attempts
            videos[video_id] = replace(
                record,
                import_attempts=record.import_attempts + 1,
                updated_at=now,
            )
        return replace(state, videos=videos)

    store.update(mutation)
    return previous_attempts


def _rollback_import_attempt_reservations(
    store: StateStore,
    pending: list[tuple[str, str]],
    previous_attempts: dict[str, int],
) -> None:
    video_ids = {video_id for video_id, _ in pending}

    def mutation(state: AutomationState) -> AutomationState:
        videos = dict(state.videos)
        now = _utc_now().isoformat()
        for video_id in video_ids:
            record = state.videos[video_id]
            previous = previous_attempts[video_id]
            import_attempts = max(previous, record.import_attempts - 1)
            videos[video_id] = replace(
                record,
                import_attempts=import_attempts,
                updated_at=now,
            )
        return replace(state, videos=videos)

    store.update(mutation)


def _mark_import_retries_exhausted(
    store: StateStore,
    pending: list[tuple[str, str]],
) -> tuple[str, ...]:
    video_ids = {video_id for video_id, _ in pending}
    errors: list[str] = []

    def mutation(state: AutomationState) -> AutomationState:
        videos = dict(state.videos)
        now = _utc_now().isoformat()
        for video_id in video_ids:
            record = state.videos[video_id]
            error = _import_retry_exhausted_error(
                record.error or f"Import for video {video_id} did not complete.",
                record.import_attempts,
            )
            _append_unique(errors, error)
            videos[video_id] = replace(
                record,
                final_status=VideoStatus.FAILED,
                error=error,
                completed_at=None,
                retryable=False,
                updated_at=now,
                processing_run_id=None,
            )
        return replace(state, videos=videos)

    store.update(mutation)
    return tuple(errors)


def _mark_import_start_failed(
    store: StateStore,
    pending: list[tuple[str, str]],
    error: str,
    *,
    import_retry_limit: int,
) -> tuple[tuple[str, ...], bool]:
    video_ids = {video_id for video_id, _ in pending}
    failure_errors: list[str] = []
    retryable_failures: list[bool] = []

    def mutation(state: AutomationState) -> AutomationState:
        videos = dict(state.videos)
        now = _utc_now().isoformat()
        for video_id in video_ids:
            record = state.videos[video_id]
            can_retry = record.import_attempts < import_retry_limit
            final_error = (
                error
                if can_retry
                else _import_retry_exhausted_error(error, record.import_attempts)
            )
            _append_unique(failure_errors, final_error)
            retryable_failures.append(can_retry)
            videos[video_id] = replace(
                record,
                download_status=VideoStatus.DOWNLOADED,
                import_job_id=None,
                final_status=(
                    VideoStatus.DOWNLOADED if can_retry else VideoStatus.FAILED
                ),
                error=final_error,
                completed_at=None,
                retryable=can_retry,
                updated_at=now,
                processing_run_id=None,
            )
        return replace(state, videos=videos)

    store.update(mutation)
    return tuple(failure_errors), any(retryable_failures)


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
    return set(_job_file_entries(job))


def _job_file_entries(job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    files = job.get("files")
    if not isinstance(files, list):
        return {}
    entries: dict[str, dict[str, Any]] = {}
    for item in files:
        if not isinstance(item, dict):
            continue
        normalized = _normalized_path(item.get("path"))
        if normalized is not None:
            entries[normalized] = item
    return entries


def _partition_pending_for_job(
    pending: list[tuple[str, str]],
    job: dict[str, Any],
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    job_paths = _job_file_paths(job)
    matched: list[tuple[str, str]] = []
    unmatched: list[tuple[str, str]] = []
    for item in pending:
        normalized = _normalized_path(item[1])
        (matched if normalized is not None and normalized in job_paths else unmatched).append(
            item
        )
    return matched, unmatched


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


def _job_post_import_error(job: dict[str, Any]) -> str | None:
    raw_errors = job.get("errors")
    if not isinstance(raw_errors, list):
        return None
    failed_entries = [
        item
        for item in _job_file_entries(job).values()
        if str(item.get("status", "")).casefold() == "failed"
    ]
    remaining: list[str] = []
    for raw_error in raw_errors:
        if not isinstance(raw_error, str) or not raw_error.strip():
            continue
        if any(_error_belongs_to_failed_file(raw_error, item) for item in failed_entries):
            continue
        remaining.append(_safe_error(raw_error))
    return "; ".join(remaining) or None


def _error_belongs_to_failed_file(
    job_error: str,
    file_entry: dict[str, Any],
) -> bool:
    error_text = str(file_entry.get("error") or "").strip()
    name = str(file_entry.get("name") or "").strip()
    path = file_entry.get("path")
    if not name and isinstance(path, str):
        name = Path(path).name
    return bool(
        (error_text and error_text in job_error)
        and (not name or name in job_error or job_error.strip() == error_text)
    )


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
    return result


def _finalize_owned_run(
    result: RunResult,
    settings: config.AutomationSettings,
    *,
    log_created: bool,
    marker_created: bool,
) -> RunResult:
    try:
        if not log_created:
            raise AutomationStateError(
                f"Run log {result.run_id!r} was not created at run start."
            )
        _append_run_log(result, settings)
    except Exception as exc:
        result = replace(
            result,
            outcome=RunOutcome.RETRYABLE_FAILURE,
            status=RunStatus.FAILURE,
            errors=(*result.errors, _safe_error(exc)),
            retryable=True,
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
    if marker_created:
        try:
            remove_in_progress_run_record(result.run_id, settings)
        except Exception as exc:
            return replace(
                result,
                outcome=RunOutcome.RETRYABLE_FAILURE,
                status=RunStatus.FAILURE,
                errors=(*result.errors, _safe_error(exc)),
                retryable=True,
            )
    return result


def _create_run_log(
    run_id: str,
    started_at: str,
    settings: config.AutomationSettings,
) -> Path:
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    path = settings.logs_dir / f"{run_id}.log"
    encoded = (
        f"timestamp={started_at} stage=run-started run_id={run_id}\n"
    ).encode("utf-8")
    with path.open("xb") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
    return path


def _append_run_log(
    result: RunResult,
    settings: config.AutomationSettings,
) -> Path:
    path = settings.logs_dir / f"{result.run_id}.log"
    if not path.is_file():
        raise AutomationStateError(f"Run log {path} is missing.")
    lines = [
        (
            f"timestamp={result.finished_at} stage=run-finished "
            f"outcome={result.outcome.value} status={result.status.value} "
            f"retryable={str(result.retryable).lower()}"
        )
    ]
    lines.extend(
        f"timestamp={result.finished_at} stage=error error={_safe_error(error)}"
        for error in result.errors
    )
    encoded = ("\n".join(lines) + "\n").encode("utf-8")
    available = max(0, RUN_LOG_MAX_BYTES - path.stat().st_size)
    bounded = encoded[:available].decode("utf-8", errors="ignore").encode("utf-8")
    with path.open("ab") as handle:
        handle.write(bounded)
        handle.flush()
        os.fsync(handle.fileno())
    return path


def _reconcile_stale_run_markers(
    settings: config.AutomationSettings,
    *,
    current_run_id: str,
) -> None:
    for run_id in list_in_progress_run_ids(settings):
        if run_id == current_run_id:
            continue
        if load_run_record(run_id, settings) is not None:
            remove_in_progress_run_record(run_id, settings)
            continue
        marker = load_in_progress_run_record(run_id, settings)
        if marker is None:
            continue
        message = (
            "Previous automation process ended before finalization; "
            "reconciled as an interrupted retryable failure."
        )
        result = RunResult(
            run_id=marker.run_id,
            started_at=marker.started_at,
            finished_at=_utc_now().isoformat(),
            outcome=RunOutcome.RETRYABLE_FAILURE,
            status=RunStatus.FAILURE,
            errors=(message,),
            retryable=True,
        )
        try:
            _append_run_log(result, settings)
        except Exception as exc:
            result = replace(
                result,
                errors=(*result.errors, _safe_error(exc)),
            )
        save_run_record(result.to_run_record(marker.playlist_url), settings)
        remove_in_progress_run_record(run_id, settings)


def _downloader_error(error: DownloaderError) -> str:
    return _safe_error(f"{error.code}: {error}")


def _clear_launch_handoff(
    settings: config.AutomationSettings,
    launch_token: str | None,
) -> None:
    with suppress(Exception):
        clear_matching_launch_marker(settings, launch_token)


def _safe_error(error: object) -> str:
    text = str(error).strip() or type(error).__name__
    text = _COOKIE_PATTERN.sub(
        lambda match: f"{match.group('name')}{match.group('separator')}<redacted>",
        text,
    )
    text = _AUTHORIZATION_PATTERN.sub(
        lambda match: f"Authorization{match.group('separator')}<redacted>",
        text,
    )
    text = _BEARER_PATTERN.sub("Bearer <redacted>", text)

    def redact_url(match: re.Match[str]) -> str:
        raw = match.group(0)
        try:
            parsed = urlsplit(raw)
            query = parse_qsl(parsed.query, keep_blank_values=True)
        except ValueError:
            return "<redacted-url>"
        query_keys = {key.casefold() for key, _ in query}
        signed = bool(query_keys & _SIGNED_QUERY_KEYS)
        redacted_query = [
            (
                key,
                "<redacted>"
                if signed or key.casefold() in _SENSITIVE_QUERY_KEYS
                else value,
            )
            for key, value in query
        ]
        return urlunsplit(
            parsed._replace(query=urlencode(redacted_query, doseq=True, safe="<>"))
        )

    text = _URL_PATTERN.sub(redact_url, text)
    text = _SENSITIVE_ASSIGNMENT_PATTERN.sub(
        lambda match: (
            f"{match.group('name')}{match.group('separator')}<redacted>"
        ),
        text,
    )
    return redact_credentials(text)[:2000]


def _append_unique(values: list[str], value: str) -> None:
    if value not in values:
        values.append(value)


def _append_consumed_import_job_id(
    job_ids: tuple[str, ...],
    job_id: str,
) -> tuple[str, ...]:
    recent = tuple(existing for existing in job_ids if existing != job_id) + (job_id,)
    return recent[-MAX_CONSUMED_IMPORT_JOB_IDS:]


def _import_retry_exhausted_error(error: str, attempts: int) -> str:
    if "Import retry limit exhausted after" in error:
        return error
    return f"{error} Import retry limit exhausted after {attempts} attempts."


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _new_run_id(started: datetime) -> str:
    return f"{started.strftime('%Y%m%dT%H%M%S%fZ')}-{uuid.uuid4().hex[:8]}"


__all__ = ["RunResult", "run_youtube_daily"]
