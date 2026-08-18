from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from distillation_kol import config
from distillation_kol.automation import launch_handoff
from distillation_kol.automation.launch_handoff import (
    LaunchMarker,
    LaunchMarkerError,
    launch_marker_path,
    load_launch_marker,
    remove_launch_marker,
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
