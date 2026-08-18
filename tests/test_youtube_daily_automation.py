from __future__ import annotations

import asyncio
import gc
import json
import os
import uuid
import warnings
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from distillation_kol import config
from distillation_kol.automation import (
    DownloaderConfigError,
    DownloaderRetryableError,
    MAX_CONSUMED_IMPORT_JOB_IDS,
    PlaylistVideo,
    RunOutcome,
    RunStatus,
    StateStore,
    VideoRecord,
    VideoStatus,
)
from distillation_kol.automation import youtube_daily as daily
from distillation_kol.automation.launch_handoff import (
    LaunchMarker,
    load_launch_marker,
    save_launch_marker,
)
from distillation_kol.automation.state import (
    load_in_progress_run_record,
    load_run_record,
)

BASE = "ZZZZZZZZZZZ"
VIDEO_IDS = (
    "AAAAAAAAAAA",
    "BBBBBBBBBBB",
    "CCCCCCCCCCC",
    "DDDDDDDDDDD",
    "EEEEEEEEEEE",
)


def _settings(tmp_path, *, maximum=3, import_retry_limit=3):
    return config.load_automation_settings(
        {
            "DKOL_AUTOMATION_ROOT": str(tmp_path / "automation"),
            "DKOL_AUTOMATION_MAX_VIDEOS_PER_RUN": str(maximum),
            "DKOL_AUTOMATION_IMPORT_RETRY_LIMIT": str(import_retry_limit),
        },
        project_root=tmp_path,
    )


def _entries(*video_ids):
    return [
        PlaylistVideo(
            video_id=video_id,
            title=f"Video {video_id}",
            url=f"https://www.youtube.com/watch?v={video_id}",
            position=position,
        )
        for position, video_id in enumerate(video_ids)
    ]


def _record(
    video_id,
    *,
    path=None,
    download_status=VideoStatus.DOWNLOADED,
    final_status=VideoStatus.COMPLETED,
    import_attempts=0,
    import_job_id=None,
    retryable=False,
    error=None,
    consumed_import_job_ids=(),
):
    return VideoRecord(
        video_id=video_id,
        title=f"Video {video_id}",
        url=f"https://www.youtube.com/watch?v={video_id}",
        first_seen_at="2026-08-18T00:00:00+00:00",
        download_status=download_status,
        download_path=str(path) if path else None,
        import_attempts=import_attempts,
        import_job_id=import_job_id,
        final_status=final_status,
        retryable=retryable,
        error=error,
        consumed_import_job_ids=consumed_import_job_ids,
    )


def _seed(settings, *, last_known=BASE, records=None):
    records = records or {BASE: _record(BASE)}
    StateStore(settings).update(
        lambda state: replace(
            state,
            last_known_video_id=last_known,
            videos=records,
        )
    )


class FakePage:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeContext:
    def __init__(self):
        self.pages = []

    def new_page(self):
        page = FakePage()
        self.pages.append(page)
        return page


class FakeDownloader:
    def __init__(self, download_dir, *, failures=None):
        self.download_dir = Path(download_dir)
        self.failures = failures or {}
        self.context = FakeContext()
        self.download_calls = []
        self.entered = 0
        self.exit_error = None

    def __enter__(self):
        self.entered += 1
        return self

    def __exit__(self, exc_type, exc, traceback):
        if self.exit_error is not None:
            raise self.exit_error
        return False

    def download(self, entry):
        self.download_calls.append(entry.video_id)
        failure = self.failures.get(entry.video_id)
        if failure is not None:
            raise failure
        path = self.download_dir / f"{entry.video_id}.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(entry.video_id.encode())
        return path


class FakeImports:
    def __init__(self, db_path):
        self.db_path = Path(db_path).resolve()
        self.jobs = {}
        self.start_calls = []
        self.refresh_calls = []
        self.refresh_hook = None
        self.active_value = None
        self.start_error = None
        self.quick_status = "queued"

    def job(self, job_id, paths, *, status, errors=None, file_states=None):
        file_states = file_states or {}
        job = {
            "id": job_id,
            "kol_id": "yt_blogger",
            "db_path": str(self.db_path),
            "status": status,
            "created_at": f"2026-08-18T00:{len(self.jobs):02d}:00+00:00",
            "finished_at": (
                "2026-08-18T01:00:00+00:00"
                if status not in {"queued", "running"}
                else None
            ),
            "files": [
                {
                    "path": str(Path(path).resolve()),
                    "name": Path(path).name,
                    "status": file_states.get(str(Path(path).resolve()), {}).get(
                        "status",
                        "pending",
                    ),
                    "error": file_states.get(str(Path(path).resolve()), {}).get(
                        "error"
                    ),
                }
                for path in paths
            ],
            "errors": errors or [],
        }
        self.jobs[job_id] = job
        return job

    def active_job(self, kol_id, db_path=None):
        assert kol_id == "yt_blogger"
        assert Path(db_path).resolve() == self.db_path
        return self.active_value

    def find_jobs_for_paths(self, kol_id, paths, db_path=None):
        assert kol_id == "yt_blogger"
        assert Path(db_path).resolve() == self.db_path
        normalized = {str(Path(path).resolve()).casefold() for path in paths}
        return [
            job
            for job in reversed(tuple(self.jobs.values()))
            if any(
                str(Path(item["path"]).resolve()).casefold() in normalized
                for item in job["files"]
            )
        ]

    def load_job(self, job_id):
        return self.jobs.get(job_id)

    def refresh_job(self, job):
        self.refresh_calls.append(job["id"])
        if self.refresh_hook is not None:
            return self.refresh_hook(job)
        return job

    def start_import_job(self, kol_id, paths, db_path=None):
        assert kol_id == "yt_blogger"
        assert Path(db_path).resolve() == self.db_path
        self.start_calls.append(tuple(paths))
        if self.start_error is not None:
            raise self.start_error
        return self.job(
            f"job-{len(self.start_calls)}",
            paths,
            status=self.quick_status,
            errors=["one import failed"]
            if self.quick_status == "completed_with_errors"
            else None,
        )


def _install_fakes(monkeypatch, tmp_path, entries, *, failures=None):
    downloader = FakeDownloader(tmp_path / "downloads", failures=failures)
    imports = FakeImports(tmp_path / "dkol.db")
    seen_pages = []

    def discover(page, settings):
        seen_pages.append(page)
        return list(entries)

    monkeypatch.setattr(
        daily,
        "ChromiumExtensionDownloader",
        lambda settings: downloader,
    )
    monkeypatch.setattr(daily, "discover_playlist_videos", discover)
    monkeypatch.setattr(daily, "active_job", imports.active_job)
    monkeypatch.setattr(daily, "find_jobs_for_paths", imports.find_jobs_for_paths)
    monkeypatch.setattr(daily, "load_job", imports.load_job)
    monkeypatch.setattr(daily, "refresh_job", imports.refresh_job)
    monkeypatch.setattr(daily, "start_import_job", imports.start_import_job)
    return downloader, imports, seen_pages


def _run(settings, imports, *, dry_run=False):
    return daily.run_youtube_daily(
        dry_run=dry_run,
        settings=settings,
        db_path=imports.db_path,
    )


def _assert_single_run_artifacts(settings, result):
    run_paths = list(settings.runs_dir.glob("*.json"))
    log_paths = list(settings.logs_dir.glob("*.log"))
    assert run_paths == [settings.runs_dir / f"{result.run_id}.json"]
    assert not list(settings.runs_dir.glob("*.in-progress.json"))
    assert log_paths == [settings.logs_dir / f"{result.run_id}.log"]
    log_bytes = log_paths[0].read_bytes()
    log_text = log_bytes.decode("utf-8")
    assert len(log_bytes) <= daily.RUN_LOG_MAX_BYTES
    assert f"timestamp={result.started_at} stage=run-started" in log_text
    assert (
        f"timestamp={result.finished_at} stage=run-finished "
        f"outcome={result.outcome.value}"
    ) in log_text


