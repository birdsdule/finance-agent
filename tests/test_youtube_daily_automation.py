from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from distillation_kol import config
from distillation_kol.automation import (
    DownloaderConfigError,
    DownloaderRetryableError,
    PlaylistVideo,
    RunOutcome,
    RunStatus,
    StateStore,
    VideoRecord,
    VideoStatus,
)
from distillation_kol.automation import youtube_daily as daily
from distillation_kol.automation.state import load_run_record

BASE = "ZZZZZZZZZZZ"
VIDEO_IDS = (
    "AAAAAAAAAAA",
    "BBBBBBBBBBB",
    "CCCCCCCCCCC",
    "DDDDDDDDDDD",
    "EEEEEEEEEEE",
)


def _settings(tmp_path, *, maximum=3):
    return config.load_automation_settings(
        {
            "DKOL_AUTOMATION_ROOT": str(tmp_path / "automation"),
            "DKOL_AUTOMATION_MAX_VIDEOS_PER_RUN": str(maximum),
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
    import_job_id=None,
    retryable=False,
    error=None,
):
    return VideoRecord(
        video_id=video_id,
        title=f"Video {video_id}",
        url=f"https://www.youtube.com/watch?v={video_id}",
        first_seen_at="2026-08-18T00:00:00+00:00",
        download_status=download_status,
        download_path=str(path) if path else None,
        import_job_id=import_job_id,
        final_status=final_status,
        retryable=retryable,
        error=error,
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

    def __enter__(self):
        self.entered += 1
        return self

    def __exit__(self, exc_type, exc, traceback):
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
        self.active_value = None
        self.start_error = None
        self.quick_status = "queued"

    def job(self, job_id, paths, *, status, errors=None):
        job = {
            "id": job_id,
            "kol_id": "yt_blogger",
            "db_path": str(self.db_path),
            "status": status,
            "finished_at": (
                "2026-08-18T01:00:00+00:00"
                if status not in {"queued", "running"}
                else None
            ),
            "files": [{"path": str(Path(path).resolve())} for path in paths],
            "errors": errors or [],
        }
        self.jobs[job_id] = job
        return job

    def active_job(self, kol_id, db_path=None):
        assert kol_id == "yt_blogger"
        assert Path(db_path).resolve() == self.db_path
        return self.active_value

    def load_job(self, job_id):
        return self.jobs.get(job_id)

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

    async def discover(page, settings):
        seen_pages.append(page._page)
        return list(entries)

    monkeypatch.setattr(
        daily,
        "ChromiumExtensionDownloader",
        lambda settings: downloader,
    )
    monkeypatch.setattr(daily, "discover_playlist_videos", discover)
    monkeypatch.setattr(daily, "active_job", imports.active_job)
    monkeypatch.setattr(daily, "load_job", imports.load_job)
    monkeypatch.setattr(daily, "start_import_job", imports.start_import_job)
    return downloader, imports, seen_pages


def _run(settings, imports, *, dry_run=False):
    return daily.run_youtube_daily(
        dry_run=dry_run,
        settings=settings,
        db_path=imports.db_path,
    )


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

    async def backlog(page, settings):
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
    assert retained.download_path and Path(retained.download_path).is_file()
    assert second.outcome == RunOutcome.DOWNLOADED_IMPORT_STARTED
    assert downloader.download_calls == [VIDEO_IDS[0]]
    assert len(imports.start_calls) == 2
    assert StateStore(settings).load().videos[VIDEO_IDS[0]].attempt_count == 2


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
    if job_status in {"completed_with_errors", "failed"}:
        assert record.error == "explicit import error"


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

    async def fail_discovery(page, settings):
        raise DownloaderConfigError("browser_profile", "profile unavailable")

    monkeypatch.setattr(daily, "discover_playlist_videos", fail_discovery)

    result = _run(settings, imports)

    assert result.outcome == RunOutcome.CONFIGURATION_ERROR
    assert result.retryable is False
    assert result.errors == ("browser_profile: profile unavailable",)


def test_transient_discovery_failure_is_explicit_and_retryable(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    _, imports, _ = _install_fakes(monkeypatch, tmp_path, [])

    async def fail_discovery(page, settings):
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
