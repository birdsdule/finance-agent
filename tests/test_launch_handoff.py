from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from distillation_kol import config
from distillation_kol.automation import launch_handoff
from distillation_kol.automation.launch_handoff import (
    LaunchCleanupMarker,
    LaunchMarker,
    LaunchMarkerError,
    launch_cleanup_fallback_path,
    launch_cleanup_marker_path,
    launch_marker_path,
    load_launch_cleanup_markers,
    load_launch_marker,
    remove_launch_marker,
    save_launch_cleanup_marker,
    save_launch_marker,
)


def _settings(tmp_path: Path) -> config.AutomationSettings:
    return config.load_automation_settings(
        {"DKOL_AUTOMATION_ROOT": str(tmp_path / "automation")},
        project_root=tmp_path,
    )


def _marker(tmp_path: Path) -> LaunchMarker:
    return LaunchMarker(
        token="a" * 32,
        child_pid=os.getpid(),
        created_at=datetime.now(timezone.utc).isoformat(),
        expected_command=("distillation_kol.cli", "automate", "youtube-daily"),
        expected_db=str((tmp_path / "dkol.db").resolve()),
    )


def test_launch_marker_preserves_old_five_positional_arguments(tmp_path):
    marker = LaunchMarker(
        "a" * 32,
        os.getpid(),
        datetime.now(timezone.utc).isoformat(),
        ("distillation_kol.cli", "automate", "youtube-daily"),
        str((tmp_path / "dkol.db").resolve()),
    )

    assert marker.version == launch_handoff.LAUNCH_MARKER_VERSION
    assert marker.child_creation_identity is None


def test_cleanup_marker_falls_back_to_secure_user_temp_storage(
    tmp_path,
    monkeypatch,
):
    settings = _settings(tmp_path)
    fallback_path = tmp_path / "user-temp" / ".youtube-daily-cleanup-failed.json"
    marker = LaunchCleanupMarker(
        pid=os.getpid(),
        creation_identity="creation-1",
        token="b" * 32,
        cleanup_failed=True,
        timestamp=datetime.now(timezone.utc).isoformat(),
    )
    primary_path = launch_cleanup_marker_path(settings)
    real_atomic_write = launch_handoff._atomic_write_json

    def fail_primary(path, data, **kwargs):
        if path == primary_path:
            raise LaunchMarkerError("primary unavailable")
        return real_atomic_write(path, data, **kwargs)

    monkeypatch.setattr(
        launch_handoff,
        "launch_cleanup_fallback_path",
        lambda value: fallback_path,
    )
    monkeypatch.setattr(launch_handoff, "_atomic_write_json", fail_primary)

    saved_path = save_launch_cleanup_marker(marker, settings)

    assert saved_path == fallback_path
    assert not primary_path.exists()
    assert load_launch_cleanup_markers(settings) == ((fallback_path, marker),)


def test_cleanup_marker_default_fallback_is_root_specific_user_temp(tmp_path):
    first = _settings(tmp_path / "first")
    second = _settings(tmp_path / "second")

    first_path = launch_cleanup_fallback_path(first)
    second_path = launch_cleanup_fallback_path(second)

    assert first_path != second_path
    assert first_path.name == launch_handoff.LAUNCH_CLEANUP_MARKER_NAME
    assert second_path.name == launch_handoff.LAUNCH_CLEANUP_MARKER_NAME


def test_save_normalizes_parent_mkdir_oserror(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    marker_path = launch_marker_path(settings)
    real_mkdir = Path.mkdir

    def denied_mkdir(path, *args, **kwargs):
        if path == marker_path.parent:
            raise PermissionError(13, "parent denied", str(path))
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", denied_mkdir)

    with pytest.raises(LaunchMarkerError) as exc_info:
        save_launch_marker(_marker(tmp_path), settings)

    assert "create the parent directory" in str(exc_info.value)
    assert str(marker_path) in str(exc_info.value)


def test_save_normalizes_atomic_replace_oserror_and_removes_temp(
    tmp_path,
    monkeypatch,
):
    settings = _settings(tmp_path)
    settings.root.mkdir(parents=True)
    marker_path = launch_marker_path(settings)

    def denied_replace(source, destination):
        raise PermissionError(13, "replace denied", str(destination))

    monkeypatch.setattr(launch_handoff.os, "replace", denied_replace)

    with pytest.raises(LaunchMarkerError) as exc_info:
        save_launch_marker(_marker(tmp_path), settings)

    assert "publish" in str(exc_info.value)
    assert str(marker_path) in str(exc_info.value)
    assert not marker_path.exists()
    assert list(settings.root.glob("*.tmp")) == []


def test_save_reports_temp_cleanup_oserror_when_it_is_only_failure(
    tmp_path,
    monkeypatch,
):
    settings = _settings(tmp_path)
    settings.root.mkdir(parents=True)
    marker_path = launch_marker_path(settings)
    real_unlink = Path.unlink

    def denied_temp_unlink(path, *args, **kwargs):
        if path.name.endswith(".tmp"):
            raise PermissionError(13, "cleanup denied", str(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", denied_temp_unlink)

    with pytest.raises(LaunchMarkerError) as exc_info:
        save_launch_marker(_marker(tmp_path), settings)

    assert "clean up the temporary file" in str(exc_info.value)
    assert str(marker_path) in str(exc_info.value)
    assert marker_path.is_file()


def test_temp_cleanup_oserror_does_not_mask_atomic_replace_error(
    tmp_path,
    monkeypatch,
):
    settings = _settings(tmp_path)
    settings.root.mkdir(parents=True)

    def denied_replace(source, destination):
        raise PermissionError(13, "replace denied", str(destination))

    def denied_unlink(path, *args, **kwargs):
        raise PermissionError(13, "cleanup denied", str(path))

    monkeypatch.setattr(launch_handoff.os, "replace", denied_replace)
    monkeypatch.setattr(Path, "unlink", denied_unlink)

    with pytest.raises(LaunchMarkerError) as exc_info:
        save_launch_marker(_marker(tmp_path), settings)

    assert "publish" in str(exc_info.value)
    assert "replace denied" in str(exc_info.value)
    assert exc_info.value.__notes__ is not None
    assert "cleanup denied" in exc_info.value.__notes__[0]


def test_load_normalizes_marker_open_oserror(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    settings.root.mkdir(parents=True)
    marker_path = launch_marker_path(settings)
    marker_path.write_text("{}", encoding="utf-8")
    real_open = Path.open

    def denied_open(path, *args, **kwargs):
        if path == marker_path:
            raise PermissionError(13, "read denied", str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", denied_open)

    with pytest.raises(LaunchMarkerError) as exc_info:
        load_launch_marker(settings)

    assert "read" in str(exc_info.value)
    assert str(marker_path) in str(exc_info.value)


def test_remove_normalizes_marker_unlink_oserror(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    settings.root.mkdir(parents=True)
    marker_path = launch_marker_path(settings)
    marker_path.write_text("{}", encoding="utf-8")
    real_unlink = Path.unlink

    def denied_unlink(path, *args, **kwargs):
        if path == marker_path:
            raise PermissionError(13, "unlink denied", str(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", denied_unlink)

    with pytest.raises(LaunchMarkerError) as exc_info:
        remove_launch_marker(settings)

    assert "remove" in str(exc_info.value)
    assert str(marker_path) in str(exc_info.value)