def test_lock_already_held_returns_without_browser_or_state(monkeypatch, tmp_path):
    settings = _settings(tmp_path)

    @contextmanager
    def held_lock(*args, **kwargs):
        raise TimeoutError("held")
        yield

    monkeypatch.setattr(daily, "advisory_file_lock", held_lock)
    monkeypatch.setattr(
        daily,
        "ChromiumExtensionDownloader",
        lambda settings: pytest.fail("browser must not start"),
    )

    result = daily.run_youtube_daily(settings=settings)

    assert result.outcome == RunOutcome.ALREADY_RUNNING
    assert result.status == RunStatus.ALREADY_RUNNING
    assert not settings.state_path.exists()
    assert not settings.runs_dir.exists()


def test_child_clears_matching_launch_marker_after_persisting_run_marker(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    token = uuid.uuid4().hex
    save_launch_marker(
        LaunchMarker(
            token=token,
            child_pid=os.getpid(),
            created_at=datetime.now(timezone.utc).isoformat(),
            expected_command=("distillation_kol.cli", "automate", "youtube-daily"),
            expected_db=str((tmp_path / "dkol.db").resolve()),
        ),
        settings,
    )
    observed = {}

    def run_locked(*, run_id, started_at, dry_run, settings, db_path):
        observed["launch_marker"] = load_launch_marker(settings)
        observed["run_marker"] = load_in_progress_run_record(run_id, settings)
        return daily.RunResult(
            run_id=run_id,
            started_at=started_at,
            finished_at=daily._utc_now().isoformat(),
            outcome=RunOutcome.NO_NEW_VIDEO,
            status=RunStatus.SUCCESS,
        )

    monkeypatch.setattr(daily, "_run_locked", run_locked)

    result = daily.run_youtube_daily(
        settings=settings,
        db_path=tmp_path / "dkol.db",
        launch_token=token,
    )

    assert observed["launch_marker"] is None
    assert observed["run_marker"].pid == os.getpid()
    assert load_launch_marker(settings) is None
    assert result.outcome == RunOutcome.NO_NEW_VIDEO


def test_first_dry_run_discovers_newest_without_state_mutation(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    downloader, imports, seen_pages = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0], VIDEO_IDS[1]),
    )

    result = _run(settings, imports, dry_run=True)

    assert result.outcome == RunOutcome.DRY_RUN
    assert result.selected_video_ids == (VIDEO_IDS[0],)
    assert downloader.download_calls == []
    assert imports.start_calls == []
    assert seen_pages == downloader.context.pages
    assert all(page.closed for page in downloader.context.pages)
    assert not settings.state_path.exists()
    assert load_run_record(result.run_id, settings).outcome == RunOutcome.DRY_RUN


def test_dry_run_browser_close_failure_does_not_create_state(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    downloader, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0], VIDEO_IDS[1]),
    )
    downloader.exit_error = RuntimeError("browser context close failed")

    result = _run(settings, imports, dry_run=True)

    assert result.outcome == RunOutcome.RETRYABLE_FAILURE
    assert result.selected_video_ids == (VIDEO_IDS[0],)
    assert "browser context close failed" in result.errors
    assert not settings.state_path.exists()
    assert StateStore(settings).load().revision == 0
    assert not settings.state_path.exists()
    assert load_run_record(result.run_id, settings).errors == result.errors


def test_first_real_run_downloads_only_newest_and_starts_import(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    downloader, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0], VIDEO_IDS[1]),
    )
    observed_transition = []
    real_download = downloader.download

    def inspect_transition(entry):
        record = StateStore(settings).load().videos[entry.video_id]
        observed_transition.append(record)
        return real_download(entry)

    downloader.download = inspect_transition

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.DOWNLOADED_IMPORT_STARTED
    assert result.downloaded_video_ids == (VIDEO_IDS[0],)
    assert downloader.download_calls == [VIDEO_IDS[0]]
    assert observed_transition[0].download_status == VideoStatus.DOWNLOADING
    assert observed_transition[0].attempt_count == 1
    assert observed_transition[0].processing_run_id == result.run_id
    assert len(imports.start_calls) == 1
    state = StateStore(settings).load()
    assert state.last_known_video_id == VIDEO_IDS[0]
    assert state.videos[VIDEO_IDS[0]].final_status == VideoStatus.IMPORT_RUNNING
    assert state.videos[VIDEO_IDS[0]].processing_run_id is None


def test_run_log_and_marker_exist_before_browser_work(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    downloader, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    observed = []

    def inspect_started_artifacts(resolved):
        logs = list(resolved.logs_dir.glob("*.log"))
        markers = list(resolved.runs_dir.glob("*.in-progress.json"))
        observed.append((logs, markers, logs[0].read_text(encoding="utf-8")))
        return downloader

    monkeypatch.setattr(daily, "ChromiumExtensionDownloader", inspect_started_artifacts)

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.NO_NEW_VIDEO
    assert len(observed) == 1
    logs, markers, log_text = observed[0]
    assert logs == [settings.logs_dir / f"{result.run_id}.log"]
    assert markers == [settings.runs_dir / f"{result.run_id}.in-progress.json"]
    assert f"stage=run-started run_id={result.run_id}" in log_text
    _assert_single_run_artifacts(settings, result)


def test_dry_run_discovers_sync_page_inside_running_event_loop(monkeypatch, tmp_path):
    settings = _settings(tmp_path)

    class SyncPlaylistPage(FakePage):
        def __init__(self):
            super().__init__()
            self.goto_call = None
            self.wait_calls = []

        def goto(self, url, **kwargs):
            assert asyncio.get_running_loop().is_running()
            self.goto_call = (url, kwargs)

        def wait_for_selector(self, selector, **kwargs):
            assert asyncio.get_running_loop().is_running()
            self.wait_calls.append((selector, kwargs))

        def eval_on_selector_all(self, selector, expression):
            assert asyncio.get_running_loop().is_running()
            return [
                {"href": f"/watch?v={VIDEO_IDS[0]}", "title": "Newest"},
                {"href": f"/watch?v={VIDEO_IDS[1]}", "title": "Second"},
            ]

    page = SyncPlaylistPage()
    downloader = FakeDownloader(tmp_path / "downloads")
    downloader.context.new_page = lambda: page
    monkeypatch.setattr(
        daily,
        "ChromiumExtensionDownloader",
        lambda settings: downloader,
    )

    def fail_asyncio_run(coroutine):
        coroutine.close()
        raise AssertionError("production discovery must not call asyncio.run")

    monkeypatch.setattr(asyncio, "run", fail_asyncio_run)
    loop = asyncio.new_event_loop()
    results = []
    errors = []

    def invoke_dry_run():
        try:
            assert asyncio.get_running_loop() is loop
            results.append(
                daily.run_youtube_daily(
                    dry_run=True,
                    settings=settings,
                    db_path=tmp_path / "dkol.db",
                )
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            loop.stop()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        loop.call_soon(invoke_dry_run)
        loop.run_forever()
        loop.close()
        gc.collect()

    assert errors == []
    assert len(results) == 1
    assert results[0].outcome == RunOutcome.DRY_RUN
    assert results[0].discovered_video_ids == VIDEO_IDS[:2]
    assert page.goto_call[0] == settings.playlist_url
    assert page.closed is True
    assert not [
        warning
        for warning in caught
        if issubclass(warning.category, RuntimeWarning)
        and "never awaited" in str(warning.message)
    ]


def test_completed_first_run_then_same_playlist_is_no_new(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    _, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0]),
    )
    imports.quick_status = "completed"

    first = _run(settings, imports)
    second = _run(settings, imports)

    assert first.outcome == RunOutcome.COMPLETED
    assert second.outcome == RunOutcome.NO_NEW_VIDEO
    assert len(imports.start_calls) == 1


def test_five_video_backlog_is_processed_oldest_first_across_runs(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path, maximum=3)
    downloader, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(BASE),
    )
    imports.quick_status = "completed"
    _run(settings, imports)

    def backlog(page, settings):
        return _entries(*reversed(VIDEO_IDS), BASE)

    monkeypatch.setattr(daily, "discover_playlist_videos", backlog)
    first_backlog = _run(settings, imports)
    second_backlog = _run(settings, imports)

    assert first_backlog.selected_video_ids == tuple(VIDEO_IDS[:3])
    assert second_backlog.selected_video_ids == tuple(VIDEO_IDS[3:])
    assert downloader.download_calls == [BASE, *VIDEO_IDS]
    state = StateStore(settings).load()
    assert state.last_known_video_id == VIDEO_IDS[-1]
    assert set(state.videos) == {BASE, *VIDEO_IDS}


