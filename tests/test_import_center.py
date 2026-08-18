from __future__ import annotations

import os
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from distillation_kol import config, import_center, import_worker
from distillation_kol.models import BeliefType, BeliefUnit, RawItem, Source, Stance
from distillation_kol.pipeline import DistillReport
from distillation_kol.store import Store


def _paths(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "IMPORT_SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(config, "IMPORT_JOB_DIR", tmp_path / "jobs")
    monkeypatch.setattr(config, "IMPORT_DIR", tmp_path / "default")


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
    job = {
        "id": "existing",
        "kol_id": "yt_blogger",
        "status": "running",
        "stage": "ingest",
        "created_at": "2026-08-11T00:00:00+00:00",
        "pid": os.getpid(),
        "errors": [],
    }
    import_center.save_job(job)

    def should_not_start(*args, **kwargs):
        raise AssertionError("must reuse the active job")

    monkeypatch.setattr(import_center.subprocess, "Popen", should_not_start)
    result = import_center.start_import_job("yt_blogger", [str(tmp_path / "new.mp4")])
    assert result["id"] == "existing"


def test_active_job_wins_over_newer_terminal_job(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    import_center.save_job(
        {
            "id": "active",
            "kol_id": "yt_blogger",
            "status": "running",
            "stage": "ingest",
            "created_at": "2026-08-10T00:00:00+00:00",
            "pid": os.getpid(),
            "errors": [],
        }
    )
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

    def fake_ingest(kol_id, files):
        if Path(files[0]).name == "second.txt":
            raise RuntimeError("bad transcript")
        return [date(2026, 8, 10)]

    monkeypatch.setattr(import_worker, "ingest_days", fake_ingest)
    monkeypatch.setattr(
        import_worker,
        "distill_report",
        lambda kol_id: DistillReport(inserted=7),
    )
    monkeypatch.setattr(
        import_worker,
        "_save_briefing",
        lambda kol_id, day: tmp_path / f"{day.isoformat()}.md",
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
        lambda kol_id, files: [ingest_dates[Path(files[0]).name]],
    )
    distill_calls = []

    def fake_distill(kol_id):
        distill_calls.append(kol_id)
        return DistillReport(inserted=4)

    monkeypatch.setattr(import_worker, "distill_report", fake_distill)

    def fake_briefing(kol_id, day):
        if day == date(2026, 8, 11):
            raise RuntimeError("LLM unavailable")
        return tmp_path / f"{day.isoformat()}.md"

    monkeypatch.setattr(import_worker, "_save_briefing", fake_briefing)

    result = import_worker.run_import_job("job-2")

    assert result["status"] == "completed_with_errors"
    assert distill_calls == ["yt_blogger"]
    assert result["beliefs_added"] == 4
    assert result["dates"] == ["2026-08-10", "2026-08-11"]
    assert [item["status"] for item in result["files"]] == ["imported"] * 3
    assert [item["status"] for item in result["briefings"]] == ["completed", "failed"]
    assert "2026-08-11 日报生成失败: LLM unavailable" in result["errors"]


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
        lambda kol_id, files: [date(2026, 8, 18)],
    )
    from distillation_kol.distill import extractor

    def fake_extract(item):
        if item.id == failed_id:
            raise RuntimeError("malformed model response")
        return [
            BeliefUnit(
                kol_id=item.kol_id,
                type=BeliefType.POSITION,
                subject="NVDA",
                statement="I remain bullish on NVDA",
                stance=Stance.BULLISH,
                quote="看多 NVDA",
                effective_date=item.published_at.date(),
                source_item_id=item.id,
                source_url=item.url,
            )
        ]

    monkeypatch.setattr(extractor, "extract_beliefs", fake_extract)
    monkeypatch.setattr(
        import_worker,
        "_save_briefing",
        lambda kol_id, day: tmp_path / f"{day.isoformat()}.md",
    )

    result = import_worker.run_import_job("job-distill-error")

    assert result["status"] == "completed_with_errors"
    assert result["beliefs_added"] == 1
    assert any(
        "manual://yt_blogger/failed.txt" in error
        and "malformed model response" in error
        for error in result["errors"]
    )
    with Store(config.DB_PATH) as store:
        assert [item.id for item in store.pending_raw_items("yt_blogger")] == [failed_id]
        assert len(store.active_beliefs("yt_blogger")) == 1
        assert successful_id not in {
            item.id for item in store.pending_raw_items("yt_blogger")
        }
