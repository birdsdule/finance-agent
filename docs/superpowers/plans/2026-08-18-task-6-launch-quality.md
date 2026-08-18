# Task 6 Launch Quality Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make coordinator locking authoritative, prevent failed launch cleanup from leaking an untracked child, and restore positional compatibility for in-progress run records.

**Architecture:** Centralize coordinator-lock inspection in the automation control layer so launch and status use the same lock-first reconciliation rule. Extend launch handoff persistence with process creation identity and an emergency cleanup marker, while retaining an in-memory quarantine as the final fail-safe. Keep the public state dataclass wire format stable and move its added PID field after the pre-existing positional fields.

**Tech Stack:** Python 3.11, dataclasses, ctypes Win32 process APIs, advisory file locks, atomic JSON files, pytest, Ruff.

---

### Task 1: Restore public dataclass compatibility

**Files:**
- Modify: `src/distillation_kol/automation/state.py:248-285`
- Test: `tests/test_automation_state.py`

- [ ] **Step 1: Write the failing positional compatibility test**

Construct `InProgressRunRecord("run-1", started_at, playlist_url, "in_progress", 1)` and assert that `status`, `version`, and default `pid` retain their historical meanings.

- [ ] **Step 2: Run the focused test**

Run: `python -m pytest tests/test_automation_state.py -q`

Expected: the positional values currently bind to `pid` and `status`, so the new test fails.

- [ ] **Step 3: Restore the historical field order**

Order fields as `run_id`, `started_at`, `playlist_url`, `status`, `version`, then append `pid`. Keep keyword-based serialization/deserialization unchanged.

- [ ] **Step 4: Re-run the focused test**

Run: `python -m pytest tests/test_automation_state.py -q`

Expected: PASS.

### Task 2: Make coordinator locking authoritative

**Files:**
- Modify: `src/distillation_kol/automation/control.py:80-225`
- Test: `tests/test_automation_control.py`

- [ ] **Step 1: Add failing lock-authority tests**

Cover status and launch behavior for: a held coordinator lock with no marker, a free coordinator lock with a live/reused marker PID, and removal of all stale in-progress markers.

- [ ] **Step 2: Run the focused control tests**

Run: `python -m pytest tests/test_automation_control.py -q`

Expected: the free-lock/live-PID case blocks incorrectly and status trusts the marker PID.

- [ ] **Step 3: Implement lock-first inspection and reconciliation**

Attempt the `.youtube-daily.lock` advisory lock with zero timeout before trusting any in-progress record. On contention, report active and load marker details only for diagnostics. While holding a free lock, remove every persisted in-progress marker and report inactive. Preserve the separate launch marker grace check after coordinator reconciliation.

- [ ] **Step 4: Re-run the focused control tests**

Run: `python -m pytest tests/test_automation_control.py -q`

Expected: PASS.

### Task 3: Add robust process identity and Windows liveness

**Files:**
- Modify: `src/distillation_kol/automation/control.py:360-440`
- Modify: `src/distillation_kol/automation/launch_handoff.py:20-100`
- Test: `tests/test_automation_control.py`
- Test: `tests/test_launch_handoff.py`

- [ ] **Step 1: Add failing process tests**

On Windows, retain a completed child process handle and assert `_pid_running` is false. Add a launch-marker test whose PID is live but whose saved creation identity differs from the current process identity.

- [ ] **Step 2: Run the focused tests**

Run: `python -m pytest tests/test_automation_control.py tests/test_launch_handoff.py -q`

Expected: Windows liveness reports an exited process as active and identity mismatch is not detected.

- [ ] **Step 3: Implement process identity**

Use `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)`, `GetExitCodeProcess`, and `CloseHandle` for Windows liveness. Use `GetProcessTimes` creation FILETIME as the Windows identity and `/proc/<pid>/stat` start time on Linux. Persist the optional child creation identity in launch markers and require an identity match when both saved and current identities are available.

- [ ] **Step 4: Re-run focused tests**

Run: `python -m pytest tests/test_automation_control.py tests/test_launch_handoff.py -q`

Expected: PASS.

### Task 4: Block launches after unconfirmed child cleanup

**Files:**
- Modify: `src/distillation_kol/automation/launch_handoff.py`
- Modify: `src/distillation_kol/automation/control.py`
- Modify: `src/distillation_kol/automation/__init__.py`
- Test: `tests/test_automation_control.py`
- Test: `tests/test_launch_handoff.py`

- [ ] **Step 1: Add failing cleanup tests**

Use an exact fake process whose terminate, wait, and kill operations fail. Assert a `LaunchCleanupError`, an emergency JSON marker containing PID, creation identity, token, `cleanup_failed`, and timestamp, blocking of a subsequent launch while that exact identity is active, and automatic clearing after it exits. Also cover emergency persistence failure causing module quarantine and same-process blocking.

- [ ] **Step 2: Run focused cleanup tests**

Run: `python -m pytest tests/test_automation_control.py tests/test_launch_handoff.py -q`

Expected: cleanup failures are silently swallowed and the next launch is not blocked.

- [ ] **Step 3: Implement durable cleanup blocking**

Make `_stop_unhanded_process` confirm exit after terminate and kill, using only the exact process/PID and an exact Windows handle fallback. On unconfirmed exit, atomically save the emergency marker under the automation root, falling back to a root-specific directory beneath the user temporary directory with restrictive permissions. Reconcile this marker before every spawn by comparing PID plus creation identity. If persistence fails, retain the process in a module-level quarantine and raise a critical `LaunchCleanupError`.

- [ ] **Step 4: Re-run focused cleanup tests**

Run: `python -m pytest tests/test_automation_control.py tests/test_launch_handoff.py -q`

Expected: PASS.

### Task 5: Validate and commit

**Files:**
- Modify: all files above

- [ ] **Step 1: Run all tests**

Run: `python -m pytest -q`

Expected: PASS.

- [ ] **Step 2: Run Ruff**

Run: `python -m ruff check .`

Expected: PASS.

- [ ] **Step 3: Review the final diff**

Run: `git diff --check && git diff --stat && git status --short`

Expected: no whitespace errors and only Task 6 files plus this plan are changed.

- [ ] **Step 4: Commit**

Commit with:

```text
fix(automation): close Task 6 launch safety gaps

Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>
```
