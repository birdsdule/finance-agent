"""Deterministic local-file scanning and persistent import-job management."""

from __future__ import annotations

import json
import os
import secrets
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
from .config import load_kols
from .ingest.youtube_source import IMPORT_EXTS
from .store import Store

ACTIVE_STATUSES = {"queued", "running"}
WORKER_START_TIMEOUT_SECONDS = 60
WORKER_STARTUP_GRACE_SECONDS = 15
WORKER_HEARTBEAT_INTERVAL_SECONDS = 5
WORKER_HEARTBEAT_MAX_AGE_SECONDS = 30


class WorkerLeaseLost(RuntimeError):
    """Raised when a worker no longer owns an active job's fencing token."""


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
    db_path: str | Path | None = None,
) -> list[ImportCandidate]:
    """List supported local files, newest first, and mark database duplicates."""
    folder = Path(directory).expanduser()
    if not folder.is_dir():
        raise NotADirectoryError(str(folder))
    with Store(config.resolve_db_path(db_path)) as store:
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


def _heartbeat_path(job_id: str) -> Path:
    return config.IMPORT_JOB_DIR / f"{job_id}.heartbeat"


def _job_lock_path(job_id: str) -> Path:
    digest = sha256(job_id.encode("utf-8")).hexdigest()[:16]
    return config.IMPORT_JOB_DIR / f".job-{digest}.lock"