def test_existing_download_is_reused_without_browser_download(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    existing = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    existing.write_bytes(b"existing")
    _seed(
        settings,
        last_known=VIDEO_IDS[0],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=existing,
                final_status=VideoStatus.DOWNLOADED,
            )
        },
    )
    downloader, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0]),
    )

    result = _run(settings, imports)

    assert result.downloaded_video_ids == (VIDEO_IDS[0],)
    assert downloader.download_calls == []
    assert imports.start_calls == [(str(existing.resolve()),)]


def test_plain_downloaded_record_imports_before_failing_browser_factory(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    downloaded = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    downloaded.write_bytes(b"downloaded")
    _seed(
        settings,
        last_known=VIDEO_IDS[0],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=downloaded,
                final_status=VideoStatus.DOWNLOADED,
            )
        },
    )
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    discovery_calls = []

    def fail_discovery(page, settings):
        discovery_calls.append(page)
        raise AssertionError("discovery must not run")

    monkeypatch.setattr(daily, "discover_playlist_videos", fail_discovery)
    monkeypatch.setattr(
        daily,
        "ChromiumExtensionDownloader",
        lambda settings: pytest.fail("browser must not start"),
    )

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.DOWNLOADED_IMPORT_STARTED
    assert discovery_calls == []
    assert imports.start_calls == [(str(downloaded.resolve()),)]
    assert StateStore(settings).load().videos[VIDEO_IDS[0]].import_attempts == 1


def test_browser_close_failure_leaves_download_for_prebrowser_import(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    downloader, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0]),
    )
    downloader.exit_error = RuntimeError("browser context close failed")

    failed = _run(settings, imports)

    retained = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert failed.outcome == RunOutcome.RETRYABLE_FAILURE
    assert retained.final_status == VideoStatus.DOWNLOADED
    assert retained.download_path and Path(retained.download_path).is_file()
    assert imports.start_calls == []
    assert StateStore(settings).load().last_known_video_id == VIDEO_IDS[0]

    downloader.exit_error = None
    monkeypatch.setattr(
        daily,
        "ChromiumExtensionDownloader",
        lambda settings: pytest.fail("browser must not restart"),
    )

    recovered = _run(settings, imports)

    assert recovered.outcome == RunOutcome.DOWNLOADED_IMPORT_STARTED
    assert imports.start_calls == [(str(Path(retained.download_path).resolve()),)]
    assert StateStore(settings).load().videos[VIDEO_IDS[0]].import_attempts == 1

    imports.jobs["job-1"]["status"] = "completed"
    imports.jobs["job-1"]["files"][0]["status"] = "imported"
    imports.jobs["job-1"]["finished_at"] = "2026-08-18T01:00:00+00:00"
    monkeypatch.setattr(
        daily,
        "ChromiumExtensionDownloader",
        lambda settings: downloader,
    )

    settled = _run(settings, imports)

    state = StateStore(settings).load()
    assert settled.outcome == RunOutcome.NO_NEW_VIDEO
    assert state.last_known_video_id == VIDEO_IDS[0]
    assert state.videos[VIDEO_IDS[0]].final_status == VideoStatus.COMPLETED
    assert state.videos[VIDEO_IDS[0]].import_attempts == 1
    assert downloader.download_calls == [VIDEO_IDS[0]]
    assert len(imports.start_calls) == 1


def test_mixed_download_failure_continues_and_imports_successes(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    _seed(settings)
    retryable = DownloaderRetryableError("temporary", "temporary download failure")
    downloader, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[1], VIDEO_IDS[0], BASE),
        failures={VIDEO_IDS[0]: retryable},
    )

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.COMPLETED_WITH_ERRORS
    assert result.retryable is True
    assert downloader.download_calls == [VIDEO_IDS[0], VIDEO_IDS[1]]
    assert len(imports.start_calls) == 1
    assert len(imports.start_calls[0]) == 1
    failed = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert failed.final_status == VideoStatus.FAILED
    assert failed.retryable is True
    assert failed.error == "temporary: temporary download failure"


def test_download_configuration_failure_stops_remaining_downloads(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    _seed(settings)
    failure = DownloaderConfigError("extension_missing", "extension is missing")
    downloader, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[2], VIDEO_IDS[1], VIDEO_IDS[0], BASE),
        failures={VIDEO_IDS[0]: failure},
    )

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.CONFIGURATION_ERROR
    assert result.retryable is False
    assert downloader.download_calls == [VIDEO_IDS[0]]
    assert imports.start_calls == []
    record = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert record.retryable is False
    assert "extension_missing" in record.error


def test_format_unavailable_persists_dedicated_nonretryable_status(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    failure = DownloaderConfigError(
        "format_unavailable",
        "required MP4 format is unavailable",
    )
    downloader, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0]),
        failures={VIDEO_IDS[0]: failure},
    )

    result = _run(settings, imports)
    record = StateStore(settings).load().videos[VIDEO_IDS[0]]
    second = _run(settings, imports)

    assert result.outcome == RunOutcome.CONFIGURATION_ERROR
    assert result.retryable is False
    assert result.errors == (
        "format_unavailable: required MP4 format is unavailable",
    )
    assert record.download_status == VideoStatus.FORMAT_UNAVAILABLE
    assert record.final_status == VideoStatus.FORMAT_UNAVAILABLE
    assert record.retryable is False
    assert record.error == result.errors[0]
    assert second.outcome == RunOutcome.NO_NEW_VIDEO
    assert downloader.download_calls == [VIDEO_IDS[0]]


@pytest.mark.parametrize(
    ("download_status", "final_status", "error"),
    [
        (VideoStatus.DISCOVERED, VideoStatus.DISCOVERED, None),
        (VideoStatus.FAILED, VideoStatus.FAILED, "previous download failed"),
    ],
)
def test_discovery_refreshes_generic_record_metadata_without_resetting_status(
    monkeypatch,
    tmp_path,
    download_status,
    final_status,
    error,
):
    settings = _settings(tmp_path)
    original = replace(
        _record(
            VIDEO_IDS[0],
            download_status=download_status,
            final_status=final_status,
            retryable=False,
            error=error,
        ),
        title="Play all",
        url=f"https://www.youtube.com/watch?v={VIDEO_IDS[0]}&list=PL123",
        attempt_count=2,
        updated_at="2026-08-18T00:30:00+00:00",
    )
    _seed(
        settings,
        last_known=VIDEO_IDS[0],
        records={VIDEO_IDS[0]: original},
    )
    meaningful = PlaylistVideo(
        video_id=VIDEO_IDS[0],
        title="Meaningful daily market update",
        url=f"https://www.youtube.com/watch?v={VIDEO_IDS[0]}&index=1",
        position=0,
    )
    downloader, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        [meaningful],
    )

    result = _run(settings, imports)

    refreshed = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert result.outcome == RunOutcome.NO_NEW_VIDEO
    assert downloader.download_calls == []
    assert refreshed == replace(
        original,
        title=meaningful.title,
        url=meaningful.url,
    )


def test_first_run_configuration_failure_keeps_newest_only_bootstrap_on_retry(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    failure = DownloaderConfigError("extension_missing", "extension is missing")
    downloader, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0], VIDEO_IDS[1], VIDEO_IDS[2]),
        failures={VIDEO_IDS[0]: failure},
    )

    first = _run(settings, imports)
    failed_state = StateStore(settings).load()
    downloader.failures.clear()
    second = _run(settings, imports)

    assert first.outcome == RunOutcome.CONFIGURATION_ERROR
    assert failed_state.last_known_video_id is None
    assert failed_state.videos[VIDEO_IDS[0]].download_status == VideoStatus.DISCOVERED
    assert failed_state.videos[VIDEO_IDS[0]].final_status == VideoStatus.DISCOVERED
    assert failed_state.videos[VIDEO_IDS[0]].error is None
    assert second.selected_video_ids == (VIDEO_IDS[0],)
    assert downloader.download_calls == [VIDEO_IDS[0], VIDEO_IDS[0]]
    assert len(imports.start_calls) == 1


