"""Background worker for a dashboard import-center job."""

from __future__ import annotations

import argparse
import logging
import threading
import traceback
from datetime import date, datetime
from pathlib import Path
from typing import Any

from . import config
from .briefing import build_briefing
from .import_center import (
    WORKER_HEARTBEAT_INTERVAL_SECONDS,
    WorkerLeaseLost,
    claim_worker_job,
    clear_worker_heartbeat,
    load_job,
    save_worker_job,
    write_worker_heartbeat,
)
from .pipeline import distill_report, ingest_days
from .report import write_consult
from .verification import (
    VerificationResult,
    VerificationStatus,
    verification_cache_paths,
    verify_briefing,
)

log = logging.getLogger(__name__)


class _WorkerHeartbeat:
    def __init__(self, job_id: str, worker_token: str) -> None:
        self.job_id = job_id
        self.worker_token = worker_token
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not write_worker_heartbeat(self.job_id, self.worker_token):
            raise WorkerLeaseLost(f"worker lease lost for import job {self.job_id}")
        self._thread = threading.Thread(
            target=self._run,
            name=f"import-heartbeat-{self.job_id}",
            daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(WORKER_HEARTBEAT_INTERVAL_SECONDS):
            try:
                if not write_worker_heartbeat(self.job_id, self.worker_token):
                    self._stop.set()
                    break
            except OSError:
                log.exception("failed to update heartbeat for import job %s", self.job_id)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=WORKER_HEARTBEAT_INTERVAL_SECONDS + 1)
        try:
            clear_worker_heartbeat(self.job_id, self.worker_token)
        except OSError:
            log.exception("failed to clear heartbeat for import job %s", self.job_id)


def _save_briefing(
    kol_id: str,
    day: date,
    db_path: str | Path | None = None,
) -> Path:
    result = build_briefing(kol_id, day, force=True, db_path=db_path)
    when = datetime(day.year, day.month, day.day).astimezone()
    return write_consult(
        f"brief-{config.db_path_hash(db_path)}",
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


def _save_verification(
    kol_id: str,
    day: date,
    db_path: str | Path | None = None,
) -> tuple[VerificationResult, Path]:
    result = verify_briefing(kol_id, day, db_path=db_path, force=True)
    _, markdown_path = verification_cache_paths(kol_id, day, db_path)
    return result, markdown_path


def run_import_job(job_id: str) -> dict[str, Any]:
    job, worker_token = claim_worker_job(job_id)
    db_path = config.resolve_db_path(job.get("db_path"))

    imported_dates: list[date] = []
    heartbeat = _WorkerHeartbeat(job_id, worker_token)
    lease_lost = False
    try:
        heartbeat.start()
        for file_state in job["files"]:
            file_state["status"] = "transcribing"
            save_worker_job(job, worker_token)
            try:
                days = ingest_days(
                    job["kol_id"],
                    files=[file_state["path"]],
                    db_path=db_path,
                )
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
            save_worker_job(job, worker_token)

        unique_dates = sorted(set(imported_dates))
        job["dates"] = [day.isoformat() for day in unique_dates]
        if imported_dates:
            job["stage"] = "distill"
            save_worker_job(job, worker_token)
            try:
                report = distill_report(job["kol_id"], db_path=db_path)
                job["beliefs_added"] = report.inserted
                for error in report.errors:
                    identity = error.url or f"raw item {error.item_id}"
                    job["errors"].append(f"观点蒸馏失败（{identity}）: {error.message}")
            except Exception as exc:  # noqa: BLE001 - preserve imported transcripts
                job["errors"].append(f"观点蒸馏失败: {exc}")
            save_worker_job(job, worker_token)

        for day in unique_dates:
            job["stage"] = "brief"
            briefing = {
                "date": day.isoformat(),
                "status": "running",
                "path": None,
                "error": None,
                "verification_status": "pending",
                "verification_path": None,
                "verification_error": None,
            }
            job["briefings"].append(briefing)
            save_worker_job(job, worker_token)
            try:
                briefing["path"] = str(
                    _save_briefing(job["kol_id"], day, db_path=db_path)
                )
                briefing["status"] = "completed"
            except Exception as exc:  # noqa: BLE001 - importing/distilling still succeeded
                briefing["status"] = "failed"
                briefing["verification_status"] = "skipped"
                briefing["error"] = str(exc)
                job["errors"].append(f"{day.isoformat()} 日报生成失败: {exc}")
            save_worker_job(job, worker_token)
            if briefing["status"] != "completed":
                continue

            job["stage"] = "verify"
            briefing["verification_status"] = "running"
            save_worker_job(job, worker_token)
            try:
                verification, verification_path = _save_verification(
                    job["kol_id"],
                    day,
                    db_path=db_path,
                )
                briefing["verification_status"] = verification.status.value
                briefing["verification_path"] = str(verification_path)
                if verification.status is not VerificationStatus.COMPLETED:
                    detail = "; ".join(issue.message for issue in verification.errors)
                    detail = detail or verification.status.value
                    briefing["verification_error"] = detail
                    job["errors"].append(
                        f"{day.isoformat()} 日报交叉验证未完整完成: {detail}"
                    )
            except Exception as exc:  # noqa: BLE001 - base briefing remains available
                briefing["verification_status"] = VerificationStatus.FAILED.value
                briefing["verification_error"] = str(exc)
                job["errors"].append(f"{day.isoformat()} 日报交叉验证失败: {exc}")
            save_worker_job(job, worker_token)

        all_files_failed = bool(job["files"]) and all(
            file_state["status"] == "failed" for file_state in job["files"]
        )
        if all_files_failed:
            job["status"] = "failed"
        else:
            job["status"] = "completed_with_errors" if job["errors"] else "completed"
    except WorkerLeaseLost:
        lease_lost = True
    except Exception as exc:  # noqa: BLE001 - persist an unexpected worker failure
        job["status"] = "failed"
        job["errors"].append(str(exc))
        job["traceback"] = traceback.format_exc()
    finally:
        try:
            if not lease_lost:
                job["stage"] = "done"
                job["finished_at"] = datetime.now().astimezone().isoformat()
                try:
                    save_worker_job(job, worker_token)
                except WorkerLeaseLost:
                    lease_lost = True
        finally:
            heartbeat.stop()
    return (load_job(job_id) or job) if lease_lost else job


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-id", required=True)
    args = parser.parse_args()
    result = run_import_job(args.job_id)
    return 0 if result["status"] in {"completed", "completed_with_errors"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
