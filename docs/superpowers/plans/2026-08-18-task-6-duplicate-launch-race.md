# Task 6 Duplicate Launch Race Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Guarantee that concurrent manual launch requests create at most one detached YouTube coordinator process and safely hand ownership to the coordinator.

**Architecture:** Keep the stable launch advisory lock separate from the coordinator run lock and add one atomically replaced launch-handoff marker under the automation root. The launcher holds the launch lock through coordinator checks, stale-marker recovery, `Popen`, and marker persistence; the child receives a random token through its environment and conditionally clears the matching marker only after owning the run lock and writing its in-progress marker.

**Tech Stack:** Python 3.11, JSON atomic replace, portable advisory file locks, `subprocess.Popen`, pytest threads/barriers, Ruff.

---

### Task 1: Specify launch marker and concurrency behavior

**Files:**
- Modify: `tests/test_automation_control.py`

- [x] **Step 1: Extend the successful launch test**

After launching, load `.youtube-daily-launch.json` and assert the persisted payload contains exactly the version, random token, child PID, UTC creation timestamp, fixed command identity, and resolved database path. Assert the inherited child environment contains the same token while unrelated environment secrets are absent from the JSON text.

```python
marker = load_launch_marker(settings)
assert marker is not None
assert marker.child_pid == 4321
assert marker.expected_command == (
    "distillation_kol.cli",
    "automate",
    "youtube-daily",
)
assert marker.expected_db == str(selected_db.resolve())
assert calls[0][1]["env"][LAUNCH_TOKEN_ENV] == marker.token
```

- [x] **Step 2: Add the concurrent launch regression test**

Start two worker threads at one barrier, call `launch_youtube_daily_process` with the same settings, and return the current process PID from the fake launcher so the persisted marker is live.

```python
start = threading.Barrier(3)

def call_launch():
    start.wait()
    return control.launch_youtube_daily_process(
        settings,
        launcher=launcher,
        working_directory=tmp_path,
    )

with ThreadPoolExecutor(max_workers=2) as pool:
    futures = [pool.submit(call_launch) for _ in range(2)]
    start.wait()
    results = [future.result() for future in futures]

assert popen_calls == 1
assert sorted(result.launched for result in results) == [False, True]
assert {result.reason for result in results if not result.launched} == {"launch_marker"}
```

- [x] **Step 3: Add stale and dead marker recovery tests**

Persist one ancient marker with `child_pid=os.getpid()` and one fresh marker whose PID is reported dead. In each case assert the marker is replaced and exactly one new launch occurs.

- [x] **Step 4: Strengthen launch failure cleanup**

Seed a stale marker, make `Popen` raise, and assert the stale marker was removed, no replacement marker exists, and `AutomationLaunchError` contains a redacted explicit launch failure.

- [x] **Step 5: Run the focused tests and verify failure**

Run:

```powershell
python -m pytest tests/test_automation_control.py -q
```

Expected: new tests fail because no launch-handoff marker is persisted.

### Task 2: Implement atomic launch-handoff persistence

**Files:**
- Create: `src/distillation_kol/automation/launch_handoff.py`

- [x] **Step 1: Define the marker schema and constants**

```python
LAUNCH_MARKER_VERSION = 1
LAUNCH_MARKER_NAME = ".youtube-daily-launch.json"
LAUNCH_LOCK_NAME = ".youtube-daily-launch.lock"
LAUNCH_TOKEN_ENV = "DKOL_AUTOMATION_LAUNCH_TOKEN"
LAUNCH_STARTUP_GRACE_SECONDS = 30.0

@dataclass(frozen=True, slots=True)
class LaunchMarker:
    token: str
    child_pid: int
    created_at: str
    expected_command: tuple[str, ...]
    expected_db: str
    version: int = LAUNCH_MARKER_VERSION
```

Validate all fields while loading, including a timezone-aware `created_at`, a positive non-boolean PID, a non-empty token, the fixed non-empty command tuple, and non-empty database path.

- [x] **Step 2: Add atomic load/save/remove helpers**

Write JSON to a same-directory uniquely named temporary file, flush and `fsync`, then publish with `os.replace`. Always unlink the temporary file in `finally`.

```python
def save_launch_marker(marker: LaunchMarker, settings: config.AutomationSettings) -> Path:
    path = launch_marker_path(settings)
    _atomic_write_json(path, marker.to_dict())
    return path
```

- [x] **Step 3: Add token-matched child cleanup**

Acquire the stable launch lock, load the current marker, and unlink it only when its token equals the child-provided token.

```python
def clear_matching_launch_marker(
    settings: config.AutomationSettings,
    token: str | None,
) -> bool:
    if not token:
        return False
    with advisory_file_lock(launch_lock_path(settings), "Timed out clearing launch handoff"):
        marker = load_launch_marker(settings)
        if marker is None or marker.token != token:
            return False
        remove_launch_marker(settings)
        return True
```

