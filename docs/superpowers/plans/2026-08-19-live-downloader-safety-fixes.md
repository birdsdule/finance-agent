# Live Downloader Safety Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** Safely recognize anonymous Edge MP4 downloads, prevent redirected YouTube videos from being downloaded, and provide an explicit recovery command for a known complete anonymous file.

**Architecture:** Keep all file trust decisions in `automation/downloader.py`: strict UUID/path/regular-file checks and ISO BMFF signature validation feed the existing stable-file poller and atomic finalizer. Reuse the playlist URL parser for page identity checks, and expose one operator-directed recovery function through the existing `automate` CLI.

**Tech Stack:** Python 3.11, Playwright sync API, pathlib/stat, argparse, pytest, Ruff.

---

### Task 1: Accept one safe anonymous Edge MP4

**Files:**
- Modify: `src/distillation_kol/automation/downloader.py`
- Test: `tests/test_automation_downloader.py`

- [x] **Step 1: Write failing anonymous-candidate tests**

Add real ISO BMFF fixtures beginning with `b"\x00\x00\x00\x18ftypmp42"` and cover a stable bare UUID, an undersized file, a `.crdownload` companion, arbitrary bytes, a symlink, unrelated extensionless files, and two stable qualifying UUID MP4s.

- [x] **Step 2: Run the focused polling tests**

Run: `python -m pytest tests/test_automation_downloader.py -k "anonymous or polling" -q`

Expected: the valid UUID times out because only expected `.mp4` names are currently considered.

- [x] **Step 3: Implement strict anonymous MP4 validation**

Add a canonical bare-UUID matcher and a helper that verifies the candidate is a direct child of the configured directory, is not a symlink, is a regular file, exceeds `minimum_file_size`, has no `.crdownload`, and contains a valid `ftyp` box with an MP4-compatible brand in the first 32 bytes.

- [x] **Step 4: Integrate with stable polling**

Track valid anonymous candidates separately from expected filenames. Return one candidate as soon as its configured stability interval elapses, mark it trusted for suffix-free finalization, raise retryable `download_ambiguous` immediately for multiple stable anonymous MP4s, and ignore invalid/unrelated UUID files.

- [x] **Step 5: Re-run focused downloader tests**

Run: `python -m pytest tests/test_automation_downloader.py -k "anonymous or polling or downloader_navigates" -q`

Expected: PASS, including immediate completion after the stability interval.

### Task 2: Guard requested YouTube identity

**Files:**
- Modify: `src/distillation_kol/automation/downloader.py`
- Test: `tests/test_automation_downloader.py`

- [x] **Step 1: Write failing redirect tests**

Add page fakes for a navigation redirect to a different `v` value, a same-ID URL with harmless extra query parameters, and a late SPA redirect after the extension button becomes available but before the format link is clicked.

- [x] **Step 2: Run the focused identity tests**

Run: `python -m pytest tests/test_automation_downloader.py -k "video_id" -q`

Expected: mismatches currently proceed to the extension and format clicks.

- [x] **Step 3: Implement retryable identity checks**

Reuse `parse_youtube_video_id(page.url)` and raise `DownloaderRetryableError("video_id_mismatch", ...)` unless it exactly equals the requested ID. Call the guard immediately after `page.goto`, before clicking the extension button, and again immediately before the format link click.

- [x] **Step 4: Re-run focused identity tests**

Run: `python -m pytest tests/test_automation_downloader.py -k "video_id or downloader_navigates" -q`

Expected: mismatches never click a format/download, while the same ID with extra parameters succeeds.

### Task 3: Add explicit recovery command

**Files:**
- Modify: `src/distillation_kol/automation/downloader.py`
- Modify: `src/distillation_kol/automation/__init__.py`
- Modify: `src/distillation_kol/cli.py`
- Modify: `docs/superpowers/specs/2026-08-18-youtube-daily-automation-design.md`
- Test: `tests/test_automation_downloader.py`
- Test: `tests/test_automation_cli.py`

- [x] **Step 1: Write failing recovery tests**

Test `recover_anonymous_download(path, video_id, title, download_dir=...)` with a valid complete UUID MP4 and invalid signature/small/outside-directory/symlink inputs. Add a CLI test for `dkol automate recover-download --path PATH --video-id ID --title TITLE`.

- [x] **Step 2: Run focused recovery tests**

Run: `python -m pytest tests/test_automation_downloader.py tests/test_automation_cli.py -k "recover" -q`

Expected: the function and subcommand do not exist.

- [x] **Step 3: Implement and expose recovery**

Require explicit source path, video ID, and title. Validate the same anonymous path/signature/size policy used by polling, then call the existing atomic finalizer with `trusted_mp4=True`; never scan or guess a candidate.

- [x] **Step 4: Document and verify recovery**

Document the explicit command and its no-guessing safety contract, then run:

`python -m pytest tests/test_automation_downloader.py tests/test_automation_cli.py -k "recover" -q`

Expected: PASS.

### Task 4: Validate and commit

**Files:**
- Review all files modified above.

- [x] **Step 1: Run focused tests**

Run: `python -m pytest tests/test_automation_downloader.py tests/test_automation_cli.py -q`

Expected: PASS.

- [x] **Step 2: Run the full suite and lint**

Run: `python -m pytest -q`

Run: `python -m ruff check src tests`

Expected: both PASS.

- [x] **Step 3: Review the diff**

Run: `git diff --check` and `git status --short`.

Expected: no whitespace errors and only intended source, test, and documentation files.

- [x] **Step 4: Commit**

Commit with:

```text
fix(automation): harden live Edge downloads

Accept only signature-verified anonymous Edge MP4s, reject redirected video identities before download, and add explicit safe recovery for known completed files.

Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>
```

