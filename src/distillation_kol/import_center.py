"""Deterministic local-file scanning and persistent import-job management."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any

from . import config
from .ingest.youtube_source import IMPORT_EXTS
from .store import Store

ACTIVE_STATUSES = {"queued", "running"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class ImportCandidate:
    path: str
    name: str
    size: int
    modified_at: str
    imported: bool


def manual_url(kol_id: str, path: Path) -> str:
    """Return the same identity used by YouTubeSource._item_from_file."""
    return f"manual://{kol_id}/{path.name}"


def scan_import_folder(
    kol_id: str,
    directory: str | Path,
    *,
    db_path: Path | None = None,
) -> list[ImportCandidate]:
    """List supported local files, newest first, and mark database duplicates."""
    folder = Path(directory).expanduser()
    if not folder.is_dir():
        raise NotADirectoryError(str(folder))
    with Store(db_path or config.DB_PATH) as store:
        known = store.existing_urls(kol_id)
    candidates: list[ImportCandidate] = []
    for path in folder.iterdir():
        if not path.is_file() or path.suffix.lower() not in IMPORT_EXTS:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        candidates.append(
            ImportCandidate(
                path=str(path.resolve()),
                name=path.name,
                size=stat.st_size,
                modified_at=datetime.fromtimestamp(
                    stat.st_mtime, timezone.utc
                ).isoformat(),
                imported=manual_url(kol_id, path) in known,
            )
        )
    return sorted(
        candidates,
        key=lambda item: (
            -datetime.fromisoformat(item.modified_at).timestamp(),
            item.name.casefold(),
            item.name,
        ),
    )


def load_import_directory() -> Path:
    """Load the dashboard's chosen folder, falling back to config.IMPORT_DIR."""
    path = config.IMPORT_SETTINGS_FILE
    if not path.exists():
        return Path(config.IMPORT_DIR)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        value = data.get("directory") if isinstance(data, dict) else None
        return Path(value) if value else Path(config.IMPORT_DIR)
    except (OSError, json.JSONDecodeError, TypeError):
        return Path(config.IMPORT_DIR)


def save_import_directory(directory: str | Path) -> Path:
    """Persist the selected folder under data/ using an atomic replace."""
    folder = Path(directory).expanduser()
    _atomic_write_json(
        config.IMPORT_SETTINGS_FILE,
        {"directory": str(folder), "updated_at": _now()},
    )
    return folder


def _job_path(job_id: str) -> Path:
    return config.IMPORT_JOB_DIR / f"{job_id}.json"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def save_job(job: dict[str, Any]) -> dict[str, Any]:
    job["updated_at"] = _now()
    _atomic_write_json(_job_path(job["id"]), job)
    return job