### Task 3: Make launch serialization span marker handoff

**Files:**
- Modify: `src/distillation_kol/automation/control.py`

- [x] **Step 1: Use the dedicated stable launch lock**

Resolve the database path once and hold `launch_lock_path(resolved)` across every active check, stale-marker decision, process creation, and marker save.

- [x] **Step 2: Discard handoff markers once coordinator ownership is visible**

If a live in-progress run marker exists or the coordinator run lock is held, remove any launch marker while still under the launch lock and return the existing `active_marker` or `coordinator_lock` result.

- [x] **Step 3: Suppress duplicate startup from a valid handoff marker**

Treat a launch marker as active only when its timestamp age is between zero and `LAUNCH_STARTUP_GRACE_SECONDS` and `_pid_running(marker.child_pid)` is true.

```python
if _launch_marker_active(marker, now=datetime.now(timezone.utc)):
    return AutomationLaunch(
        launched=False,
        pid=marker.child_pid,
        argv=argv,
        cwd=cwd,
        log_path=None,
        reason="launch_marker",
    )
remove_launch_marker(resolved)
```

This age check ensures an ancient marker cannot mistake a reused PID for the original child.

- [x] **Step 4: Spawn with a random token and persist before unlock**

Generate `uuid.uuid4().hex`, pass it in a copied environment, call `Popen`, validate the PID, then atomically write the matching `LaunchMarker` before returning.

```python
token = uuid.uuid4().hex
env = os.environ.copy()
env[LAUNCH_TOKEN_ENV] = token
process = launcher(list(argv), env=env, **kwargs)
save_launch_marker(
    LaunchMarker(
        token=token,
        child_pid=pid,
        created_at=datetime.now(timezone.utc).isoformat(),
        expected_command=("distillation_kol.cli", "automate", "youtube-daily"),
        expected_db=str(resolved_db),
    ),
    resolved,
)
```

If `Popen` fails, leave no launch marker. If PID validation or marker persistence fails after process creation, attempt to terminate/wait for that child and raise an explicit redacted `AutomationLaunchError`.

- [x] **Step 5: Run focused control tests**

Run:

```powershell
python -m pytest tests/test_automation_control.py -q
```

Expected: all control tests pass.

### Task 4: Clear the matching marker during coordinator handoff

**Files:**
- Modify: `src/distillation_kol/automation/youtube_daily.py`
- Modify: `tests/test_youtube_daily_automation.py`

- [x] **Step 1: Accept or read the launch token**

Add a keyword-only `launch_token` argument for direct tests and otherwise read `LAUNCH_TOKEN_ENV` from the environment.

```python
launch_token = os.environ.get(LAUNCH_TOKEN_ENV) if launch_token is None else launch_token
```

- [x] **Step 2: Clear only after coordinator ownership is persisted**

After the coordinator run lock is acquired and `save_in_progress_run_record` succeeds, call `clear_matching_launch_marker(resolved, launch_token)`. Also make a best-effort matching clear in the outer finalizer so marker-creation failures cannot leave a handoff marker blocking the next launch.

- [x] **Step 3: Add the child handoff test**

Seed a marker with a known token, replace `_run_locked` with a fake that asserts the launch marker is absent while the current in-progress run marker exists, then return a successful `RunResult`.

- [x] **Step 4: Run coordinator and control tests**

Run:

```powershell
python -m pytest tests/test_automation_control.py tests/test_youtube_daily_automation.py -q
```

Expected: all focused tests pass.

### Task 5: Validate and commit

**Files:**
- Create: `src/distillation_kol/automation/launch_handoff.py`
- Modify: `src/distillation_kol/automation/control.py`
- Modify: `src/distillation_kol/automation/youtube_daily.py`
- Modify: `tests/test_automation_control.py`
- Modify: `tests/test_youtube_daily_automation.py`
- Create: `docs/superpowers/plans/2026-08-18-task-6-duplicate-launch-race.md`

- [x] **Step 1: Run the full test suite**

Run:

```powershell
python -m pytest -q
```

Expected: all tests pass.

- [x] **Step 2: Run Ruff and whitespace checks**

Run:

```powershell
python -m ruff check .
git diff --check
```

Expected: no lint or whitespace errors.

- [x] **Step 3: Review the final diff**

Run:

```powershell
git status --short
git diff --stat
git diff
```

Expected: only the launch handoff implementation, focused tests, and this plan are changed.

- [x] **Step 4: Commit with the exact required trailers**

```text
fix(automation): prevent duplicate manual launches

Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>
Copilot-Session: 134f4e61-b802-4555-b7f6-78af8e2ca659
```
