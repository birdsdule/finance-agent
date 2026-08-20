from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from distillation_kol import config, import_center, import_worker
from distillation_kol.config import KOLConfig
from distillation_kol.models import RawItem, Source
from distillation_kol.pipeline import DistillReport
from distillation_kol.store import Store


def _paths(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "IMPORT_SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(config, "IMPORT_JOB_DIR", tmp_path / "jobs")
    monkeypatch.setattr(config, "IMPORT_DIR", tmp_path / "default")
    monkeypatch.setattr(
        import_worker,
        "_save_verification",
        lambda kol_id, day, db_path=None: (
            SimpleNamespace(
                status=import_worker.VerificationStatus.COMPLETED,
                errors=[],
            ),
            tmp_path / f"{day.isoformat()}-verification.md",
        ),
    )


def test_scan_folder_filters_sorts_and_marks_imported(tmp_path):
    db = tmp_path / "dkol.db"
    folder = tmp_path / "rhino"
    folder.mkdir()
    old = folder / "old.mp4"
    old.write_bytes(b"old")
    new = folder / "new.txt"
    new.write_text("transcript", encoding="utf-8")
    tie_a = folder / "a.srt"
    tie_a.write_text("subtitle", encoding="utf-8")
    tie_z = folder / "z.wav"
    tie_z.write_bytes(b"audio")
    (folder / "cover.jpg").write_bytes(b"ignore")
    os.utime(old, (100, 100))
    os.utime(new, (200, 200))
    os.utime(tie_a, (300, 300))
    os.utime(tie_z, (300, 300))

    with Store(db) as store:
        store.add_raw_item(
            RawItem(
                kol_id="yt_blogger",
                source=Source.YOUTUBE,
                url="manual://yt_blogger/old.mp4",
                published_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
                text="already imported",
            )
        )

    items = import_center.scan_import_folder("yt_blogger", folder, db_path=db)
    assert [item.name for item in items] == ["a.srt", "z.wav", "new.txt", "old.mp4"]
    assert [item.imported for item in items] == [False, False, False, True]


def test_import_directory_settings_roundtrip(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    assert import_center.load_import_directory() == tmp_path / "default"
    chosen = tmp_path / "rhino"
    assert import_center.save_import_directory(chosen) == chosen
    assert import_center.load_import_directory() == chosen


def test_active_job_prevents_duplicate_worker(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    worker_token = "matching-token"
    job = {
        "id": "existing",
        "kol_id": "yt_blogger",
        "status": "running",
        "stage": "ingest",
        "created_at": "2026-08-11T00:00:00+00:00",
        "pid": os.getpid(),
        "worker_token": worker_token,
        "errors": [],
    }
    import_center.save_job(job)
    import_center.write_worker_heartbeat(job["id"], worker_token)

    def should_not_start(*args, **kwargs):
        raise AssertionError("must reuse the active job")

    monkeypatch.setattr(import_center.subprocess, "Popen", should_not_start)
    result = import_center.start_import_job("yt_blogger", [str(tmp_path / "new.mp4")])
    assert result["id"] == "existing"


def test_active_jobs_and_launches_are_scoped_by_database(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    db_a = tmp_path / "a.db"
    db_a_alias = tmp_path / "nested" / ".." / "a.db"
    db_b = tmp_path / "b.db"
    monkeypatch.setattr(config, "DB_PATH", db_a)
    worker_token = "db-a-token"
    import_center.save_job(
        {
            "id": "db-a-active",
            "kol_id": "yt_blogger",
            "db_path": str(db_a),
            "status": "running",
            "stage": "ingest",
            "created_at": "2026-08-11T00:00:00+00:00",
            "pid": os.getpid(),
            "worker_token": worker_token,
            "errors": [],
        }
    )
    import_center.write_worker_heartbeat("db-a-active", worker_token)
    launches = []

    def fake_popen(*args, **kwargs):
        launches.append((args, kwargs))
        return SimpleNamespace(pid=os.getpid())

    monkeypatch.setattr(import_center.subprocess, "Popen", fake_popen)

    same_db = import_center.start_import_job(
        "yt_blogger",
        [str(tmp_path / "same.txt")],
        db_path=db_a_alias,
    )
    other_db = import_center.start_import_job(
        "yt_blogger",
        [str(tmp_path / "other.txt")],
        db_path=db_b,
    )

    assert same_db["id"] == "db-a-active"
    assert other_db["id"] != same_db["id"]
    assert other_db["db_path"] == str(db_b.resolve())
    assert len(launches) == 1
    assert import_center.active_job("yt_blogger", db_a_alias)["id"] == "db-a-active"
    assert import_center.active_job("yt_blogger", db_b)["id"] == other_db["id"]
    assert import_center.latest_job("yt_blogger", db_a)["id"] == "db-a-active"
    assert import_center.latest_job("yt_blogger", db_b)["id"] == other_db["id"]


def test_legacy_job_without_database_only_matches_default(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    default_db = tmp_path / "default.db"
    monkeypatch.setattr(config, "DB_PATH", default_db)
    import_center.save_job(
        {
            "id": "legacy",
            "kol_id": "yt_blogger",
            "status": "completed",
            "stage": "done",
            "created_at": "2026-08-11T00:00:00+00:00",
            "errors": [],
        }
    )

    assert import_center.latest_job("yt_blogger", default_db)["id"] == "legacy"
    assert import_center.latest_job("yt_blogger", tmp_path / "other.db") is None


def test_active_job_wins_over_newer_terminal_job(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    worker_token = "matching-token"
    import_center.save_job(
        {
            "id": "active",
            "kol_id": "yt_blogger",
            "status": "running",
            "stage": "ingest",
            "created_at": "2026-08-10T00:00:00+00:00",
            "pid": os.getpid(),
            "worker_token": worker_token,
            "errors": [],
        }
    )
    import_center.write_worker_heartbeat("active", worker_token)
    import_center.save_job(
        {
            "id": "newer-terminal",
            "kol_id": "yt_blogger",
            "status": "completed",
            "stage": "done",
            "created_at": "2026-08-11T00:00:00+00:00",
            "pid": None,
            "errors": [],
        }
    )
    monkeypatch.setattr(
        import_center.subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("must not start while any active job exists")
        ),
    )

    result = import_center.start_import_job("yt_blogger", [str(tmp_path / "new.mp4")])

    assert result["id"] == "active"
    assert import_center.latest_job("yt_blogger")["id"] == "active"


def test_find_jobs_for_paths_is_scoped_normalized_newest_first_and_includes_terminal(
    monkeypatch,
    tmp_path,
):
    _paths(monkeypatch, tmp_path)
    db = tmp_path / "dkol.db"
    selected = tmp_path / "downloads" / "video.mp4"
    selected.parent.mkdir()
    selected.write_bytes(b"video")
    other = tmp_path / "other.mp4"
    other.write_bytes(b"other")
    jobs = [
        {
            "id": "older-completed",
            "kol_id": "yt_blogger",
            "db_path": str(db),
            "status": "completed",
            "created_at": "2026-08-18T00:00:00+00:00",
            "files": [{"path": str(selected.resolve())}],
        },
        {
            "id": "newer-failed",
            "kol_id": "yt_blogger",
            "db_path": str(tmp_path / "nested" / ".." / "dkol.db"),
            "status": "failed",
            "created_at": "2026-08-18T01:00:00+00:00",
            "files": [{"path": str(selected.parent / "." / selected.name)}],
        },
        {
            "id": "wrong-path",
            "kol_id": "yt_blogger",
            "db_path": str(db),
            "status": "completed",
            "created_at": "2026-08-18T02:00:00+00:00",
            "files": [{"path": str(other)}],
        },
        {
            "id": "wrong-db",
            "kol_id": "yt_blogger",
            "db_path": str(tmp_path / "other.db"),
            "status": "completed",
            "created_at": "2026-08-18T03:00:00+00:00",
            "files": [{"path": str(selected)}],
        },
    ]
    for job in jobs:
        import_center.save_job(job)

    found = import_center.find_jobs_for_paths(
        "yt_blogger",
        [selected.parent / ".." / "downloads" / selected.name],
        db_path=tmp_path / "." / "dkol.db",
    )

    assert [job["id"] for job in found] == ["newer-failed", "older-completed"]


def test_concurrent_launches_create_only_one_job(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    selected = tmp_path / "new.txt"
    selected.write_text("transcript", encoding="utf-8")
    calls = []
    call_lock = threading.Lock()

    def fake_popen(*args, **kwargs):
        with call_lock:
            calls.append((args, kwargs))
        return SimpleNamespace(pid=os.getpid())

    monkeypatch.setattr(import_center.subprocess, "Popen", fake_popen)
    barrier = threading.Barrier(3)
    results = []

    def launch():
        barrier.wait()
        results.append(import_center.start_import_job("yt_blogger", [str(selected)]))

    threads = [threading.Thread(target=launch) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join()

    assert len(calls) == 1
    assert len({job["id"] for job in results}) == 1
    assert len(list(config.IMPORT_JOB_DIR.glob("*.json"))) == 1


def test_job_lock_serializes_threads_without_unlinking_stable_file(
    monkeypatch,
    tmp_path,
):
    _paths(monkeypatch, tmp_path)
    job_id = "shared-job"
    lock_path = import_center._job_lock_path(job_id)
    lock_path.parent.mkdir(parents=True)
    original_contents = b"stable advisory lock"
    lock_path.write_bytes(original_contents)
    first_entered = threading.Event()
    release_first = threading.Event()
    second_entered = threading.Event()
    failures = []

    def first_contender():
        try:
            with import_center._job_lock(job_id):
                first_entered.set()
                assert release_first.wait(timeout=2)
        except Exception as exc:
            failures.append(exc)

    def second_contender():
        try:
            assert first_entered.wait(timeout=2)
            with import_center._job_lock(job_id):
                second_entered.set()
        except Exception as exc:
            failures.append(exc)

    first = threading.Thread(target=first_contender)
    second = threading.Thread(target=second_contender)
    first.start()
    assert first_entered.wait(timeout=2)
    second.start()

    assert not second_entered.wait(timeout=0.2)
    assert lock_path.exists()
    release_first.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert not first.is_alive()
    assert not second.is_alive()
    assert failures == []
    assert second_entered.is_set()
    assert lock_path.read_bytes() == original_contents


def test_start_job_persists_resolved_db_path_and_worker_token(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    default_db = tmp_path / "default.db"
    selected_db = tmp_path / "selected" / ".." / "selected.db"
    selected = tmp_path / "new.txt"
    selected.write_text("transcript", encoding="utf-8")
    monkeypatch.setattr(config, "DB_PATH", default_db)
    monkeypatch.setattr(
        import_center.subprocess,
        "Popen",
        lambda *args, **kwargs: SimpleNamespace(pid=os.getpid()),
    )

    job = import_center.start_import_job(
        "yt_blogger",
        [str(selected)],
        db_path=selected_db,
    )

    assert job["db_path"] == str(selected_db.resolve())
    assert job["worker_token"]
    assert not default_db.exists()


def test_start_job_rejects_unknown_and_unsupported_kols(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    monkeypatch.setattr(
        import_center,
        "load_kols",
        lambda: {
            "x_blogger": KOLConfig("x_blogger", "X Blogger", "x"),
        },
    )
    monkeypatch.setattr(
        import_center.subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("unsupported jobs must not launch")
        ),
    )

    with pytest.raises(ValueError, match="不存在"):
        import_center.start_import_job("missing", [str(tmp_path / "new.txt")])
    with pytest.raises(ValueError, match="不支持本地文件导入"):
        import_center.start_import_job("x_blogger", [str(tmp_path / "new.txt")])
    assert not config.IMPORT_JOB_DIR.exists()


def test_refresh_job_accepts_live_worker_with_fresh_matching_heartbeat(
    monkeypatch,
    tmp_path,
):
    _paths(monkeypatch, tmp_path)
    job = {
        "id": "healthy",
        "kol_id": "yt_blogger",
        "status": "running",
        "stage": "ingest",
        "created_at": "2026-08-11T00:00:00+00:00",
        "started_at": "2026-08-11T00:00:01+00:00",
        "pid": 12345,
        "worker_token": "healthy-token",
        "errors": [],
    }
    import_center.save_job(job)
    import_center.write_worker_heartbeat(job["id"], job["worker_token"], pid=job["pid"])
    monkeypatch.setattr(import_center, "_pid_running", lambda pid: True)

    refreshed = import_center.refresh_job(import_center.load_job(job["id"]))

    assert refreshed["status"] == "running"
    assert refreshed["errors"] == []


def test_refresh_job_allows_heartbeat_startup_grace(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    job = {
        "id": "starting",
        "kol_id": "yt_blogger",
        "status": "running",
        "stage": "ingest",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "pid": 12345,
        "worker_token": "starting-token",
        "errors": [],
    }
    import_center.save_job(job)
    monkeypatch.setattr(import_center, "_pid_running", lambda pid: True)

    refreshed = import_center.refresh_job(import_center.load_job(job["id"]))

    assert refreshed["status"] == "running"
    assert refreshed["errors"] == []


@pytest.mark.parametrize("heartbeat_kind", ["stale", "mismatched"])
def test_refresh_job_fails_live_worker_with_invalid_heartbeat(
    monkeypatch,
    tmp_path,
    heartbeat_kind,
):
    _paths(monkeypatch, tmp_path)
    job = {
        "id": f"invalid-{heartbeat_kind}",
        "kol_id": "yt_blogger",
        "status": "running",
        "stage": "ingest",
        "created_at": "2026-08-11T00:00:00+00:00",
        "started_at": "2026-08-11T00:00:01+00:00",
        "pid": 12345,
        "worker_token": "expected-token",
        "errors": [],
    }
    import_center.save_job(job)
    heartbeat = {
        "job_id": job["id"],
        "worker_token": (
            "wrong-token" if heartbeat_kind == "mismatched" else job["worker_token"]
        ),
        "pid": job["pid"],
        "updated_at": (
            datetime.now(timezone.utc).isoformat()
            if heartbeat_kind == "mismatched"
            else "2026-08-11T00:00:02+00:00"
        ),
    }
    import_center._atomic_write_json(
        import_center._heartbeat_path(job["id"]),
        heartbeat,
    )
    monkeypatch.setattr(import_center, "_pid_running", lambda pid: True)

    refreshed = import_center.refresh_job(import_center.load_job(job["id"]))

    assert refreshed["status"] == "failed"
    assert refreshed["stage"] == "done"
    assert any("心跳" in error for error in refreshed["errors"])


def test_refresh_job_never_changes_terminal_state(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    job = {
        "id": "terminal",
        "kol_id": "yt_blogger",
        "status": "completed",
        "stage": "done",
        "created_at": "2026-08-11T00:00:00+00:00",
        "pid": 12345,
        "worker_token": "old-token",
        "errors": [],
    }
    import_center.save_job(job)
    monkeypatch.setattr(
        import_center,
        "_pid_running",
        lambda pid: (_ for _ in ()).throw(
            AssertionError("terminal jobs must not be revalidated")
        ),
    )

    refreshed = import_center.refresh_job(import_center.load_job(job["id"]))

    assert refreshed["status"] == "completed"
    assert refreshed["errors"] == []


def test_monitor_revocation_fences_stale_worker_save(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    worker_token = "stale-token"
    job = {
        "id": "stale-live-worker",
        "kol_id": "yt_blogger",
        "status": "running",
        "stage": "ingest",
        "created_at": "2026-08-11T00:00:00+00:00",
        "started_at": "2026-08-11T00:00:01+00:00",
        "pid": 12345,
        "worker_token": worker_token,
        "errors": [],
    }
    import_center.save_job(job)
    import_center._atomic_write_json(
        import_center._heartbeat_path(job["id"]),
        {
            "job_id": job["id"],
            "worker_token": worker_token,
            "pid": job["pid"],
            "updated_at": "2026-08-11T00:00:02+00:00",
        },
    )
    stale_worker_copy = import_center.load_job(job["id"])
    monkeypatch.setattr(import_center, "_pid_running", lambda pid: True)

    revoked = import_center.refresh_job(job)

    assert revoked["status"] == "failed"
    assert revoked["worker_token"] is None
    assert not import_center._heartbeat_path(job["id"]).exists()
    stale_worker_copy["status"] = "completed"
    stale_worker_copy["stage"] = "done"
    with pytest.raises(import_center.WorkerLeaseLost):
        import_center.save_worker_job(stale_worker_copy, worker_token)
    persisted = import_center.load_job(job["id"])
    assert persisted["status"] == "failed"
    assert any("心跳" in error for error in persisted["errors"])


def test_heartbeat_thread_stops_after_lease_loss(monkeypatch):
    writes = iter([True, False])
    monkeypatch.setattr(import_worker, "WORKER_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(
        import_worker,
        "write_worker_heartbeat",
        lambda *args, **kwargs: next(writes),
    )
    monkeypatch.setattr(
        import_worker,
        "clear_worker_heartbeat",
        lambda *args, **kwargs: None,
    )
    heartbeat = import_worker._WorkerHeartbeat("job", "token")

    heartbeat.start()
    deadline = time.monotonic() + 1
    while heartbeat._thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)

    assert not heartbeat._thread.is_alive()
    heartbeat.stop()


def test_worker_continues_after_one_file_failure(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("one", encoding="utf-8")
    second.write_text("two", encoding="utf-8")
    job = {
        "id": "job-1",
        "kol_id": "yt_blogger",
        "status": "queued",
        "stage": "ingest",
        "created_at": "2026-08-11T00:00:00+00:00",
        "pid": None,
        "files": [
            {"path": str(first), "name": first.name, "status": "pending",
             "date": None, "error": None},
            {"path": str(second), "name": second.name, "status": "pending",
             "date": None, "error": None},
        ],
        "dates": [],
        "beliefs_added": 0,
        "briefings": [],
        "errors": [],
    }
    import_center.save_job(job)

    def fake_ingest(kol_id, files, db_path=None):
        if Path(files[0]).name == "second.txt":
            raise RuntimeError("bad transcript")
        return [date(2026, 8, 10)]

    monkeypatch.setattr(import_worker, "ingest_days", fake_ingest)
    monkeypatch.setattr(
        import_worker,
        "distill_report",
        lambda kol_id, db_path=None: DistillReport(inserted=7),
    )
    monkeypatch.setattr(
        import_worker,
        "_save_briefing",
        lambda kol_id, day, db_path=None: tmp_path / f"{day.isoformat()}.md",
    )

    result = import_worker.run_import_job("job-1")
    assert result["status"] == "completed_with_errors"
    assert result["beliefs_added"] == 7
    assert result["dates"] == ["2026-08-10"]
    assert [item["status"] for item in result["files"]] == ["imported", "failed"]
    assert result["briefings"][0]["status"] == "completed"
    assert "bad transcript" in result["errors"][0]


def test_worker_distills_once_and_keeps_briefing_failures(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    files = []
    for name in ("first.txt", "second.txt", "third.txt"):
        path = tmp_path / name
        path.write_text(name, encoding="utf-8")
        files.append(
            {
                "path": str(path),
                "name": name,
                "status": "pending",
                "date": None,
                "error": None,
            }
        )
    import_center.save_job(
        {
            "id": "job-2",
            "kol_id": "yt_blogger",
            "status": "queued",
            "stage": "ingest",
            "created_at": "2026-08-11T00:00:00+00:00",
            "pid": None,
            "files": files,
            "dates": [],
            "beliefs_added": 0,
            "briefings": [],
            "errors": [],
        }
    )

    ingest_dates = {
        "first.txt": date(2026, 8, 10),
        "second.txt": date(2026, 8, 10),
        "third.txt": date(2026, 8, 11),
    }
    monkeypatch.setattr(
        import_worker,
        "ingest_days",
        lambda kol_id, files, db_path=None: [ingest_dates[Path(files[0]).name]],
    )
    distill_calls = []

    def fake_distill(kol_id, db_path=None):
        distill_calls.append((kol_id, db_path))
        return DistillReport(inserted=4)

    monkeypatch.setattr(import_worker, "distill_report", fake_distill)

    def fake_briefing(kol_id, day, db_path=None):
        if day == date(2026, 8, 11):
            raise RuntimeError("LLM unavailable")
        return tmp_path / f"{day.isoformat()}.md"

    monkeypatch.setattr(import_worker, "_save_briefing", fake_briefing)

    result = import_worker.run_import_job("job-2")

    assert result["status"] == "completed_with_errors"
    assert distill_calls == [("yt_blogger", config.DB_PATH)]
    assert result["beliefs_added"] == 4
    assert result["dates"] == ["2026-08-10", "2026-08-11"]
    assert [item["status"] for item in result["files"]] == ["imported"] * 3
    assert [item["status"] for item in result["briefings"]] == ["completed", "failed"]
    assert "2026-08-11 日报生成失败: LLM unavailable" in result["errors"]


def test_worker_keeps_briefing_when_verification_fails(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    selected = tmp_path / "selected.txt"
    selected.write_text("selected", encoding="utf-8")
    import_center.save_job(
        {
            "id": "job-verification-error",
            "kol_id": "yt_blogger",
            "status": "queued",
            "stage": "ingest",
            "created_at": "2026-08-18T00:00:00+00:00",
            "pid": None,
            "files": [
                {
                    "path": str(selected),
                    "name": selected.name,
                    "status": "pending",
                    "date": None,
                    "error": None,
                }
            ],
            "dates": [],
            "beliefs_added": 0,
            "briefings": [],
            "errors": [],
        }
    )
    monkeypatch.setattr(
        import_worker,
        "ingest_days",
        lambda kol_id, files, db_path=None: [date(2026, 8, 18)],
    )
    monkeypatch.setattr(
        import_worker,
        "distill_report",
        lambda kol_id, db_path=None: DistillReport(inserted=1),
    )
    base_path = tmp_path / "brief.md"
    monkeypatch.setattr(
        import_worker,
        "_save_briefing",
        lambda kol_id, day, db_path=None: base_path,
    )
    monkeypatch.setattr(
        import_worker,
        "_save_verification",
        lambda kol_id, day, db_path=None: (
            SimpleNamespace(
                status=import_worker.VerificationStatus.FAILED,
                errors=[SimpleNamespace(message="Tavily unavailable")],
            ),
            tmp_path / "verification.md",
        ),
    )

    result = import_worker.run_import_job("job-verification-error")

    assert result["status"] == "completed_with_errors"
    assert result["briefings"][0]["status"] == "completed"
    assert result["briefings"][0]["path"] == str(base_path)
    assert result["briefings"][0]["verification_status"] == "failed"
    assert "Tavily unavailable" in result["errors"][-1]


def test_save_briefing_scopes_consult_path_by_database(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONSULT_DIR", tmp_path / "consults")
    day = date(2026, 8, 10)
    db_a = tmp_path / "a.db"
    db_b = tmp_path / "b.db"

    def fake_build_briefing(kol_id, requested_day, force=False, db_path=None):
        assert (kol_id, requested_day, force) == ("yt_blogger", day, True)
        return SimpleNamespace(
            kol_name="RhinoFinance",
            text="same briefing",
            beliefs=[],
        )

    monkeypatch.setattr(import_worker, "build_briefing", fake_build_briefing)

    path_a = import_worker._save_briefing("yt_blogger", day, db_path=db_a)
    path_b = import_worker._save_briefing("yt_blogger", day, db_path=db_b)

    assert path_a != path_b
    assert path_a.parent == path_b.parent == config.CONSULT_DIR / day.isoformat()
    assert f"brief-{config.db_path_hash(db_a)}" in path_a.name
    assert f"brief-{config.db_path_hash(db_b)}" in path_b.name
    title_a = path_a.read_text(encoding="utf-8").splitlines()[0]
    title_b = path_b.read_text(encoding="utf-8").splitlines()[0]
    assert title_a == title_b == "# RhinoFinance 2026-08-10 视频简报"


def test_worker_records_extraction_failure_and_continues(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "dkol.db")
    selected = tmp_path / "selected.txt"
    selected.write_text("selected", encoding="utf-8")
    import_center.save_job(
        {
            "id": "job-distill-error",
            "kol_id": "yt_blogger",
            "status": "queued",
            "stage": "ingest",
            "created_at": "2026-08-18T00:00:00+00:00",
            "pid": None,
            "files": [
                {
                    "path": str(selected),
                    "name": selected.name,
                    "status": "pending",
                    "date": None,
                    "error": None,
                }
            ],
            "dates": [],
            "beliefs_added": 0,
            "briefings": [],
            "errors": [],
        }
    )
    with Store(config.DB_PATH) as store:
        failed_id = store.add_raw_item(
            RawItem(
                kol_id="yt_blogger",
                source=Source.YOUTUBE,
                url="manual://yt_blogger/failed.txt",
                published_at=datetime(2026, 8, 18, tzinfo=timezone.utc),
                text="failed extraction",
            )
        )
        successful_id = store.add_raw_item(
            RawItem(
                kol_id="yt_blogger",
                source=Source.YOUTUBE,
                url="manual://yt_blogger/success.txt",
                published_at=datetime(2026, 8, 18, tzinfo=timezone.utc),
                text="successful extraction",
            )
        )

    monkeypatch.setattr(
        import_worker,
        "ingest_days",
        lambda kol_id, files, db_path=None: [date(2026, 8, 18)],
    )
    from distillation_kol import llm

    def fake_call(system, user, model=None):
        if "failed extraction" in user:
            return "malformed model response"
        return json.dumps({
            "beliefs": [
                {
                    "type": "position",
                    "subject": "NVDA",
                    "statement": "I remain bullish on NVDA",
                    "stance": "bullish",
                    "quote": "看多 NVDA",
                }
            ]
        })

    monkeypatch.setattr(llm, "call_json", fake_call)
    monkeypatch.setattr(
        import_worker,
        "_save_briefing",
        lambda kol_id, day, db_path=None: tmp_path / f"{day.isoformat()}.md",
    )

    result = import_worker.run_import_job("job-distill-error")

    assert result["status"] == "completed_with_errors"
    assert result["beliefs_added"] == 1
    assert any(
        "manual://yt_blogger/failed.txt" in error
        and "could not parse extraction JSON" in error
        for error in result["errors"]
    )
    with Store(config.DB_PATH) as store:
        assert [item.id for item in store.pending_raw_items("yt_blogger")] == [failed_id]
        assert len(store.active_beliefs("yt_blogger")) == 1
        assert successful_id not in {
            item.id for item in store.pending_raw_items("yt_blogger")
        }


def test_worker_uses_job_database_for_every_database_stage(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    default_db = tmp_path / "default.db"
    selected_db = tmp_path / "selected.db"
    selected = tmp_path / "selected.txt"
    selected.write_text("selected", encoding="utf-8")
    monkeypatch.setattr(config, "DB_PATH", default_db)
    import_center.save_job(
        {
            "id": "job-selected-db",
            "kol_id": "yt_blogger",
            "db_path": str(selected_db),
            "worker_token": "selected-db-token",
            "status": "queued",
            "stage": "ingest",
            "created_at": "2026-08-18T00:00:00+00:00",
            "pid": None,
            "files": [
                {
                    "path": str(selected),
                    "name": selected.name,
                    "status": "pending",
                    "date": None,
                    "error": None,
                }
            ],
            "dates": [],
            "beliefs_added": 0,
            "briefings": [],
            "errors": [],
        }
    )
    calls = []

    def fake_ingest(kol_id, files, db_path=None):
        calls.append(("ingest", db_path))
        return [date(2026, 8, 18)]

    def fake_distill(kol_id, db_path=None):
        calls.append(("distill", db_path))
        return DistillReport(inserted=1)

    def fake_brief(kol_id, day, db_path=None):
        calls.append(("brief", db_path))
        return tmp_path / "brief.md"

    monkeypatch.setattr(import_worker, "ingest_days", fake_ingest)
    monkeypatch.setattr(import_worker, "distill_report", fake_distill)
    monkeypatch.setattr(import_worker, "_save_briefing", fake_brief)

    result = import_worker.run_import_job("job-selected-db")

    assert result["status"] == "completed"
    assert calls == [
        ("ingest", selected_db),
        ("distill", selected_db),
        ("brief", selected_db),
    ]
    assert not import_center._heartbeat_path(result["id"]).exists()
    assert not default_db.exists()


def test_worker_marks_all_file_failures_failed_and_returns_nonzero(
    monkeypatch,
    tmp_path,
):
    _paths(monkeypatch, tmp_path)
    selected = tmp_path / "selected.txt"
    selected.write_text("selected", encoding="utf-8")
    import_center.save_job(
        {
            "id": "job-all-failed",
            "kol_id": "yt_blogger",
            "status": "queued",
            "stage": "ingest",
            "created_at": "2026-08-18T00:00:00+00:00",
            "pid": None,
            "files": [
                {
                    "path": str(selected),
                    "name": selected.name,
                    "status": "pending",
                    "date": None,
                    "error": None,
                }
            ],
            "dates": [],
            "beliefs_added": 0,
            "briefings": [],
            "errors": [],
        }
    )
    monkeypatch.setattr(
        import_worker,
        "ingest_days",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("bad file")),
    )

    result = import_worker.run_import_job("job-all-failed")

    assert result["status"] == "failed"
    assert result["files"][0]["status"] == "failed"
    monkeypatch.setattr(import_worker, "run_import_job", lambda job_id: result)
    monkeypatch.setattr(sys, "argv", ["import-worker", "--job-id", result["id"]])
    assert import_worker.main() == 1


def test_worker_all_skipped_without_errors_completes(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    selected = tmp_path / "selected.txt"
    selected.write_text("selected", encoding="utf-8")
    import_center.save_job(
        {
            "id": "job-skipped",
            "kol_id": "yt_blogger",
            "status": "queued",
            "stage": "ingest",
            "created_at": "2026-08-18T00:00:00+00:00",
            "pid": None,
            "files": [
                {
                    "path": str(selected),
                    "name": selected.name,
                    "status": "pending",
                    "date": None,
                    "error": None,
                }
            ],
            "dates": [],
            "beliefs_added": 0,
            "briefings": [],
            "errors": [],
        }
    )
    monkeypatch.setattr(import_worker, "ingest_days", lambda *args, **kwargs: [])

    result = import_worker.run_import_job("job-skipped")

    assert result["status"] == "completed"
    assert result["files"][0]["status"] == "skipped"


def test_worker_saves_terminal_status_before_heartbeat_cleanup(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    import_center.save_job(
        {
            "id": "terminal-before-cleanup",
            "kol_id": "yt_blogger",
            "status": "queued",
            "stage": "ingest",
            "created_at": "2026-08-18T00:00:00+00:00",
            "pid": None,
            "files": [],
            "dates": [],
            "beliefs_added": 0,
            "briefings": [],
            "errors": [],
        }
    )
    observed = []
    original_clear = import_center.clear_worker_heartbeat

    def checking_clear(job_id, worker_token=None):
        persisted = import_center.load_job(job_id)
        observed.append(
            (
                persisted["status"],
                import_center._heartbeat_path(job_id).exists(),
            )
        )
        return original_clear(job_id, worker_token)

    monkeypatch.setattr(import_worker, "clear_worker_heartbeat", checking_clear)

    result = import_worker.run_import_job("terminal-before-cleanup")

    assert result["status"] == "completed"
    assert observed == [("completed", True)]
    assert not import_center._heartbeat_path(result["id"]).exists()