def test_unrelated_active_import_defers_downloaded_files(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    downloader, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0]),
    )
    unrelated = tmp_path / "unrelated.mp4"
    unrelated.write_bytes(b"other")
    imports.active_value = imports.job(
        "other-job",
        [unrelated],
        status="running",
    )

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.DEFERRED
    assert downloader.download_calls == [VIDEO_IDS[0]]
    assert imports.start_calls == []
    record = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert record.final_status == VideoStatus.DOWNLOADED
    assert record.import_job_id is None


def test_import_start_race_rolls_back_unmatched_attempt_reservations(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path, import_retry_limit=1)
    first_path = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    second_path = tmp_path / f"{VIDEO_IDS[1]}.mp4"
    unrelated_path = tmp_path / "unrelated.mp4"
    for path in (first_path, second_path, unrelated_path):
        path.write_bytes(path.stem.encode())
    _seed(
        settings,
        last_known=VIDEO_IDS[1],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=first_path,
                final_status=VideoStatus.DOWNLOADED,
            ),
            VIDEO_IDS[1]: _record(
                VIDEO_IDS[1],
                path=second_path,
                final_status=VideoStatus.DOWNLOADED,
            ),
        },
    )
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    unrelated_job = imports.job(
        "unrelated-job",
        [unrelated_path],
        status="running",
    )

    def return_racing_active_job(kol_id, paths, db_path=None):
        imports.start_calls.append(tuple(paths))
        StateStore(settings).update(
            lambda state: replace(
                state,
                videos={
                    **state.videos,
                    VIDEO_IDS[0]: replace(
                        state.videos[VIDEO_IDS[0]],
                        title="Concurrent state update",
                    ),
                },
            )
        )
        imports.active_value = unrelated_job
        return unrelated_job

    monkeypatch.setattr(daily, "start_import_job", return_racing_active_job)

    deferred = _run(settings, imports)

    deferred_state = StateStore(settings).load()
    assert deferred.outcome == RunOutcome.DEFERRED
    assert {record.import_attempts for record in deferred_state.videos.values()} == {0}
    assert all(
        record.final_status == VideoStatus.DOWNLOADED
        for record in deferred_state.videos.values()
    )
    assert all(record.import_job_id is None for record in deferred_state.videos.values())
    assert deferred_state.videos[VIDEO_IDS[0]].title == "Concurrent state update"

    unrelated_job["status"] = "completed"
    unrelated_job["files"][0]["status"] = "imported"
    unrelated_job["finished_at"] = "2026-08-18T01:00:00+00:00"
    imports.active_value = None
    monkeypatch.setattr(daily, "start_import_job", imports.start_import_job)

    started = _run(settings, imports)

    started_state = StateStore(settings).load()
    assert started.outcome == RunOutcome.DOWNLOADED_IMPORT_STARTED
    assert len(imports.start_calls) == 2
    assert set(imports.start_calls[-1]) == {
        str(first_path.resolve()),
        str(second_path.resolve()),
    }
    assert {record.import_attempts for record in started_state.videos.values()} == {1}
    assert {record.import_job_id for record in started_state.videos.values()} == {"job-2"}


def test_crash_after_import_start_attaches_matching_active_job_on_next_run(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    _, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0]),
    )
    original_mark_import_running = daily._mark_import_running

    def crash_before_state_marking(*args, **kwargs):
        raise KeyboardInterrupt("simulated crash")

    monkeypatch.setattr(daily, "_mark_import_running", crash_before_state_marking)
    with pytest.raises(KeyboardInterrupt, match="simulated crash"):
        _run(settings, imports)

    crashed = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert crashed.final_status == VideoStatus.DOWNLOADED
    assert crashed.import_job_id is None
    assert crashed.import_attempts == 1
    assert len(imports.start_calls) == 1

    monkeypatch.setattr(daily, "_mark_import_running", original_mark_import_running)
    imports.active_value = imports.jobs["job-1"]
    recovered = _run(settings, imports)

    attached = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert recovered.outcome == RunOutcome.IMPORT_RUNNING
    assert len(imports.start_calls) == 1
    assert attached.import_job_id == "job-1"
    assert attached.final_status == VideoStatus.IMPORT_RUNNING
    assert attached.import_attempts == 1

    imports.active_value = None
    imports.jobs["job-1"]["status"] = "completed"
    imports.jobs["job-1"]["files"][0]["status"] = "imported"
    imports.jobs["job-1"]["finished_at"] = "2026-08-18T01:00:00+00:00"
    _run(settings, imports)

    completed = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert completed.final_status == VideoStatus.COMPLETED
    assert completed.import_attempts == 1
    assert len(imports.start_calls) == 1


def test_crash_after_import_start_recovers_terminal_success_without_duplicate(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    _, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0]),
    )
    original_mark_import_running = daily._mark_import_running

    def crash_before_state_marking(*args, **kwargs):
        raise KeyboardInterrupt("simulated crash")

    monkeypatch.setattr(daily, "_mark_import_running", crash_before_state_marking)
    with pytest.raises(KeyboardInterrupt, match="simulated crash"):
        _run(settings, imports)

    job = imports.jobs["job-1"]
    job["status"] = "completed"
    job["files"][0]["status"] = "imported"
    job["finished_at"] = "2026-08-18T01:00:00+00:00"
    imports.active_value = None
    monkeypatch.setattr(daily, "_mark_import_running", original_mark_import_running)

    recovered = _run(settings, imports)

    record = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert recovered.outcome == RunOutcome.COMPLETED
    assert len(imports.start_calls) == 1
    assert record.import_job_id == "job-1"
    assert record.final_status == VideoStatus.COMPLETED


def test_crash_starting_final_allowed_attempt_recovers_job_without_increment(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path, import_retry_limit=3)
    downloaded = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    downloaded.write_bytes(b"downloaded")
    _seed(
        settings,
        last_known=VIDEO_IDS[0],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=downloaded,
                final_status=VideoStatus.DOWNLOADED,
                import_attempts=2,
            )
        },
    )
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    original_mark_import_running = daily._mark_import_running

    def crash_before_state_marking(*args, **kwargs):
        raise KeyboardInterrupt("simulated crash")

    monkeypatch.setattr(daily, "_mark_import_running", crash_before_state_marking)
    with pytest.raises(KeyboardInterrupt, match="simulated crash"):
        _run(settings, imports)

    crashed = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert crashed.import_attempts == 3
    assert crashed.final_status == VideoStatus.DOWNLOADED
    assert crashed.import_job_id is None

    monkeypatch.setattr(daily, "_mark_import_running", original_mark_import_running)
    recovered = _run(settings, imports)

    record = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert recovered.outcome == RunOutcome.IMPORT_RUNNING
    assert len(imports.start_calls) == 1
    assert record.import_job_id == "job-1"
    assert record.import_attempts == 3


def test_recovered_terminal_failure_is_consumed_before_next_retry_job(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    _, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0]),
    )
    original_mark_import_running = daily._mark_import_running

    def crash_before_state_marking(*args, **kwargs):
        raise KeyboardInterrupt("simulated crash")

    monkeypatch.setattr(daily, "_mark_import_running", crash_before_state_marking)
    with pytest.raises(KeyboardInterrupt, match="simulated crash"):
        _run(settings, imports)

    failed_job = imports.jobs["job-1"]
    failed_job["status"] = "failed"
    failed_job["files"][0]["status"] = "failed"
    failed_job["files"][0]["error"] = "decoder exploded"
    failed_job["errors"] = ["decoder exploded"]
    failed_job["finished_at"] = "2026-08-18T01:00:00+00:00"
    imports.active_value = None
    monkeypatch.setattr(daily, "_mark_import_running", original_mark_import_running)

    recovered = _run(settings, imports)
    recovered_record = StateStore(settings).load().videos[VIDEO_IDS[0]]
    retried = _run(settings, imports)
    retried_record = StateStore(settings).load().videos[VIDEO_IDS[0]]

    assert recovered.outcome == RunOutcome.COMPLETED_WITH_ERRORS
    assert recovered_record.import_job_id == "job-2"
    assert recovered_record.final_status == VideoStatus.IMPORT_RUNNING
    assert recovered_record.import_attempts == 2
    assert recovered_record.consumed_import_job_ids == ("job-1",)
    assert retried.outcome == RunOutcome.IMPORT_RUNNING
    assert len(imports.start_calls) == 2
    assert retried_record.import_job_id == "job-2"


