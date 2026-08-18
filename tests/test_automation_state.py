import json

import pytest

from distillation_kol import config
from distillation_kol.automation import (
    AutomationState,
    AutomationStateError,
    RunOutcome,
    RunRecord,
    RunRecordAlreadyExistsError,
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


def _settings(tmp_path):
    return config.load_automation_settings(
        {"DKOL_AUTOMATION_ROOT": str(tmp_path / "automation")},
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
        import_job_id="job-123",
        final_status=VideoStatus.IMPORT_RUNNING,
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
    assert load_state(settings) == expected
    assert replace_calls and replace_calls[0][1] == settings.state_path
    assert replace_calls[0][0] != settings.state_path
    assert not list(settings.state_path.parent.glob("*.tmp"))
    payload = json.loads(settings.state_path.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert payload["videos"][record.video_id]["attempt_count"] == 2


def test_state_functions_lazily_consume_automation_settings(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(
        state_module.config,
        "load_automation_settings",
        lambda: settings,
    )
    expected = AutomationState.empty(settings.playlist_url)

    save_state(expected)

    assert load_state() == expected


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
