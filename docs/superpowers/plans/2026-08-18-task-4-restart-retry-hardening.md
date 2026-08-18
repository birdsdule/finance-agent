# Task 4 Restart and Retry Hardening Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Recover orphaned import jobs safely and retry persisted import failures without depending on playlist discovery.

**Architecture:** Refresh every path-matched persisted import job before interpreting its status, then synchronize terminal jobs into automation state. Derive retryable import paths directly from persisted `VideoRecord` state and process them before browser discovery, while retaining the existing single-job batching and active-job deferral rules.

**Tech Stack:** Python 3.11, pytest, Ruff, JSON-backed automation/import state.

---

### Task 1: Specify restart recovery behavior

**Files:**
- Modify: `tests/test_youtube_daily_automation.py`

- [x] **Step 1: Extend the import fake with refresh behavior**

Add a `refresh_job` method and patch `daily.refresh_job` in `_install_fakes`:

```python
def refresh_job(self, job):
    return job
```

- [x] **Step 2: Add a failing dead-worker recovery test**

Seed a downloaded record, return a path-matched persisted `running` job, make the fake refresh transition it to `failed`, and assert the coordinator synchronizes that failure and starts exactly one replacement job in the same run.

- [x] **Step 3: Run the focused test and verify failure**

Run:

```powershell
python -m pytest tests/test_youtube_daily_automation.py -k "dead or refresh" -q
```

Expected: the test fails because path-matched jobs are currently treated as active without calling `refresh_job`.

### Task 2: Specify playlist-independent import retry

**Files:**
- Modify: `tests/test_youtube_daily_automation.py`

- [x] **Step 1: Add a retry test for a video absent from discovery**

Persist a `VideoRecord` with an existing downloaded file, `final_status=FAILED`, `retryable=True`, and a consumed failed `import_job_id`. Make browser construction fail if attempted and assert one import job starts with the existing path.

- [x] **Step 2: Add active and nonretryable boundary tests**

Verify a refreshed active matching job attaches/defers without launching another job, and verify failed records with `retryable=False` or `FORMAT_UNAVAILABLE` never launch an import retry.

- [x] **Step 3: Run the focused tests and verify failure**

Run:

```powershell
python -m pytest tests/test_youtube_daily_automation.py -k "pending_import_retry or dead" -q
```

Expected: retry tests fail because the coordinator currently enters playlist discovery and excludes records retaining consumed failed job IDs.

### Task 3: Implement refreshed recovery and explicit retry batching

**Files:**
- Modify: `src/distillation_kol/automation/youtube_daily.py`

- [x] **Step 1: Refresh path-matched jobs**

Import `refresh_job`, refresh every result from `find_jobs_for_paths`, and only then classify it as active or terminal:

```python
jobs = [
    refreshed
    for job in find_jobs_for_paths(
        settings.kol_id,
        [path for _, path in pending],
        db_path=db_path,
    )
    if (refreshed := refresh_job(job)) is not None
]
```

- [x] **Step 2: Derive pending import retries from state**

Add a helper that returns existing resolved paths only for records whose download completed, import failed retryably, and whose prior import job is absent or already consumed:

```python
def _pending_import_retries(state: AutomationState) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str, str]] = []
    for video_id, record in state.videos.items():
        if (
            record.download_status != VideoStatus.DOWNLOADED
            or record.final_status != VideoStatus.FAILED
            or not record.retryable
            or not record.download_path
            or (
                record.import_job_id is not None
                and record.import_job_id not in record.consumed_import_job_ids
            )
        ):
            continue
        path = Path(record.download_path)
        if path.is_file():
            candidates.append((record.first_seen_at, video_id, str(path.resolve())))
    candidates.sort()
    return [(video_id, path) for _, video_id, path in candidates]
```

- [x] **Step 3: Process state retries before browser discovery**

At the start of `_run_locked`, after import synchronization, merge pending retry paths with other persisted downloaded paths and pass them through `_start_or_defer_import`. Return the resulting terminal/started/deferred outcome without creating a browser.

- [x] **Step 4: Continue after a recovered terminal failure**

After `_attach_persisted_import_jobs` synchronizes refreshed jobs, rebuild pending work from both ordinary downloads and retryable failed imports. Start a replacement job in the same run when no active job remains.

- [x] **Step 5: Run focused tests**

Run:

```powershell
python -m pytest tests/test_youtube_daily_automation.py tests/test_import_center.py -q
```

Expected: all focused tests pass.

### Task 4: Validate and commit

**Files:**
- Modify: `src/distillation_kol/automation/youtube_daily.py`
- Modify: `tests/test_youtube_daily_automation.py`
- Create: `docs/superpowers/plans/2026-08-18-task-4-restart-retry-hardening.md`

- [x] **Step 1: Run the full test suite**

Run:

```powershell
python -m pytest -q
```

Expected: all tests pass.

- [x] **Step 2: Run Ruff**

Run:

```powershell
python -m ruff check .
```

Expected: no lint errors.

- [x] **Step 3: Review the final diff**

Run:

```powershell
git diff --check
git status --short
```

Expected: only the coordinator, focused tests, and this plan are changed, with no whitespace errors.

- [x] **Step 4: Commit with the required trailers**

```text
fix(automation): finalize Task 4 restart retries

Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>
Copilot-Session: 134f4e61-b802-4555-b7f6-78af8e2ca659
```