def test_pending_import_retry_absent_from_playlist_skips_browser_and_redownload(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    downloaded = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    downloaded.write_bytes(b"downloaded")
    _seed(
        settings,
        last_known=VIDEO_IDS[0],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=downloaded,
                final_status=VideoStatus.FAILED,
                import_job_id="failed-job",
                retryable=True,
                error="decoder exploded",
                consumed_import_job_ids=("failed-job",),
            )
        },
    )
    downloader, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    monkeypatch.setattr(
        daily,
        "ChromiumExtensionDownloader",
        lambda settings: pytest.fail("browser must not start for an import-only retry"),
    )

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.DOWNLOADED_IMPORT_STARTED
    assert downloader.download_calls == []
    assert imports.start_calls == [(str(downloaded.resolve()),)]
    record = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert record.import_job_id == "job-1"
    assert record.final_status == VideoStatus.IMPORT_RUNNING
    assert record.consumed_import_job_ids == ("failed-job",)


def test_failed_imports_stop_at_limit_then_discovery_processes_new_video(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path, import_retry_limit=3)
    downloader, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0]),
    )
    imports.quick_status = "failed"

    first = _run(settings, imports)
    second = _run(settings, imports)
    third = _run(settings, imports)

    exhausted = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert first.retryable is True
    assert second.retryable is True
    assert third.outcome == RunOutcome.COMPLETED_WITH_ERRORS
    assert third.retryable is False
    assert exhausted.import_attempts == 3
    assert exhausted.retryable is False
    assert "Import retry limit exhausted after 3 attempts." in exhausted.error
    assert len(imports.start_calls) == 3
    assert all(Path(call[0]).stem == VIDEO_IDS[0] for call in imports.start_calls)

    def discover_new_video(page, settings):
        return _entries(VIDEO_IDS[1], VIDEO_IDS[0])

    monkeypatch.setattr(daily, "discover_playlist_videos", discover_new_video)
    imports.quick_status = "queued"

    discovered = _run(settings, imports)

    state = StateStore(settings).load()
    assert discovered.selected_video_ids == (VIDEO_IDS[1],)
    assert discovered.downloaded_video_ids == (VIDEO_IDS[1],)
    assert downloader.download_calls == [VIDEO_IDS[0], VIDEO_IDS[1]]
    assert len(imports.start_calls) == 4
    assert [Path(path).stem for path in imports.start_calls[-1]] == [VIDEO_IDS[1]]
    assert state.videos[VIDEO_IDS[0]].import_attempts == 3
    assert state.videos[VIDEO_IDS[1]].import_attempts == 1


def test_import_launch_errors_exhaust_limit_then_discovery_processes_new_video(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path, import_retry_limit=3)
    downloader, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0]),
    )
    imports.start_error = RuntimeError("import launch failed")

    first = _run(settings, imports)
    second = _run(settings, imports)
    third = _run(settings, imports)

    exhausted = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert first.outcome == RunOutcome.RETRYABLE_FAILURE
    assert first.retryable is True
    assert second.outcome == RunOutcome.RETRYABLE_FAILURE
    assert second.retryable is True
    assert third.outcome == RunOutcome.COMPLETED_WITH_ERRORS
    assert third.retryable is False
    assert exhausted.final_status == VideoStatus.FAILED
    assert exhausted.import_attempts == 3
    assert exhausted.retryable is False
    assert "Import retry limit exhausted after 3 attempts." in exhausted.error
    assert len(imports.start_calls) == 3

    def discover_new_video(page, settings):
        return _entries(VIDEO_IDS[1], VIDEO_IDS[0])

    monkeypatch.setattr(daily, "discover_playlist_videos", discover_new_video)
    imports.start_error = None

    discovered = _run(settings, imports)

    state = StateStore(settings).load()
    assert discovered.selected_video_ids == (VIDEO_IDS[1],)
    assert discovered.downloaded_video_ids == (VIDEO_IDS[1],)
    assert downloader.download_calls == [VIDEO_IDS[0], VIDEO_IDS[1]]
    assert len(imports.start_calls) == 4
    assert [Path(path).stem for path in imports.start_calls[-1]] == [VIDEO_IDS[1]]
    assert state.videos[VIDEO_IDS[0]].import_attempts == 3
    assert state.videos[VIDEO_IDS[1]].import_attempts == 1


def test_consumed_import_job_ids_keep_only_most_recent_entries(tmp_path):
    settings = _settings(tmp_path)
    downloaded = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    downloaded.write_bytes(b"downloaded")
    consumed = tuple(f"job-{index}" for index in range(MAX_CONSUMED_IMPORT_JOB_IDS))
    _seed(
        settings,
        last_known=VIDEO_IDS[0],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=downloaded,
                final_status=VideoStatus.IMPORT_RUNNING,
                import_job_id=f"job-{MAX_CONSUMED_IMPORT_JOB_IDS}",
                import_attempts=1,
                consumed_import_job_ids=consumed,
            )
        },
    )

    daily._apply_import_status(
        StateStore(settings),
        job_id=f"job-{MAX_CONSUMED_IMPORT_JOB_IDS}",
        status="failed",
        file_entries=None,
        error="decoder failed",
        post_import_error=None,
        completed_at="2026-08-18T01:00:00+00:00",
        import_retry_limit=settings.import_retry_limit,
    )

    record = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert len(record.consumed_import_job_ids) == MAX_CONSUMED_IMPORT_JOB_IDS
    assert record.consumed_import_job_ids == tuple(
        f"job-{index}" for index in range(1, MAX_CONSUMED_IMPORT_JOB_IDS + 1)
    )


def test_pending_import_retry_batches_other_persisted_downloads(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    retry_path = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    pending_path = tmp_path / f"{VIDEO_IDS[1]}.mp4"
    retry_path.write_bytes(b"retry")
    pending_path.write_bytes(b"pending")
    _seed(
        settings,
        last_known=VIDEO_IDS[1],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=retry_path,
                final_status=VideoStatus.FAILED,
                import_job_id="failed-job",
                retryable=True,
                consumed_import_job_ids=("failed-job",),
            ),
            VIDEO_IDS[1]: _record(
                VIDEO_IDS[1],
                path=pending_path,
                final_status=VideoStatus.DOWNLOADED,
            ),
        },
    )
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    monkeypatch.setattr(
        daily,
        "ChromiumExtensionDownloader",
        lambda settings: pytest.fail("browser must not start for persisted imports"),
    )

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.DOWNLOADED_IMPORT_STARTED
    assert len(imports.start_calls) == 1
    assert set(imports.start_calls[0]) == {
        str(retry_path.resolve()),
        str(pending_path.resolve()),
    }
    state = StateStore(settings).load()
    assert {record.import_job_id for record in state.videos.values()} == {"job-1"}


def test_pending_import_retry_precedes_unrelated_pending_download_and_browser(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    retry_path = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    retry_path.write_bytes(b"retry")
    _seed(
        settings,
        last_known=VIDEO_IDS[1],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=retry_path,
                final_status=VideoStatus.FAILED,
                import_job_id="failed-job",
                retryable=True,
                consumed_import_job_ids=("failed-job",),
            ),
            VIDEO_IDS[1]: _record(
                VIDEO_IDS[1],
                path=None,
                download_status=VideoStatus.FAILED,
                final_status=VideoStatus.FAILED,
                retryable=True,
                error="temporary download failure",
            ),
        },
    )
    downloader, imports, seen_pages = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[1]),
    )
    browser_factory_calls = []

    def unavailable_browser(settings):
        browser_factory_calls.append(settings)
        raise RuntimeError("Chromium unavailable")

    monkeypatch.setattr(daily, "ChromiumExtensionDownloader", unavailable_browser)

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.DOWNLOADED_IMPORT_STARTED
    assert result.downloaded_video_ids == (VIDEO_IDS[0],)
    assert browser_factory_calls == []
    assert seen_pages == []
    assert downloader.download_calls == []
    assert imports.start_calls == [(str(retry_path.resolve()),)]
    state = StateStore(settings).load()
    assert state.videos[VIDEO_IDS[0]].final_status == VideoStatus.IMPORT_RUNNING
    assert state.videos[VIDEO_IDS[1]].final_status == VideoStatus.FAILED
    _assert_single_run_artifacts(settings, result)


