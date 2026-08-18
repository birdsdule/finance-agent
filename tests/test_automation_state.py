import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from distillation_kol import config
from distillation_kol.automation import (
    AutomationState,
    AutomationStateError,
    InProgressRunRecord,
    MAX_CONSUMED_IMPORT_JOB_IDS,
    PlaylistStateMismatchError,
    RunOutcome,
    RunRecord,
    RunRecordAlreadyExistsError,
    StateRevisionConflictError,
    StateStore,
    VideoRecord,
    VideoStatus,
)
from distillation_kol.automation import state as state_module
from distillation_kol.automation.state import (
    load_run_record,
    load_state,
    save_run_record,
    save_state,
)


def test_in_progress_run_record_preserves_old_five_positional_arguments():
    record = InProgressRunRecord(
        "run-1",
        "2026-08-18T02:00:00+00:00",
        "https://www.youtube.com/playlist?list=PLexample",
        "in_progress",
        1,
    )

    assert record.status == "in_progress"
    assert record.version == 1
    assert record.pid is None


def _settings(tmp_path, *, playlist_url=None):
    env = {"DKOL_AUTOMATION_ROOT": str(tmp_path / "automation")}
    if playlist_url is not None:
        env["DKOL_AUTOMATION_PLAYLIST_URL"] = playlist_url
    return config.load_automation_settings(
        env,
        project_root=tmp_path,
    )


def test_missing_state_returns_safe_empty_configured_state(tmp_path):
    settings = _settings(tmp_path)

    state = load_state(settings)

    assert state == AutomationState.empty(settings.playlist_url)
    assert state.version == 1
    assert state.videos == {}