def load_job(job_id: str) -> dict[str, Any] | None:
    path = _job_path(job_id)
    if not path.exists():
        return None
    try:
        job = json.loads(path.read_text(encoding="utf-8"))
        return job if isinstance(job, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _pid_running(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        open_process.restype = wintypes.HANDLE
        get_exit_code = kernel32.GetExitCodeProcess
        get_exit_code.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        get_exit_code.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = (wintypes.HANDLE,)
        close_handle.restype = wintypes.BOOL

        handle = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD()
            return bool(get_exit_code(handle, ctypes.byref(exit_code))) and exit_code.value == 259
        finally:
            close_handle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def refresh_job(job: dict[str, Any] | None) -> dict[str, Any] | None:
    """Mark an orphaned active job failed if its worker process disappeared."""
    if not job or job.get("status") not in ACTIVE_STATUSES:
        return job
    if job.get("status") == "queued" and not job.get("pid"):
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(job["updated_at"])
        except (KeyError, TypeError, ValueError):
            age = None
        if age is not None and age.total_seconds() > 60:
            job["status"] = "failed"
            job["stage"] = "done"
            job["finished_at"] = _now()
            job.setdefault("errors", []).append("后台导入进程未能启动")
            save_job(job)
        return job
    if job.get("pid") and not _pid_running(job["pid"]):
        job["status"] = "failed"
        job["stage"] = "done"
        job["finished_at"] = _now()
        job.setdefault("errors", []).append("后台导入进程意外退出")
        save_job(job)
    return job


def _jobs_for(kol_id: str) -> list[dict[str, Any]]:
    if not config.IMPORT_JOB_DIR.exists():
        return []
    jobs: list[dict[str, Any]] = []
    for path in config.IMPORT_JOB_DIR.glob("*.json"):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(job, dict) and job.get("kol_id") == kol_id:
            jobs.append(job)
    return sorted(jobs, key=lambda item: item.get("created_at", ""), reverse=True)


def latest_job(kol_id: str) -> dict[str, Any] | None:
    jobs = [refresh_job(job) for job in _jobs_for(kol_id)]
    active = next(
        (job for job in jobs if job and job.get("status") in ACTIVE_STATUSES),
        None,
    )
    return active or (jobs[0] if jobs else None)


def active_job(kol_id: str) -> dict[str, Any] | None:
    for job in _jobs_for(kol_id):
        refreshed = refresh_job(job)
        if refreshed and refreshed.get("status") in ACTIVE_STATUSES:
            return refreshed
    return None


@contextmanager
def _launch_lock(kol_id: str):
    config.IMPORT_JOB_DIR.mkdir(parents=True, exist_ok=True)
    digest = sha256(kol_id.encode("utf-8")).hexdigest()[:16]
    path = config.IMPORT_JOB_DIR / f".launch-{digest}.lock"
    deadline = time.monotonic() + 10
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                owner = int(path.read_text(encoding="ascii").strip())
            except (OSError, ValueError):
                owner = None
            try:
                age = time.time() - path.stat().st_mtime
            except FileNotFoundError:
                continue
            if age < 30 and (owner is None or _pid_running(owner)):
                if time.monotonic() >= deadline:
                    raise TimeoutError("等待其他导入任务启动超时")
                time.sleep(0.05)
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            continue
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
        finally:
            os.close(fd)
        break
    try:
        yield
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def start_import_job(kol_id: str, paths: list[str]) -> dict[str, Any]:
    """Start one detached worker; return an existing active job instead of duplicating it."""
    with _launch_lock(kol_id):
        if current := active_job(kol_id):
            return current
        unique_paths = list(dict.fromkeys(str(Path(p).resolve()) for p in paths))
        if not unique_paths:
            raise ValueError("没有选择可导入的视频")

        job_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        created = _now()
        job: dict[str, Any] = {
            "id": job_id,
            "kol_id": kol_id,
            "status": "queued",
            "stage": "ingest",
            "created_at": created,
            "updated_at": created,
            "started_at": None,
            "finished_at": None,
            "pid": None,
            "files": [
                {
                    "path": path,
                    "name": Path(path).name,
                    "status": "pending",
                    "date": None,
                    "error": None,
                }
                for path in unique_paths
            ],
            "dates": [],
            "beliefs_added": 0,
            "briefings": [],
            "errors": [],
        }
        save_job(job)

        log_path = config.IMPORT_JOB_DIR / f"{job_id}.log"
        log_handle = log_path.open("a", encoding="utf-8")
        kwargs: dict[str, Any] = {
            "cwd": str(config.ROOT),
            "stdout": log_handle,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            )
        else:
            kwargs["start_new_session"] = True
        try:
            subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "distillation_kol.import_worker",
                    "--job-id",
                    job_id,
                ],
                **kwargs,
            )
        except Exception as exc:
            job["status"] = "failed"
            job["stage"] = "done"
            job["finished_at"] = _now()
            job["errors"].append(f"无法启动后台导入进程: {exc}")
            save_job(job)
            raise
        finally:
            log_handle.close()
        return load_job(job_id) or job