def test_pending_import_retry_attaches_refreshed_matching_active_job(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    downloaded = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    downloaded.write_bytes(b"downloaded")
    _seed(
        settings,
        last_known=VIDEO_IDS[0],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=downloaded,
                final_status=VideoStatus.FAILED,
                import_job_id="failed-job",
                retryable=True,
                consumed_import_job_ids=("failed-job",),
            )
        },
    )
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    imports.job("replacement-job", [downloaded], status="running")
    imports.active_value = imports.jobs["replacement-job"]
    monkeypatch.setattr(
        daily,
        "ChromiumExtensionDownloader",
        lambda settings: pytest.fail("browser must not start for an import-only retry"),
    )

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.IMPORT_RUNNING
    assert imports.refresh_calls
    assert set(imports.refresh_calls) == {"replacement-job"}
    assert imports.start_calls == []
    record = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert record.import_job_id == "replacement-job"
    assert record.final_status == VideoStatus.IMPORT_RUNNING


def test_transient_sync_error_does_not_consume_unconfirmed_active_job(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    downloaded = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    downloaded.write_bytes(b"downloaded")
    _seed(
        settings,
        last_known=VIDEO_IDS[0],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=downloaded,
                final_status=VideoStatus.IMPORT_RUNNING,
                import_job_id="active-job",
                import_attempts=1,
                consumed_import_job_ids=("confirmed-terminal-job",),
            )
        },
    )
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    active = imports.job("active-job", [downloaded], status="running")
    imports.active_value = active
    load_calls = []

    def transient_load(job_id):
        load_calls.append(job_id)
        if len(load_calls) == 1:
            raise RuntimeError("temporary import state read failure")
        return imports.load_job(job_id)

    monkeypatch.setattr(daily, "load_job", transient_load)

    transient = _run(settings, imports)

    running = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert transient.outcome == RunOutcome.IMPORT_RUNNING
    assert transient.retryable is True
    assert "temporary import state read failure" in transient.errors
    assert running.final_status == VideoStatus.IMPORT_RUNNING
    assert running.import_job_id == "active-job"
    assert running.consumed_import_job_ids == ("confirmed-terminal-job",)
    assert imports.start_calls == []

    active["status"] = "completed"
    active["files"][0]["status"] = "imported"
    active["finished_at"] = "2026-08-18T01:00:00+00:00"
    imports.active_value = None

    completed = _run(settings, imports)

    record = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert completed.outcome == RunOutcome.NO_NEW_VIDEO
    assert record.final_status == VideoStatus.COMPLETED
    assert record.import_job_id == "active-job"
    assert record.consumed_import_job_ids == ("confirmed-terminal-job",)
    assert load_calls == ["active-job", "active-job"]


def test_authoritative_active_reattach_clears_consumed_marker_before_final_sync(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    downloaded = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    downloaded.write_bytes(b"downloaded")
    previous_jobs = tuple(
        f"terminal-job-{index}" for index in range(MAX_CONSUMED_IMPORT_JOB_IDS - 1)
    )
    _seed(
        settings,
        last_known=VIDEO_IDS[0],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=downloaded,
                final_status=VideoStatus.FAILED,
                import_job_id="active-job",
                import_attempts=1,
                retryable=True,
                consumed_import_job_ids=(*previous_jobs, "active-job"),
            )
        },
    )
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    active = imports.job("active-job", [downloaded], status="running")
    imports.active_value = active

    reattached = _run(settings, imports)

    running = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert reattached.outcome == RunOutcome.IMPORT_RUNNING
    assert running.final_status == VideoStatus.IMPORT_RUNNING
    assert running.import_job_id == "active-job"
    assert running.import_attempts == 1
    assert running.consumed_import_job_ids == previous_jobs
    assert len(running.consumed_import_job_ids) < MAX_CONSUMED_IMPORT_JOB_IDS
    assert imports.start_calls == []

    active["status"] = "completed"
    active["files"][0]["status"] = "imported"
    active["finished_at"] = "2026-08-18T01:00:00+00:00"
    imports.active_value = None

    completed = _run(settings, imports)

    record = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert completed.outcome == RunOutcome.NO_NEW_VIDEO
    assert record.final_status == VideoStatus.COMPLETED
    assert record.import_job_id == "active-job"
    assert record.consumed_import_job_ids == previous_jobs
    assert imports.start_calls == []


def test_dead_path_matched_job_is_refreshed_failed_and_retried_same_run(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    downloaded = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    downloaded.write_bytes(b"downloaded")
    _seed(
        settings,
        last_known=VIDEO_IDS[0],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=downloaded,
                final_status=VideoStatus.DOWNLOADED,
            )
        },
    )
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    dead_job = imports.job("dead-job", [downloaded], status="running")

    def fail_dead_worker(job):
        assert job is dead_job
        job["status"] = "failed"
        job["files"][0]["status"] = "failed"
        job["files"][0]["error"] = "worker exited"
        job["errors"] = ["worker exited"]
        job["finished_at"] = "2026-08-18T01:00:00+00:00"
        return job

    imports.refresh_hook = fail_dead_worker

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.COMPLETED_WITH_ERRORS
    assert imports.refresh_calls
    assert set(imports.refresh_calls) == {"dead-job"}
    assert imports.start_calls == [(str(downloaded.resolve()),)]
    record = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert record.import_job_id == "job-1"
    assert record.final_status == VideoStatus.IMPORT_RUNNING
    assert record.consumed_import_job_ids == ("dead-job",)


def test_nonretryable_import_failure_with_download_is_not_retried(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    downloaded = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    downloaded.write_bytes(b"downloaded")
    _seed(
        settings,
        last_known=VIDEO_IDS[0],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=downloaded,
                final_status=VideoStatus.FAILED,
                retryable=False,
                error="unsupported format",
            )
        },
    )
    downloader, imports, _ = _install_fakes(monkeypatch, tmp_path, [])

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.NO_NEW_VIDEO
    assert downloader.download_calls == []
    assert imports.start_calls == []
    assert (
        StateStore(settings).load().videos[VIDEO_IDS[0]].final_status
        == VideoStatus.FAILED
    )


def test_matching_active_job_attaches_subset_and_defers_unrelated_pending_paths(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    first_path = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    second_path = tmp_path / f"{VIDEO_IDS[1]}.mp4"
    first_path.write_bytes(b"first")
    second_path.write_bytes(b"second")
    _seed(
        settings,
        last_known=VIDEO_IDS[1],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=first_path,
                final_status=VideoStatus.DOWNLOADED,
            ),
            VIDEO_IDS[1]: _record(
                VIDEO_IDS[1],
                path=second_path,
                final_status=VideoStatus.DOWNLOADED,
            ),
        },
    )
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    imports.active_value = imports.job(
        "matching-job",
        [first_path],
        status="running",
    )

    result = _run(settings, imports)

    state = StateStore(settings).load()
    assert result.outcome == RunOutcome.DEFERRED
    assert imports.start_calls == []
    assert state.videos[VIDEO_IDS[0]].import_job_id == "matching-job"
    assert state.videos[VIDEO_IDS[0]].final_status == VideoStatus.IMPORT_RUNNING
    assert state.videos[VIDEO_IDS[1]].import_job_id is None
    assert state.videos[VIDEO_IDS[1]].final_status == VideoStatus.DOWNLOADED


def test_one_import_job_receives_all_successful_downloads(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    _seed(settings)
    downloader, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[2], VIDEO_IDS[1], VIDEO_IDS[0], BASE),
    )

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.DOWNLOADED_IMPORT_STARTED
    assert downloader.download_calls == list(VIDEO_IDS[:3])
    assert len(imports.start_calls) == 1
    assert {Path(path).stem for path in imports.start_calls[0]} == set(VIDEO_IDS[:3])
    state = StateStore(settings).load()
    job_ids = {state.videos[video_id].import_job_id for video_id in VIDEO_IDS[:3]}
    assert job_ids == {result.import_job_id}