@contextmanager
def _exclusive_file_lock(path: Path, timeout_message: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 10
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                owner = int(path.read_text(encoding="ascii").strip())
            except (OSError, ValueError):
                owner = None
            try:
                age = time.time() - path.stat().st_mtime
            except FileNotFoundError:
                continue
            if (owner is not None and _pid_running(owner)) or (
                owner is None and age < 30
            ):
                if time.monotonic() >= deadline:
                    raise TimeoutError(timeout_message)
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


@contextmanager
def _job_lock(job_id: str):
    with _exclusive_file_lock(
        _job_lock_path(job_id),
        "等待导入任务状态锁超时",
    ):
        yield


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


def _save_job_unlocked(job: dict[str, Any]) -> dict[str, Any]:
    job["updated_at"] = _now()
    _atomic_write_json(_job_path(job["id"]), job)
    return job


def save_job(job: dict[str, Any]) -> dict[str, Any]:
    with _job_lock(job["id"]):
        return _save_job_unlocked(job)


def _load_job_unlocked(job_id: str) -> dict[str, Any] | None:
    path = _job_path(job_id)
    if not path.exists():
        return None
    try:
        job = json.loads(path.read_text(encoding="utf-8"))
        return job if isinstance(job, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def load_job(job_id: str) -> dict[str, Any] | None:
    return _load_job_unlocked(job_id)


def claim_worker_job(job_id: str) -> tuple[dict[str, Any], str]:
    """Atomically claim a queued job with a fresh fencing token."""
    with _job_lock(job_id):
        job = _load_job_unlocked(job_id)
        if job is None:
            raise FileNotFoundError(f"import job not found: {job_id}")
        if job.get("status") != "queued":
            raise WorkerLeaseLost(f"import job is no longer queued: {job_id}")
        worker_token = secrets.token_urlsafe(32)
        job["worker_token"] = worker_token
        job["pid"] = os.getpid()
        job["status"] = "running"
        job["stage"] = "ingest"
        job["started_at"] = _now()
        return _save_job_unlocked(job), worker_token


def save_worker_job(
    job: dict[str, Any],
    worker_token: str,
) -> dict[str, Any]:
    """Persist a worker transition only while its active fencing lease is owned."""
    with _job_lock(job["id"]):
        persisted = _load_job_unlocked(job["id"])
        if (
            persisted is None
            or persisted.get("status") not in ACTIVE_STATUSES
            or persisted.get("worker_token") != worker_token
        ):
            raise WorkerLeaseLost(f"worker lease lost for import job {job['id']}")
        return _save_job_unlocked(job)


def write_worker_heartbeat(
    job_id: str,
    worker_token: str,
    *,
    pid: int | None = None,
) -> bool:
    """Atomically publish worker identity and liveness without rewriting the job."""
    heartbeat_pid = pid if pid is not None else os.getpid()
    with _job_lock(job_id):
        job = _load_job_unlocked(job_id)
        if (
            job is None
            or job.get("status") not in ACTIVE_STATUSES
            or job.get("worker_token") != worker_token
            or job.get("pid") != heartbeat_pid
        ):
            return False
        _atomic_write_json(
            _heartbeat_path(job_id),
            {
                "job_id": job_id,
                "worker_token": worker_token,
                "pid": heartbeat_pid,
                "updated_at": _now(),
            },
        )
        return True


def _load_worker_heartbeat(job_id: str) -> dict[str, Any] | None:
    path = _heartbeat_path(job_id)
    if not path.exists():
        return None
    try:
        heartbeat = json.loads(path.read_text(encoding="utf-8"))
        return heartbeat if isinstance(heartbeat, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def clear_worker_heartbeat(
    job_id: str,
    worker_token: str | None = None,
) -> bool:
    """Remove a heartbeat, optionally only when it still belongs to this worker."""
    with _job_lock(job_id):
        job = _load_job_unlocked(job_id)
        if (
            worker_token is not None
            and job is not None
            and job.get("worker_token") != worker_token
        ):
            return False
        heartbeat = _load_worker_heartbeat(job_id)
        if (
            worker_token is not None
            and heartbeat is not None
            and heartbeat.get("worker_token") != worker_token
        ):
            return False
        return _clear_worker_heartbeat_unlocked(job_id)


def _clear_worker_heartbeat_unlocked(job_id: str) -> bool:
    path = _heartbeat_path(job_id)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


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


def _age_seconds(timestamp: Any) -> float | None:
    if not isinstance(timestamp, str):
        return None
    try:
        moment = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - moment.astimezone(timezone.utc)).total_seconds()


def _worker_heartbeat_is_valid(job: dict[str, Any]) -> bool:
    heartbeat = _load_worker_heartbeat(job["id"])
    if heartbeat is None:
        return False
    if not job.get("worker_token") or heartbeat.get("worker_token") != job["worker_token"]:
        return False
    if heartbeat.get("pid") != job.get("pid"):
        return False
    age = _age_seconds(heartbeat.get("updated_at"))
    return age is not None and age <= WORKER_HEARTBEAT_MAX_AGE_SECONDS


def _mark_active_job_failed_unlocked(
    job: dict[str, Any],
    message: str,
) -> dict[str, Any]:
    job["worker_token"] = None
    job["lease_revoked_at"] = _now()
    job["status"] = "failed"
    job["stage"] = "done"
    job["finished_at"] = _now()
    job.setdefault("errors", []).append(message)
    _clear_worker_heartbeat_unlocked(job["id"])
    return _save_job_unlocked(job)


def refresh_job(job: dict[str, Any] | None) -> dict[str, Any] | None:
    """Mark an orphaned active job failed using PID plus tokenized heartbeat."""
    if not job or job.get("status") not in ACTIVE_STATUSES:
        return job
    with _job_lock(job["id"]):
        latest = _load_job_unlocked(job["id"])
        if latest is None or latest.get("status") not in ACTIVE_STATUSES:
            return latest or job
        pid = latest.get("pid")
        if not pid:
            age = _age_seconds(latest.get("created_at") or latest.get("updated_at"))
            if age is not None and age > WORKER_START_TIMEOUT_SECONDS:
                return _mark_active_job_failed_unlocked(
                    latest,
                    "后台导入进程未能启动",
                )
            return latest
        if not _pid_running(pid):
            return _mark_active_job_failed_unlocked(
                latest,
                "后台导入进程意外退出",
            )
        if _worker_heartbeat_is_valid(latest):
            return latest
        age = _age_seconds(latest.get("started_at") or latest.get("created_at"))
        if age is None or age > WORKER_STARTUP_GRACE_SECONDS:
            return _mark_active_job_failed_unlocked(
                latest,
                "后台导入进程心跳缺失、过期或身份不匹配",
            )
        return latest


def _jobs_for(
    kol_id: str,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    if not config.IMPORT_JOB_DIR.exists():
        return []
    db_identity = config.db_path_identity(db_path)
    jobs: list[dict[str, Any]] = []
    for path in config.IMPORT_JOB_DIR.glob("*.json"):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(job, dict) or job.get("kol_id") != kol_id:
            continue
        try:
            job_identity = config.db_path_identity(
                job.get("db_path") or config.DB_PATH
            )
        except (OSError, TypeError, ValueError):
            continue
        if job_identity == db_identity:
            jobs.append(job)
    return sorted(jobs, key=lambda item: item.get("created_at", ""), reverse=True)


def latest_job(
    kol_id: str,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    jobs = [refresh_job(job) for job in _jobs_for(kol_id, db_path)]
    active = next(
        (job for job in jobs if job and job.get("status") in ACTIVE_STATUSES),
        None,
    )
    return active or (jobs[0] if jobs else None)


def active_job(
    kol_id: str,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    for job in _jobs_for(kol_id, db_path):
        refreshed = refresh_job(job)
        if refreshed and refreshed.get("status") in ACTIVE_STATUSES:
            return refreshed
    return None


@contextmanager
def _launch_lock(kol_id: str, db_path: str | Path | None = None):
    identity = config.db_path_identity(db_path)
    digest = sha256(f"{kol_id}\0{identity}".encode("utf-8")).hexdigest()[:16]
    path = config.IMPORT_JOB_DIR / f".launch-{digest}.lock"
    with _exclusive_file_lock(path, "等待其他导入任务启动超时"):
        yield


def start_import_job(
    kol_id: str,
    paths: list[str],
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Start one detached worker; return an existing active job instead of duplicating it."""
    kols = load_kols()
    cfg = kols.get(kol_id)
    if cfg is None:
        raise ValueError(f"KOL 不存在: {kol_id}")
    if cfg.source != "youtube":
        raise ValueError(
            f"KOL '{kol_id}' 的来源 '{cfg.source}' 不支持本地文件导入；目前仅支持 youtube"
        )

    resolved_db_path = config.resolve_db_path(db_path)
    with _launch_lock(kol_id, resolved_db_path):
        if current := active_job(kol_id, resolved_db_path):
            return current
        unique_paths = list(dict.fromkeys(str(Path(p).resolve()) for p in paths))
        if not unique_paths:
            raise ValueError("没有选择可导入的视频")

        job_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        created = _now()
        job: dict[str, Any] = {
            "id": job_id,
            "kol_id": kol_id,
            "db_path": str(resolved_db_path),
            "worker_token": secrets.token_urlsafe(32),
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