def test_atomic_state_roundtrip_uses_configured_path(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    record = VideoRecord(
        video_id="dQw4w9WgXcQ",
        title="Daily update",
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        first_seen_at="2026-08-18T02:00:00Z",
        download_status=VideoStatus.DOWNLOADED,
        download_path=r"C:\Downloads\dQw4w9WgXcQ_Daily update.mp4",
        attempt_count=2,
        import_attempts=1,
        import_job_id="job-123",
        final_status=VideoStatus.IMPORT_RUNNING,
        updated_at="2026-08-18T02:02:00Z",
    )
    expected = AutomationState(
        playlist_url=settings.playlist_url,
        last_known_video_id=record.video_id,
        videos={record.video_id: record},
    )
    replace_calls = []
    real_replace = state_module.os.replace

    def recording_replace(source, destination):
        replace_calls.append((source, destination))
        real_replace(source, destination)

    monkeypatch.setattr(state_module.os, "replace", recording_replace)

    path = save_state(expected, settings)

    assert path == settings.state_path
    persisted = load_state(settings)
    assert persisted == replace(expected, revision=1)
    assert replace_calls and replace_calls[0][1] == settings.state_path
    assert replace_calls[0][0] != settings.state_path
    assert not list(settings.state_path.parent.glob("*.tmp"))
    payload = json.loads(settings.state_path.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert payload["revision"] == 1
    assert payload["videos"][record.video_id]["attempt_count"] == 2
    assert payload["videos"][record.video_id]["import_attempts"] == 1
    assert payload["videos"][record.video_id]["updated_at"] == "2026-08-18T02:02:00Z"


def test_state_migrates_missing_import_attempts_and_bounds_consumed_jobs(tmp_path):
    settings = _settings(tmp_path)
    record = VideoRecord(
        video_id="dQw4w9WgXcQ",
        title="Daily update",
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        first_seen_at="2026-08-18T02:00:00Z",
        consumed_import_job_ids=tuple(
            f"job-{index}" for index in range(MAX_CONSUMED_IMPORT_JOB_IDS + 5)
        ),
    )
    payload = AutomationState(
        playlist_url=settings.playlist_url,
        videos={record.video_id: record},
    ).to_dict()
    payload["videos"][record.video_id].pop("import_attempts")
    payload["videos"][record.video_id]["consumed_import_job_ids"] = [
        f"job-{index}" for index in range(MAX_CONSUMED_IMPORT_JOB_IDS + 5)
    ]
    settings.state_path.parent.mkdir(parents=True)
    settings.state_path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = load_state(settings)

    migrated = loaded.videos[record.video_id]
    assert migrated.import_attempts == 0
    assert migrated.consumed_import_job_ids == tuple(
        f"job-{index}" for index in range(5, MAX_CONSUMED_IMPORT_JOB_IDS + 5)
    )


def test_state_functions_lazily_consume_automation_settings(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(
        state_module.config,
        "load_automation_settings",
        lambda: settings,
    )
    expected = AutomationState.empty(settings.playlist_url)

    save_state(expected)

    assert load_state() == replace(expected, revision=1)


def test_corrupt_state_raises_explicit_error_without_resetting_file(tmp_path):
    settings = _settings(tmp_path)
    settings.state_path.parent.mkdir(parents=True)
    corrupt = '{"version": 1, "videos": '
    settings.state_path.write_text(corrupt, encoding="utf-8")

    with pytest.raises(AutomationStateError, match="Cannot read automation state"):
        load_state(settings)

    assert settings.state_path.read_text(encoding="utf-8") == corrupt


def test_invalid_typed_state_schema_raises_explicit_error(tmp_path):
    settings = _settings(tmp_path)
    settings.state_path.parent.mkdir(parents=True)
    settings.state_path.write_text(
        json.dumps(
            {
                "version": 1,
                "playlist_url": settings.playlist_url,
                "last_known_video_id": None,
                "videos": [],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(AutomationStateError, match="videos must be a JSON object"):
        load_state(settings)


def test_two_stale_snapshots_cannot_silently_overwrite_each_other(tmp_path):
    settings = _settings(tmp_path)
    first_snapshot = load_state(settings)
    second_snapshot = load_state(settings)

    save_state(
        replace(first_snapshot, last_known_video_id="AAAAAAAAAAA"),
        settings,
    )

    with pytest.raises(StateRevisionConflictError, match="expected revision 1, got 0"):
        save_state(
            replace(second_snapshot, last_known_video_id="BBBBBBBBBBB"),
            settings,
        )

    persisted = load_state(settings)
    assert persisted.revision == 1
    assert persisted.last_known_video_id == "AAAAAAAAAAA"


def test_state_store_transaction_serializes_load_mutate_save(tmp_path):
    settings = _settings(tmp_path)
    store = StateStore(settings)
    first_entered = threading.Event()
    release_first = threading.Event()
    second_attempted = threading.Event()
    second_entered = threading.Event()
    second_seen = []

    def first_mutation(state):
        first_entered.set()
        assert release_first.wait(timeout=5)
        return replace(state, last_known_video_id="AAAAAAAAAAA")

    def second_mutation(state):
        second_entered.set()
        second_seen.append((state.revision, state.last_known_video_id))
        return replace(state, last_known_video_id="BBBBBBBBBBB")

    def second_transaction():
        second_attempted.set()
        return store.update(second_mutation)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(store.update, first_mutation)
        assert first_entered.wait(timeout=5)
        second = executor.submit(second_transaction)
        assert second_attempted.wait(timeout=5)
        assert not second_entered.wait(timeout=0.2)
        release_first.set()
        first_result = first.result(timeout=5)
        second_result = second.result(timeout=5)

    assert first_result.revision == 1
    assert second_result.revision == 2
    assert second_seen == [(1, "AAAAAAAAAAA")]
    assert load_state(settings) == second_result


def test_load_accepts_same_playlist_id_with_harmless_url_variants(tmp_path):
    persisted_url = (
        "https://www.youtube.com/playlist?feature=share&list=PL-valid_123&index=2"
    )
    configured_url = (
        "https://m.youtube.com/playlist?index=9&list=PL-valid_123&utm_source=test"
    )
    initial_settings = _settings(tmp_path, playlist_url=persisted_url)
    save_state(AutomationState.empty(persisted_url), initial_settings)

    configured_settings = _settings(tmp_path, playlist_url=configured_url)

    loaded = load_state(configured_settings)
    assert loaded.playlist_url == persisted_url
    assert loaded.revision == 1


def test_load_rejects_state_bound_to_a_different_playlist(tmp_path):
    first_url = "https://www.youtube.com/playlist?list=PL-first_123"
    second_url = "https://www.youtube.com/playlist?list=PL-second_456"
    first_settings = _settings(tmp_path, playlist_url=first_url)
    save_state(AutomationState.empty(first_url), first_settings)

    with pytest.raises(
        PlaylistStateMismatchError,
        match="PL-first_123.*PL-second_456",
    ):
        load_state(_settings(tmp_path, playlist_url=second_url))


def test_run_records_are_atomic_and_immutable_per_run_id(tmp_path):
    settings = _settings(tmp_path)
    record = RunRecord(
        run_id="20260818T100000Z",
        started_at="2026-08-18T10:00:00Z",
        completed_at="2026-08-18T10:00:05Z",
        outcome=RunOutcome.COMPLETED,
        playlist_url=settings.playlist_url,
        discovered_video_ids=("dQw4w9WgXcQ",),
        selected_video_ids=("dQw4w9WgXcQ",),
    )

    path = save_run_record(record, settings)

    assert path == settings.runs_dir / f"{record.run_id}.json"
    assert load_run_record(record.run_id, settings) == record
    with pytest.raises(RunRecordAlreadyExistsError, match="already exists"):
        save_run_record(record, settings)
    assert load_run_record(record.run_id, settings) == record


def test_run_record_collision_cannot_replace_existing_payload(tmp_path):
    settings = _settings(tmp_path)
    first = RunRecord(
        run_id="daily-run",
        started_at="2026-08-18T10:00:00Z",
        outcome=RunOutcome.NO_NEW_VIDEO,
    )
    collision = RunRecord(
        run_id="daily-run",
        started_at="2026-08-18T10:30:00Z",
        outcome=RunOutcome.RETRYABLE_ERROR,
        error="temporary failure",
    )
    save_run_record(first, settings)

    with pytest.raises(RunRecordAlreadyExistsError):
        save_run_record(collision, settings)

    assert load_run_record(first.run_id, settings) == first