def test_import_start_failure_retains_files_and_next_run_reuses_them(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    downloader, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0]),
    )
    imports.start_error = RuntimeError("import launch failed")

    first = _run(settings, imports)
    retained = StateStore(settings).load().videos[VIDEO_IDS[0]]
    imports.start_error = None
    second = _run(settings, imports)

    assert first.outcome == RunOutcome.RETRYABLE_FAILURE
    assert retained.download_status == VideoStatus.DOWNLOADED
    assert retained.final_status == VideoStatus.DOWNLOADED
    assert retained.retryable is True
    assert retained.import_attempts == 1
    assert retained.download_path and Path(retained.download_path).is_file()
    assert second.outcome == RunOutcome.DOWNLOADED_IMPORT_STARTED
    assert downloader.download_calls == [VIDEO_IDS[0]]
    assert len(imports.start_calls) == 2
    completed = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert completed.attempt_count == 1
    assert completed.import_attempts == 2


@pytest.mark.parametrize(
    ("job_status", "expected_status", "expected_retryable"),
    [
        ("queued", VideoStatus.IMPORT_RUNNING, False),
        ("running", VideoStatus.IMPORT_RUNNING, False),
        ("completed", VideoStatus.COMPLETED, False),
        ("completed_with_errors", VideoStatus.COMPLETED_WITH_ERRORS, False),
        ("failed", VideoStatus.FAILED, True),
    ],
)
def test_import_status_synchronization_updates_video_records(
    monkeypatch,
    tmp_path,
    job_status,
    expected_status,
    expected_retryable,
):
    settings = _settings(tmp_path)
    downloaded = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    downloaded.write_bytes(b"downloaded")
    _seed(
        settings,
        last_known=VIDEO_IDS[0],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=downloaded,
                final_status=VideoStatus.IMPORT_RUNNING,
                import_job_id="existing-job",
            )
        },
    )
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    job = imports.job(
        "existing-job",
        [downloaded],
        status=job_status,
        errors=["explicit import error"]
        if job_status in {"completed_with_errors", "failed"}
        else None,
    )
    if job_status in {"queued", "running"}:
        imports.active_value = job
    elif job_status == "failed":
        unrelated = tmp_path / "unrelated.mp4"
        unrelated.write_bytes(b"active")
        imports.active_value = imports.job(
            "unrelated-job",
            [unrelated],
            status="running",
        )

    _run(settings, imports)

    record = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert record.final_status == expected_status
    assert record.retryable is expected_retryable
    assert record.import_attempts == 0
    if job_status in {"completed_with_errors", "failed"}:
        assert record.error == "explicit import error"


@pytest.mark.parametrize("job_status", ["completed_with_errors", "failed"])
def test_terminal_import_maps_mixed_file_results_independently(
    monkeypatch,
    tmp_path,
    job_status,
):
    settings = _settings(tmp_path)
    successful_path = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    failed_path = tmp_path / f"{VIDEO_IDS[1]}.mp4"
    successful_path.write_bytes(b"successful")
    failed_path.write_bytes(b"failed")
    records = {
        VIDEO_IDS[0]: _record(
            VIDEO_IDS[0],
            path=successful_path,
            final_status=VideoStatus.IMPORT_RUNNING,
            import_job_id="mixed-job",
        ),
        VIDEO_IDS[1]: _record(
            VIDEO_IDS[1],
            path=failed_path,
            final_status=VideoStatus.IMPORT_RUNNING,
            import_job_id="mixed-job",
        ),
    }
    _seed(settings, last_known=VIDEO_IDS[1], records=records)
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    imports.job(
        "mixed-job",
        [successful_path, failed_path],
        status=job_status,
        errors=[f"{failed_path.name}: decoder exploded"],
        file_states={
            str(successful_path.resolve()): {"status": "imported"},
            str(failed_path.resolve()): {
                "status": "failed",
                "error": "decoder exploded",
            },
        },
    )

    _run(settings, imports)

    state = StateStore(settings).load()
    successful = state.videos[VIDEO_IDS[0]]
    failed = state.videos[VIDEO_IDS[1]]
    assert successful.final_status == VideoStatus.COMPLETED
    assert successful.error is None
    assert successful.retryable is False
    assert failed.final_status == VideoStatus.IMPORT_RUNNING
    assert failed.error is None
    assert failed.retryable is False
    assert failed.download_path == str(failed_path.resolve())
    assert failed.import_job_id == "job-1"
    assert failed.consumed_import_job_ids == ("mixed-job",)
    assert imports.start_calls == [(str(failed_path.resolve()),)]


def test_post_import_job_error_marks_successful_files_completed_with_errors(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    downloaded = tmp_path / f"{VIDEO_IDS[0]}.mp4"
    downloaded.write_bytes(b"downloaded")
    _seed(
        settings,
        last_known=VIDEO_IDS[0],
        records={
            VIDEO_IDS[0]: _record(
                VIDEO_IDS[0],
                path=downloaded,
                final_status=VideoStatus.IMPORT_RUNNING,
                import_job_id="briefing-job",
            )
        },
    )
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    imports.job(
        "briefing-job",
        [downloaded],
        status="completed_with_errors",
        errors=["2026-08-18 日报生成失败: model unavailable"],
        file_states={
            str(downloaded.resolve()): {"status": "imported"},
        },
    )

    _run(settings, imports)

    record = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert record.final_status == VideoStatus.COMPLETED_WITH_ERRORS
    assert record.error == "2026-08-18 日报生成失败: model unavailable"
    assert record.retryable is False


def test_fast_import_completion_is_synchronized_before_return(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    _, imports, _ = _install_fakes(
        monkeypatch,
        tmp_path,
        _entries(VIDEO_IDS[0]),
    )
    imports.quick_status = "completed"

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.COMPLETED
    record = StateStore(settings).load().videos[VIDEO_IDS[0]]
    assert record.final_status == VideoStatus.COMPLETED
    assert record.completed_at is not None


def test_playlist_configuration_error_is_nonretryable(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])

    def fail_discovery(page, settings):
        raise DownloaderConfigError("browser_profile", "profile unavailable")

    monkeypatch.setattr(daily, "discover_playlist_videos", fail_discovery)

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.CONFIGURATION_ERROR
    assert result.retryable is False
    assert result.errors == ("browser_profile: profile unavailable",)


def test_transient_discovery_failure_is_explicit_and_retryable(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])

    def fail_discovery(page, settings):
        raise RuntimeError("navigation timed out token=secret")

    monkeypatch.setattr(daily, "discover_playlist_videos", fail_discovery)

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.RETRYABLE_FAILURE
    assert result.retryable is True
    assert "token=<redacted>" in result.errors[0]
    payload = json.loads(
        (settings.runs_dir / f"{result.run_id}.json").read_text(encoding="utf-8")
    )
    assert payload["errors"] == list(result.errors)


