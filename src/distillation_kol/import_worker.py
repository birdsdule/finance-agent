"""Background worker for a dashboard import-center job."""

from __future__ import annotations

import argparse
import os
import traceback
from datetime import date, datetime
from pathlib import Path
from typing import Any

from . import config
from .briefing import build_briefing
from .import_center import load_job, save_job
from .pipeline import distill_report, ingest_days
from .report import write_consult


def _save_briefing(kol_id: str, day: date) -> Path:
    result = build_briefing(kol_id, day, force=True)
    when = datetime(day.year, day.month, day.day).astimezone()
    return write_consult(
        "brief",
        f"{result.kol_name} {day.isoformat()} 视频简报",
        result.text,
        meta={
            "KOL": f"{result.kol_name} ({kol_id})",
            "日期 / Date": day.isoformat(),
            "模型 / Model": config.RESEARCH_MODEL,
        },
        sources=result.beliefs,
        when=when,
    )


def run_import_job(job_id: str) -> dict[str, Any]:
    job = load_job(job_id)
    if job is None:
        raise FileNotFoundError(f"import job not found: {job_id}")

    job["pid"] = os.getpid()
    job["status"] = "running"
    job["stage"] = "ingest"
    job["started_at"] = datetime.now().astimezone().isoformat()
    save_job(job)

    imported_dates: list[date] = []
    try:
        for file_state in job["files"]:
            file_state["status"] = "transcribing"
            save_job(job)
            try:
                days = ingest_days(job["kol_id"], files=[file_state["path"]])
                if days:
                    file_state["status"] = "imported"
                    file_state["date"] = days[0].isoformat()
                    imported_dates.extend(days)
                else:
                    file_state["status"] = "skipped"
            except Exception as exc:  # noqa: BLE001 - one file must not abort the batch
                file_state["status"] = "failed"
                file_state["error"] = str(exc)
                job["errors"].append(f"{file_state['name']}: {exc}")
            save_job(job)

        unique_dates = sorted(set(imported_dates))
        job["dates"] = [day.isoformat() for day in unique_dates]
        if imported_dates:
            job["stage"] = "distill"
            save_job(job)
            try:
                report = distill_report(job["kol_id"])
                job["beliefs_added"] = report.inserted
                for error in report.errors:
                    identity = error.url or f"raw item {error.item_id}"
                    job["errors"].append(f"观点蒸馏失败（{identity}）: {error.message}")
            except Exception as exc:  # noqa: BLE001 - preserve imported transcripts
                job["errors"].append(f"观点蒸馏失败: {exc}")
            save_job(job)

        job["stage"] = "brief"
        save_job(job)
        for day in unique_dates:
            briefing = {"date": day.isoformat(), "status": "running", "path": None, "error": None}
            job["briefings"].append(briefing)
            save_job(job)
            try:
                briefing["path"] = str(_save_briefing(job["kol_id"], day))
                briefing["status"] = "completed"
            except Exception as exc:  # noqa: BLE001 - importing/distilling still succeeded
                briefing["status"] = "failed"
                briefing["error"] = str(exc)
                job["errors"].append(f"{day.isoformat()} 日报生成失败: {exc}")
            save_job(job)

        job["status"] = "completed_with_errors" if job["errors"] else "completed"
    except Exception as exc:  # noqa: BLE001 - persist an unexpected worker failure
        job["status"] = "failed"
        job["errors"].append(str(exc))
        job["traceback"] = traceback.format_exc()
    finally:
        job["stage"] = "done"
        job["finished_at"] = datetime.now().astimezone().isoformat()
        save_job(job)
    return job


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-id", required=True)
    args = parser.parse_args()
    result = run_import_job(args.job_id)
    return 0 if result["status"] in {"completed", "completed_with_errors"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