def test_run_record_error_redaction_removes_headers_assignments_and_signed_queries(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    secrets = (
        "authorization-secret",
        "standalone-bearer-secret",
        "api-underscore-secret",
        "api-hyphen-secret",
        "access-secret",
        "token-secret",
        "password-secret",
        "cookie-secret",
        "csrf-secret",
        "refresh-secret",
        "query-api-secret",
        "signed-secret",
        "signed-credential-secret",
        "signed-session-secret",
    )
    message = (
        "navigation failed; Authorization: Bearer authorization-secret\n"
        "Bearer standalone-bearer-secret api_key=api-underscore-secret "
        "api-key:api-hyphen-secret access_token=access-secret "
        "token=token-secret password=password-secret\n"
        "Cookie: session=cookie-secret; csrf=csrf-secret; Path=/; HttpOnly\n"
        "Set-Cookie: refresh=refresh-secret; Path=/; Secure\n"
        "https://api.example.test/run?api_key=query-api-secret&safe=value "
        "https://cdn.example.test/video.mp4?X-Amz-Algorithm=AWS4-HMAC-SHA256"
        "&X-Amz-Credential=signed-credential-secret"
        "&X-Amz-Signature=signed-secret"
        "&X-Amz-Security-Token=signed-session-secret"
    )

    def fail_discovery(page, settings):
        raise RuntimeError(message)

    monkeypatch.setattr(daily, "discover_playlist_videos", fail_discovery)

    result = _run(settings, imports)
    persisted = load_run_record(result.run_id, settings)
    redacted = result.errors[0]

    assert "navigation failed" in redacted
    assert "api.example.test/run" in redacted
    assert "cdn.example.test/video.mp4" in redacted
    assert "Cookie: <redacted>" in redacted
    assert "Set-Cookie: <redacted>" in redacted
    assert "<redacted>" in redacted
    assert all(secret not in redacted for secret in secrets)
    assert persisted.errors == result.errors


def test_run_error_redacts_quoted_keys_and_full_authorization_credentials(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    secrets = (
        "json-api-secret",
        "dict-cookie-secret",
        "dict-cookie-second-secret",
        "access-secret",
        "password-secret",
        "token-secret",
        "apikey-secret",
        "basic-secret",
        "bearer-secret",
        "custom-secret",
    )
    message = (
        "discovery failure category=navigation context=playlist\n"
        '{"api_key":"json-api-secret","access_token":"access-secret"}\n'
        "{'cookie':'dict-cookie-secret; b=dict-cookie-second-secret',"
        "'password':'password-secret','token':'token-secret'}\n"
        "Authorization: ApiKey apikey-secret\n"
        "Authorization: Basic basic-secret\n"
        "Authorization: Bearer bearer-secret\n"
        "Authorization: CustomScheme custom-secret"
    )

    def fail_discovery(page, settings):
        raise RuntimeError(message)

    monkeypatch.setattr(daily, "discover_playlist_videos", fail_discovery)

    result = _run(settings, imports)
    redacted = result.errors[0]

    assert "category=navigation" in redacted
    assert "context=playlist" in redacted
    assert redacted.count("Authorization: <redacted>") == 4
    assert all(secret not in redacted for secret in secrets)
    assert load_run_record(result.run_id, settings).errors == result.errors


def test_run_records_are_immutable_and_include_full_result(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])

    first = _run(settings, imports)
    first_path = settings.runs_dir / f"{first.run_id}.json"
    original = first_path.read_bytes()
    second = _run(settings, imports)

    assert first.run_id != second.run_id
    assert first_path.read_bytes() == original
    assert len(list(settings.runs_dir.glob("*.json"))) == 2
    payload = json.loads(original)
    assert payload["status"] == RunStatus.SUCCESS
    assert payload["finished_at"] == first.finished_at
    assert payload["downloaded_video_ids"] == []
    assert payload["retryable"] is False


def test_hard_abort_leaves_marker_and_next_run_reconciles_interrupted_record(
    monkeypatch,
    tmp_path,
):
    settings = _settings(tmp_path)
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])
    real_finalize = daily._finalize_owned_run
    interrupted = {}

    def bypass_finalizer(result, resolved, **kwargs):
        interrupted["run_id"] = result.run_id
        marker = resolved.runs_dir / f"{result.run_id}.in-progress.json"
        log = resolved.logs_dir / f"{result.run_id}.log"
        assert marker.is_file()
        assert "stage=run-started" in log.read_text(encoding="utf-8")
        raise KeyboardInterrupt("simulated hard abort")

    monkeypatch.setattr(daily, "_finalize_owned_run", bypass_finalizer)

    with pytest.raises(KeyboardInterrupt, match="simulated hard abort"):
        _run(settings, imports)

    stale_run_id = interrupted["run_id"]
    stale_marker = settings.runs_dir / f"{stale_run_id}.in-progress.json"
    assert stale_marker.is_file()
    assert not (settings.runs_dir / f"{stale_run_id}.json").exists()

    monkeypatch.setattr(daily, "_finalize_owned_run", real_finalize)
    current = _run(settings, imports)

    reconciled = load_run_record(stale_run_id, settings)
    assert reconciled.outcome == RunOutcome.RETRYABLE_FAILURE
    assert reconciled.status == RunStatus.FAILURE
    assert reconciled.retryable is True
    assert "interrupted retryable failure" in reconciled.errors[0]
    assert reconciled.completed_at is not None
    assert not stale_marker.exists()
    assert (settings.runs_dir / f"{current.run_id}.json").is_file()
    assert not list(settings.runs_dir.glob("*.in-progress.json"))
    stale_log = (settings.logs_dir / f"{stale_run_id}.log").read_text(encoding="utf-8")
    assert "stage=run-finished outcome=retryable_failure" in stale_log


def test_marker_creation_failure_is_explicit_and_skips_browser(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])

    def fail_marker_creation(*args, **kwargs):
        raise OSError("marker unavailable")

    monkeypatch.setattr(daily, "save_in_progress_run_record", fail_marker_creation)
    monkeypatch.setattr(
        daily,
        "ChromiumExtensionDownloader",
        lambda settings: pytest.fail("browser must not start without a marker"),
    )

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.RETRYABLE_FAILURE
    assert result.retryable is True
    assert "marker unavailable" in result.errors[0]
    assert load_run_record(result.run_id, settings).errors == result.errors
    assert (settings.logs_dir / f"{result.run_id}.log").is_file()


def test_corrupt_state_produces_explicit_failure_run_record(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    settings.state_path.parent.mkdir(parents=True)
    settings.state_path.write_text('{"version": 1, "videos": ', encoding="utf-8")
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.RETRYABLE_FAILURE
    assert result.retryable is True
    assert "Cannot read automation state" in result.errors[0]
    record = load_run_record(result.run_id, settings)
    assert record.errors == result.errors
    assert record.status == RunStatus.FAILURE


@pytest.mark.parametrize(
    "scenario",
    [
        "dry",
        "no_new",
        "deferred",
        "success",
        "browser_configuration",
        "discovery_error",
        "corrupt_state",
        "state_mismatch",
    ],
)
def test_every_owned_early_exit_writes_one_run_record_and_bounded_log(
    monkeypatch,
    tmp_path,
    scenario,
):
    settings = _settings(tmp_path)
    entries = _entries(VIDEO_IDS[0])
    if scenario == "no_new":
        _seed(settings, last_known=VIDEO_IDS[0], records={VIDEO_IDS[0]: _record(VIDEO_IDS[0])})
    elif scenario == "deferred":
        downloaded = tmp_path / f"{VIDEO_IDS[0]}.mp4"
        downloaded.write_bytes(b"downloaded")
        _seed(
            settings,
            last_known=VIDEO_IDS[0],
            records={
                VIDEO_IDS[0]: _record(
                    VIDEO_IDS[0],
                    path=downloaded,
                    final_status=VideoStatus.DOWNLOADED,
                )
            },
        )
        entries = []
    downloader, imports, _ = _install_fakes(monkeypatch, tmp_path, entries)
    if scenario == "deferred":
        unrelated = tmp_path / "unrelated.mp4"
        unrelated.write_bytes(b"unrelated")
        imports.active_value = imports.job("unrelated", [unrelated], status="running")
    elif scenario == "success":
        imports.quick_status = "completed"
    elif scenario == "browser_configuration":
        def fail_configuration(page, settings):
            raise DownloaderConfigError("extension_missing", "extension unavailable")

        monkeypatch.setattr(daily, "discover_playlist_videos", fail_configuration)
    elif scenario == "discovery_error":
        def fail_discovery(page, settings):
            raise RuntimeError("navigation failed token=secret")

        monkeypatch.setattr(daily, "discover_playlist_videos", fail_discovery)
    elif scenario == "corrupt_state":
        settings.state_path.parent.mkdir(parents=True, exist_ok=True)
        settings.state_path.write_text('{"version": 1, "videos": ', encoding="utf-8")
    elif scenario == "state_mismatch":
        settings.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "revision": 0,
            "playlist_url": "https://www.youtube.com/playlist?list=DIFFERENT",
            "last_known_video_id": None,
            "videos": {},
        }
        settings.state_path.write_text(json.dumps(payload), encoding="utf-8")

    result = _run(settings, imports, dry_run=scenario == "dry")

    _assert_single_run_artifacts(settings, result)
    assert load_run_record(result.run_id, settings).outcome == result.outcome
    log_text = (settings.logs_dir / f"{result.run_id}.log").read_text(encoding="utf-8")
    assert "secret" not in log_text
