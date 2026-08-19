"""Playwright-driven Microsoft Edge downloads using its dedicated installed profile."""

from __future__ import annotations

import json
import os
import re
import stat
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
from uuid import uuid4

from .. import config
from . import PlaylistVideo
from .playlist import parse_youtube_video_id
from .redaction import redact_credentials

YTDL_BUTTON_SELECTOR = "#ytdl_btn"
ITAG_18_SELECTOR = "#ytdl_link_18"
ITAG_22_SELECTOR = "#ytdl_link_22"
YOUTUBE_BOT_GATE_TEXT = "Sign in to confirm you’re not a bot"
DEFAULT_MINIMUM_DOWNLOAD_BYTES = 1024 * 1024
DEFAULT_DIAGNOSTIC_TEXT_CHARS = 16_384
DOWNLOAD_POLL_INTERVAL_SECONDS = 1.0
_MAX_FINALIZE_COLLISIONS = 10_000
_EDGE_PROFILE_DIRECTORY = "Default"
_EDGE_EXECUTABLE_NAME = "msedge.exe"

_EXTENSION_VERSION_PATTERN = re.compile(
    r"(?P<version>\d+(?:\.\d+){0,3})(?:_(?P<revision>\d+))?"
)
_WINDOWS_INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_EXTENSION_BACKGROUND_PUNCTUATION = re.compile(
    r"[`~!@#$%^&*()_|+\-=?;:'\",<>{}\[\]\\/]"
)
_CHROME_UNIQUIFY_SUFFIX = re.compile(r" \(([1-9]\d*)\)$")
_ANONYMOUS_DOWNLOAD_NAME = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_MP4_COMPATIBLE_BRANDS = frozenset(
    {
        b"avc1",
        b"dash",
        b"isom",
        b"M4A ",
        b"M4V ",
        b"mp41",
        b"mp42",
    }
)
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}
_SENSITIVE_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b(api[_-]?key|sig|signature|token)"
    r"\s*[:=]\s*[^,\s;&]+"
)
_COOKIE_PATTERN = re.compile(
    r"(?im)\b(?P<name>set-cookie|cookie)(?P<separator>\s*[:=]\s*)[^\r\n]*"
)
_BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_URL_PATTERN = re.compile(r"https?://[^\s<>'\"]+")


class DownloaderErrorCategory(StrEnum):
    RETRYABLE = "retryable"
    CONFIGURATION = "configuration"


class DownloaderError(RuntimeError):
    """A categorized failure from browser setup or a video download."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        category: DownloaderErrorCategory,
    ) -> None:
        self.code = code
        self.category = category
        self.retryable = category == DownloaderErrorCategory.RETRYABLE
        super().__init__(message)


class DownloaderConfigError(DownloaderError):
    """A local installation or setting requires user action."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(
            code,
            message,
            category=DownloaderErrorCategory.CONFIGURATION,
        )


class DownloaderRetryableError(DownloaderError):
    """A transient page or download failure may succeed on a later run."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(
            code,
            message,
            category=DownloaderErrorCategory.RETRYABLE,
        )


@dataclass(frozen=True, slots=True)
class ExtensionInstallation:
    path: Path
    version: str
    manifest: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class FileSnapshot:
    size: int
    modified_ns: int


@dataclass(frozen=True, slots=True)
class CompletedDownload:
    path: Path
    trusted_mp4: bool


@dataclass(frozen=True, slots=True)
class DownloadDiagnostic:
    screenshot_path: Path | None
    text_path: Path


def locate_edge_extension(
    extension_id: str,
    *,
    profile_dir: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    extension_root: str | Path | None = None,
) -> ExtensionInstallation:
    """Locate the highest installed extension version in the dedicated Edge profile."""
    del environ  # Retained for callers of the previous public signature.
    if extension_root is None:
        if profile_dir is None:
            raise DownloaderConfigError(
                "extension_not_installed",
                "A dedicated Edge profile is required to locate the Video downloader "
                "extension. Run `dkol automate setup-browser` to install it.",
            )
        root = (
            Path(profile_dir)
            / _EDGE_PROFILE_DIRECTORY
            / "Extensions"
            / extension_id
        )
    else:
        root = Path(extension_root)
    if root.name.lower() != extension_id.lower() and (root / extension_id).is_dir():
        root = root / extension_id
    if not root.exists():
        raise DownloaderConfigError(
            "extension_not_installed",
            "The Video downloader extension is not installed in the dedicated Edge "
            f"profile. Expected {root}. Run `dkol automate setup-browser`, install "
            f"extension {extension_id} from Edge Add-ons, and close Edge before retrying.",
        )
    if root.name.lower() != extension_id.lower():
        raise DownloaderConfigError(
            "extension_incompatible",
            "The configured Video downloader extension path is not under its expected "
            f"ID directory {extension_id!r}: {root}",
        )
    if not root.is_dir():
        raise DownloaderConfigError(
            "extension_not_installed",
            "The Video downloader extension is not installed in the dedicated Edge "
            f"profile. Expected {root}. Run `dkol automate setup-browser`, install "
            f"extension {extension_id} from Edge Add-ons, and close Edge before retrying.",
        )

    version_directories: list[tuple[tuple[int, ...], Path]] = []
    try:
        children = list(root.iterdir())
    except OSError as exc:
        raise DownloaderConfigError(
            "extension_unreadable",
            f"Cannot inspect the Video downloader extension directory {root}: {exc}",
        ) from exc
    for child in children:
        if not child.is_dir():
            continue
        version_key = _extension_directory_version_key(child.name)
        if version_key is not None:
            version_directories.append((version_key, child))
    if not version_directories:
        raise DownloaderConfigError(
            "extension_not_installed",
            "No installed version directory was found for the Video downloader extension "
            f"under {root}. Run `dkol automate setup-browser` and install extension "
            f"{extension_id} from Edge Add-ons.",
        )

    _, selected = max(version_directories, key=lambda item: item[0])
    manifest = _read_extension_manifest(selected)
    version = manifest.get("version")
    if not isinstance(version, str) or not version.strip():
        raise DownloaderConfigError(
            "extension_incompatible",
            f"The extension manifest at {selected} has no valid version.",
        )
    expected_prefix = f"{version}_"
    if selected.name != version and not selected.name.startswith(expected_prefix):
        raise DownloaderConfigError(
            "extension_incompatible",
            "The extension manifest version does not match its installed version directory: "
            f"manifest {version!r}, directory {selected.name!r}.",
        )
    _validate_extension_manifest(selected, manifest)
    return ExtensionInstallation(
        path=selected,
        version=version,
        manifest=manifest,
    )


def locate_microsoft_edge(
    *,
    environ: Mapping[str, str] | None = None,
    app_paths_reader: Callable[[], Iterable[str | Path]] | None = None,
) -> Path:
    """Locate and validate the system Microsoft Edge executable."""
    environment = os.environ if environ is None else environ
    candidates: list[Path] = []
    for variable in ("PROGRAMFILES(X86)", "PROGRAMFILES"):
        root = _environment_path(environment, variable)
        if root is not None:
            candidates.append(root / "Microsoft" / "Edge" / "Application" / _EDGE_EXECUTABLE_NAME)
    reader = _read_edge_app_paths if app_paths_reader is None else app_paths_reader
    try:
        candidates.extend(Path(path) for path in reader())
    except Exception:
        pass

    seen: set[str] = set()
    checked: list[str] = []
    for candidate in candidates:
        try:
            resolved = candidate.expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        identity = os.path.normcase(str(resolved))
        if identity in seen:
            continue
        seen.add(identity)
        checked.append(str(resolved))
        if _is_valid_edge_executable(resolved):
            return resolved
    searched = ", ".join(checked) or "standard Program Files and App Paths locations"
    raise DownloaderConfigError(
        "edge_not_installed",
        "Microsoft Edge could not be located. Install the system Microsoft Edge browser "
        f"and verify msedge.exe is registered. Checked: {searched}.",
    )


def _is_valid_edge_executable(path: Path) -> bool:
    return path.name.casefold() == _EDGE_EXECUTABLE_NAME and path.is_file()


def sanitize_windows_title(title: str, *, max_length: int = 100) -> str:
    """Return a safe Windows filename component while preserving readable Unicode."""
    if max_length <= 0:
        raise ValueError("maximum title length must be positive")
    sanitized = _WINDOWS_INVALID_CHARS.sub("", title)
    sanitized = re.sub(r"\s+", " ", sanitized).strip(" .")
    sanitized = sanitized[:max_length].rstrip(" .")
    if not sanitized:
        sanitized = "video"
    if sanitized.upper() in _WINDOWS_RESERVED_NAMES:
        sanitized = f"_{sanitized}"
    return sanitized


def extension_download_filename(raw_title: str) -> str:
    """Reproduce the installed v0.9.1 extension's Windows filename pipeline."""
    title = raw_title.strip()
    title = re.sub(r"\s*-\s*YouTube$", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\.+$", "", title)
    title = re.sub(r'[\\/:"*?<>|]', "", title)
    title = title.replace("#", "").replace("&", "_")
    filename = f"{title}.mp4"
    filename = _EXTENSION_BACKGROUND_PUNCTUATION.sub("-", filename.strip())
    filename = re.sub(r'[\\/:*?"<>|]', "_", filename)
    filename = filename[:240]
    filename = re.sub(r"\s+", " ", filename)
    return filename or "video.mp4"


def find_existing_download(
    download_dir: str | Path,
    video_id: str,
    *,
    minimum_file_size: int = DEFAULT_MINIMUM_DOWNLOAD_BYTES,
) -> Path | None:
    """Find a reusable complete MP4 for a video ID."""
    directory = Path(download_dir)
    if not directory.is_dir():
        return None
    prefix = f"{video_id}_"
    try:
        candidates = sorted(directory.iterdir(), key=lambda path: path.name.casefold())
    except OSError:
        return None
    for candidate in candidates:
        if (
            not candidate.is_file()
            or not candidate.name.startswith(prefix)
            or candidate.suffix.casefold() != ".mp4"
            or _has_incomplete_companion(candidate)
        ):
            continue
        with suppress(OSError):
            if candidate.stat().st_size > minimum_file_size:
                return candidate
    return None


def snapshot_download_directory(
    download_dir: str | Path,
) -> dict[Path, FileSnapshot]:
    """Capture file size and modification time before a download click."""
    directory = Path(download_dir)
    snapshots: dict[Path, FileSnapshot] = {}
    if not directory.is_dir():
        return snapshots
    with suppress(OSError):
        for path in directory.iterdir():
            try:
                if not path.is_file():
                    continue
                stat = path.stat()
            except OSError:
                continue
            snapshots[path] = FileSnapshot(
                size=stat.st_size,
                modified_ns=stat.st_mtime_ns,
            )
    return snapshots


def poll_for_completed_download(
    download_dir: str | Path,
    before: Mapping[Path, FileSnapshot],
    *,
    minimum_file_size: int = DEFAULT_MINIMUM_DOWNLOAD_BYTES,
    stable_seconds: float = 10,
    timeout_seconds: float = 30 * 60,
    poll_interval_seconds: float = DOWNLOAD_POLL_INTERVAL_SECONDS,
    monotonic: Callable[[], float] = time.monotonic,
    wait: Callable[[float], None] | None = None,
    preferred_names: Callable[[], Iterable[str]] | None = None,
    expected_filenames: Iterable[str] = (),
    event_downloads: Callable[[], Iterable[Any]] | None = None,
    complete_event: Callable[[Any, Path], Path] | None = None,
    deadline: float | None = None,
) -> Path:
    """Wait for an expected newly created or changed MP4 to become safely complete."""
    if minimum_file_size < 0:
        raise ValueError("minimum file size must not be negative")
    if stable_seconds <= 0 or timeout_seconds <= 0 or poll_interval_seconds <= 0:
        raise ValueError("download polling durations must be positive")
    if wait is None:
        raise ValueError("a polling wait callback is required")

    directory = Path(download_dir)
    expected = _normalized_mp4_names(expected_filenames)
    resolved_deadline = monotonic() + timeout_seconds if deadline is None else deadline
    stable: dict[Path, tuple[int, float]] = {}
    while True:
        now = monotonic()
        current = snapshot_download_directory(directory)
        observed = list(event_downloads() if event_downloads is not None else ())
        _validate_observed_download_suggestions(observed)
        trusted = set(expected)
        if preferred_names is not None:
            trusted.update(_normalized_mp4_names(preferred_names()))
        event_names = _normalized_mp4_names(_suggested_download_names(observed))
        changed_files = [
            (path, stamp)
            for path, stamp in current.items()
            if _is_changed_download_file(path, stamp, before)
        ]
        if observed:
            changed = [
                (path, stamp)
                for path, stamp in changed_files
                if _is_download_candidate(path)
                and _filename_matches_expected(path.name, event_names)
            ]
            if len(changed_files) == 1:
                unique_path, unique_stamp = changed_files[0]
                is_named_unrelated_mp4 = (
                    _is_download_candidate(unique_path)
                    and event_names
                    and not _filename_matches_expected(unique_path.name, event_names)
                )
                if not is_named_unrelated_mp4 and unique_path not in {
                    path for path, _ in changed
                }:
                    changed.append((unique_path, unique_stamp))
        else:
            changed = [
                (path, stamp)
                for path, stamp in changed_files
                if _is_download_candidate(path)
                and _filename_matches_expected(path.name, trusted)
            ]
        changed = [
            (path, stamp)
            for path, stamp in changed
            if not _has_incomplete_companion(path)
            and (path not in before or before[path] != stamp)
        ]
        event_correlated_paths = {path for path, _ in changed}
        anonymous_paths = {
            path
            for path, _ in changed_files
            if _is_qualifying_anonymous_mp4(
                path,
                directory,
                minimum_file_size=minimum_file_size,
            )
        }
        changed_by_path = {path: stamp for path, stamp in changed}
        for path, stamp in changed_files:
            if path in anonymous_paths:
                changed_by_path.setdefault(path, stamp)
        changed = list(changed_by_path.items())
        changed.sort(
            key=lambda item: (
                -item[1].modified_ns,
                item[0].name.casefold(),
            )
        )
        qualifying_paths: set[Path] = set()
        stable_fallback_candidates: list[Path] = []
        stable_anonymous_candidates: list[Path] = []
        for path, stamp in changed:
            if stamp.size <= minimum_file_size:
                stable.pop(path, None)
                continue
            qualifying_paths.add(path)
            previous = stable.get(path)
            if previous is None or previous[0] != stamp.size:
                stable[path] = (stamp.size, now)
                continue
            if now - previous[1] >= stable_seconds:
                if (
                    observed
                    and complete_event is not None
                    and path in event_correlated_paths
                ):
                    matching = _events_matching_candidate(observed, path, event_names)
                    if len(matching) != 1:
                        stable.pop(path, None)
                        continue
                    return complete_event(matching[0], path)
                if path in anonymous_paths:
                    stable_anonymous_candidates.append(path)
                else:
                    stable_fallback_candidates.append(path)
        for path in tuple(stable):
            if path not in qualifying_paths:
                stable.pop(path, None)

        if len(stable_fallback_candidates) == 1:
            return stable_fallback_candidates[0]
        if not stable_fallback_candidates:
            if len(stable_anonymous_candidates) > 1:
                raise _download_ambiguous_error(
                    stable_anonymous_candidates,
                    description="anonymous MP4 filenames",
                )
            if len(stable_anonymous_candidates) == 1:
                return stable_anonymous_candidates[0]
        if now >= resolved_deadline:
            if len(stable_fallback_candidates) > 1:
                raise _download_ambiguous_error(
                    stable_fallback_candidates,
                    description="expected MP4 filenames",
                )
            break
        wait(min(poll_interval_seconds, max(resolved_deadline - now, 0.0)))

    raise DownloaderRetryableError(
        "download_timeout",
        "The video download did not become complete before the configured timeout. "
        "Only expected MP4 filenames created or changed after the format click are "
        "accepted; unrelated, incomplete (.crdownload), unstable, or undersized files "
        "were left for diagnostics.",
    )


def select_download_format(page: Any, *, timeout_ms: int) -> tuple[str, Any]:
    """Return the preferred progressive MP4 link, falling back from itag 18 to 22."""
    if youtube_bot_gate_visible(page):
        raise _youtube_auth_required_error()
    combined_selector = f"{ITAG_18_SELECTOR}, {ITAG_22_SELECTOR}"
    with suppress(Exception):
        page.wait_for_selector(
            combined_selector,
            state="attached",
            timeout=timeout_ms,
        )
    if youtube_bot_gate_visible(page):
        raise _youtube_auth_required_error()
    for selector in (ITAG_18_SELECTOR, ITAG_22_SELECTOR):
        link = _query_selector(page, selector)
        if link is not None:
            return selector, link
    raise DownloaderConfigError(
        "format_unavailable",
        "The Video downloader extension did not offer progressive MP4/AAC itag 18 "
        "at #ytdl_link_18 or fallback itag 22 at #ytdl_link_22. The extension selectors "
        "or formats have changed; install a compatible extension version or update the "
        "automation selectors before retrying.",
    )


def youtube_bot_gate_visible(page: Any) -> bool:
    """Return whether YouTube's rendered page text shows its authentication gate."""
    try:
        body = page.locator("body")
        visible_text = body.inner_text(timeout=1_000)
    except Exception:
        return False
    if not isinstance(visible_text, str):
        return False
    normalized = " ".join(visible_text.replace("\u2019", "'").split()).casefold()
    expected = YOUTUBE_BOT_GATE_TEXT.replace("\u2019", "'").casefold()
    return expected in normalized


def _youtube_auth_required_error() -> DownloaderConfigError:
    return DownloaderConfigError(
        "youtube_auth_required",
        "YouTube requires a one-time sign-in in the dedicated automation Edge profile. "
        "Run `dkol automate setup-browser`, sign in using the normal Edge window, close "
        "Edge, and then retry verification or the daily automation.",
    )


def write_download_diagnostic(
    page: Any | None,
    *,
    diagnostics_dir: str | Path,
    video_id: str,
    error: BaseException,
    browser_version: str | None = None,
    extension_version: str,
    chromium_version: str | None = None,
    max_text_chars: int = DEFAULT_DIAGNOSTIC_TEXT_CHARS,
    now: datetime | None = None,
) -> DownloadDiagnostic:
    """Save a bounded, redacted page diagnostic without persisting full HTML."""
    if max_text_chars <= 0:
        raise ValueError("maximum diagnostic text length must be positive")
    timestamp = (datetime.now(timezone.utc) if now is None else now).astimezone(timezone.utc)
    stamp = timestamp.strftime("%Y%m%dT%H%M%S%fZ")
    safe_video_id = re.sub(r"[^A-Za-z0-9_-]", "_", video_id)[:64] or "unknown"
    directory = Path(diagnostics_dir)
    directory.mkdir(parents=True, exist_ok=True)
    base = directory / f"{stamp}_{safe_video_id}_download"
    screenshot_path = base.with_suffix(".png")
    saved_screenshot: Path | None = None
    screenshot_error = ""
    if page is not None:
        try:
            page.screenshot(
                path=str(screenshot_path),
                full_page=False,
                timeout=10_000,
            )
            saved_screenshot = screenshot_path
        except Exception as exc:
            screenshot_error = f"\nScreenshot error: {type(exc).__name__}: {exc}"

    context = _redact_sensitive_text(
        f"Timestamp: {timestamp.isoformat()}\n"
        f"Video ID: {safe_video_id}\n"
        f"Microsoft Edge version: {browser_version or chromium_version or 'unknown'}\n"
        f"Extension version: {extension_version or 'unknown'}\n"
        f"Current URL: {_safe_page_url(page)}"
    )
    error_summary = _redact_sensitive_text(
        f"{type(error).__name__}: {error}{screenshot_error}"
    )
    dom_summary = _bounded_page_dom(page, max_text_chars)
    body_text = _redact_sensitive_text(_bounded_page_text(page, max_text_chars))
    section_budgets = [
        max_text_chars * 32 // 100,
        max_text_chars * 13 // 100,
        max_text_chars * 40 // 100,
    ]
    section_budgets.append(max_text_chars - sum(section_budgets))
    redacted = "".join(
        _bounded_diagnostic_section(label, value, budget)
        for (label, value), budget in zip(
            (
                ("Download context", context),
                ("Error", error_summary),
                ("Bounded DOM structure excerpt", dom_summary),
                ("Visible page text excerpt", body_text),
            ),
            section_budgets,
            strict=True,
        )
    )
    text_path = base.with_suffix(".txt")
    text_path.write_text(redacted, encoding="utf-8")
    return DownloadDiagnostic(
        screenshot_path=saved_screenshot,
        text_path=text_path,
    )


class EdgeProfileDownloader:
    """Context-managed system Edge instance using its dedicated installed profile."""

    def __init__(
        self,
        settings: config.AutomationSettings | None = None,
        *,
        download_dir: str | Path | None = None,
        minimum_file_size: int = DEFAULT_MINIMUM_DOWNLOAD_BYTES,
        extension: ExtensionInstallation | None = None,
        environ: Mapping[str, str] | None = None,
        playwright_factory: Callable[[], Any] | None = None,
        context_factory: Callable[..., Any] | None = None,
        page_factory: Callable[[Any], Any] | None = None,
        edge_executable: str | Path | None = None,
        edge_locator: Callable[..., Path] = locate_microsoft_edge,
        profile_lock_checker: Callable[[Path], bool] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        wait: Callable[[float], None] | None = None,
    ) -> None:
        self.settings = (
            config.load_automation_settings() if settings is None else settings
        )
        self.download_dir = (
            _configured_import_directory()
            if download_dir is None
            else Path(download_dir).expanduser().resolve()
        )
        if minimum_file_size < 0:
            raise ValueError("minimum file size must not be negative")
        self.minimum_file_size = minimum_file_size
        self.extension = extension
        self.environ = os.environ if environ is None else environ
        self._playwright_factory = playwright_factory or _sync_playwright_factory
        self._context_factory = context_factory
        self._page_factory = page_factory or (lambda context: context.new_page())
        self.edge_executable = (
            None
            if edge_executable is None
            else Path(edge_executable).expanduser().resolve()
        )
        if self.edge_executable is not None and not _is_valid_edge_executable(
            self.edge_executable
        ):
            raise DownloaderConfigError(
                "edge_not_installed",
                f"The configured Microsoft Edge executable is invalid: {self.edge_executable}",
            )
        self._edge_locator = edge_locator
        self._profile_lock_checker = profile_lock_checker or edge_profile_is_locked
        self._monotonic = monotonic
        self._wait = wait
        self._playwright_manager: Any | None = None
        self._playwright: Any | None = None
        self.context: Any | None = None
        self.browser_version = "unknown"

    @property
    def chromium_version(self) -> str:
        """Deprecated diagnostic alias for ``browser_version``."""
        return self.browser_version

    def __enter__(self) -> EdgeProfileDownloader:
        if self.context is not None:
            raise RuntimeError("EdgeProfileDownloader is already running")
        _ensure_profile_isolated(
            self.settings.edge_profile_dir,
            None,
            self.environ,
        )
        if self._profile_lock_checker(self.settings.edge_profile_dir):
            raise DownloaderConfigError(
                "edge_profile_in_use",
                "The dedicated Edge profile is open. Close the setup Edge window before "
                "running verification or daily automation.",
            )
        self.edge_executable = self.edge_executable or self._edge_locator(
            environ=self.environ
        )
        self.extension = self.extension or locate_edge_extension(
            self.settings.edge_extension_id,
            profile_dir=self.settings.edge_profile_dir,
        )
        try:
            self.settings.edge_profile_dir.mkdir(parents=True, exist_ok=True)
            self.download_dir.mkdir(parents=True, exist_ok=True)
            self.settings.diagnostics_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DownloaderConfigError(
                "automation_directory_unavailable",
                "Cannot create the dedicated Edge profile, download, or diagnostics "
                f"directory: {exc}",
            ) from exc
        _ensure_directory_writable(self.download_dir)

        launch_options = {
            "user_data_dir": str(self.settings.edge_profile_dir),
            "executable_path": str(self.edge_executable),
            "headless": False,
            "args": [
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-default-apps",
            ],
            "ignore_default_args": ["--disable-extensions"],
            "accept_downloads": True,
            "downloads_path": str(self.download_dir),
        }
        try:
            self._playwright_manager = self._playwright_factory()
            self._playwright = self._playwright_manager.start()
            launcher = self._context_factory
            if launcher is None:
                launcher = self._playwright.chromium.launch_persistent_context
            self.context = launcher(**launch_options)
            _wait_for_extension_service_worker(
                self.context,
                self.settings.edge_extension_id,
                timeout_ms=self.settings.selector_wait_seconds * 1000,
            )
            self.browser_version = _read_context_browser_version(self.context)
        except DownloaderError:
            self._close_context()
            self._stop_playwright()
            raise
        except Exception as exc:
            self._close_context()
            self._stop_playwright()
            raise DownloaderConfigError(
                "browser_start_failed",
                "Playwright could not start system Microsoft Edge with the dedicated "
                "automation profile and its installed Video downloader extension. Close "
                "Edge, run `dkol automate setup-browser --verify`, and retry: "
                f"{exc}",
            ) from exc
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: Any,
    ) -> bool:
        close_error: Exception | None = None
        if self.context is not None:
            close_error = self._close_context()
        self._stop_playwright()
        if close_error is not None and exc_type is None:
            raise DownloaderRetryableError(
                "browser_close_failed",
                f"The automation Edge context could not close cleanly: {close_error}",
            ) from close_error
        return False

    def download(self, video: PlaylistVideo) -> Path:
        """Download one playlist video and return only a complete, finalized MP4."""
        existing = find_existing_download(
            self.download_dir,
            video.video_id,
            minimum_file_size=self.minimum_file_size,
        )
        if existing is not None:
            return existing
        if self.context is None or self.extension is None:
            raise RuntimeError(
                "EdgeProfileDownloader must be entered before downloading"
            )

        page: Any | None = None
        try:
            page = self._page_factory(self.context)
            downloaded = self._download_from_page(page, video)
            return _atomic_finalize_download(
                downloaded.path,
                self.download_dir,
                video,
                minimum_file_size=self.minimum_file_size,
                trusted_mp4=downloaded.trusted_mp4,
            )
        except DownloaderError as exc:
            self._write_failure_diagnostic(page, video, exc)
            raise
        except Exception as exc:
            failure = DownloaderRetryableError(
                "download_failed",
                f"Video {video.video_id} could not be downloaded: {exc}",
            )
            self._write_failure_diagnostic(page, video, failure)
            raise failure from exc
        finally:
            if page is not None:
                with suppress(Exception):
                    page.close()

    def _download_from_page(self, page: Any, video: PlaylistVideo) -> CompletedDownload:
        watch_url = f"https://www.youtube.com/watch?v={video.video_id}"
        try:
            page.goto(
                watch_url,
                wait_until="domcontentloaded",
                timeout=self.settings.page_wait_seconds * 1000,
            )
        except Exception as exc:
            raise DownloaderRetryableError(
                "page_navigation_failed",
                f"YouTube watch page navigation failed for {video.video_id}: {exc}",
            ) from exc
        _require_requested_video_id(page, video.video_id)
        if youtube_bot_gate_visible(page):
            raise _youtube_auth_required_error()
        try:
            button = page.wait_for_selector(
                YTDL_BUTTON_SELECTOR,
                state="visible",
                timeout=self.settings.selector_wait_seconds * 1000,
            )
            if button is None:
                raise RuntimeError("selector returned no element")
            _require_requested_video_id(page, video.video_id)
            button.click()
        except DownloaderError:
            raise
        except Exception as exc:
            if youtube_bot_gate_visible(page):
                raise _youtube_auth_required_error() from exc
            raise DownloaderRetryableError(
                "extension_button_unavailable",
                "The Video downloader extension did not inject a clickable #ytdl_btn "
                f"for video {video.video_id} within the configured selector timeout: {exc}",
            ) from exc

        selected_selector, link = select_download_format(
            page,
            timeout_ms=self.settings.selector_wait_seconds * 1000,
        )
        expected_filenames = [extension_download_filename(video.title)]
        anchor_filename = _download_attribute_filename(link)
        if anchor_filename is not None:
            expected_filenames.append(_extension_background_filename(anchor_filename))
        before = snapshot_download_directory(self.download_dir)
        observed_downloads: list[Any] = []
        trusted_event_paths: set[Path] = set()

        def capture_download(download: Any) -> None:
            observed_downloads.append(download)

        def complete_event(download: Any, evidence_path: Path) -> Path:
            event_path = _complete_playwright_download(
                download,
                evidence_path=evidence_path,
                selected_selector=selected_selector,
                download_dir=self.download_dir,
                video=video,
                minimum_file_size=self.minimum_file_size,
            )
            trusted_event_paths.add(event_path)
            return event_path

        event_attached = False
        with suppress(Exception):
            page.on("download", capture_download)
            event_attached = True
        try:
            deadline = (
                self._monotonic() + self.settings.download_timeout_seconds
            )
            try:
                _require_requested_video_id(page, video.video_id)
                link.click()
            except Exception as exc:
                if isinstance(exc, DownloaderError):
                    raise
                raise DownloaderRetryableError(
                    "format_click_failed",
                    f"The selected Video downloader format link could not be clicked: {exc}",
                ) from exc
            wait = self._wait
            if wait is None:
                def wait(seconds: float) -> None:
                    page.wait_for_timeout(max(1, round(seconds * 1000)))
            try:
                downloaded_path = poll_for_completed_download(
                    self.download_dir,
                    before,
                    minimum_file_size=self.minimum_file_size,
                    stable_seconds=self.settings.download_stable_seconds,
                    timeout_seconds=self.settings.download_timeout_seconds,
                    monotonic=self._monotonic,
                    wait=wait,
                    expected_filenames=expected_filenames,
                    event_downloads=lambda: tuple(observed_downloads),
                    complete_event=complete_event,
                    deadline=deadline,
                )
            except DownloaderRetryableError as exc:
                if exc.code == "download_timeout":
                    _cancel_downloads(observed_downloads)
                raise
            return CompletedDownload(
                downloaded_path,
                trusted_mp4=(
                    downloaded_path in trusted_event_paths
                    or _is_qualifying_anonymous_mp4(
                        downloaded_path,
                        self.download_dir,
                        minimum_file_size=self.minimum_file_size,
                    )
                ),
            )
        finally:
            if event_attached:
                with suppress(Exception):
                    page.remove_listener("download", capture_download)

    def _write_failure_diagnostic(
        self,
        page: Any | None,
        video: PlaylistVideo,
        error: BaseException,
    ) -> None:
        with suppress(Exception):
            write_download_diagnostic(
                page,
                diagnostics_dir=self.settings.diagnostics_dir,
                video_id=video.video_id,
                error=error,
                browser_version=self.browser_version,
                extension_version=self.extension.version if self.extension else "unknown",
            )

    def _close_context(self) -> Exception | None:
        context = self.context
        self.context = None
        if context is None:
            return None
        try:
            context.close()
        except Exception as exc:
            return exc
        return None

    def _stop_playwright(self) -> None:
        manager = self._playwright_manager
        playwright = self._playwright
        self._playwright_manager = None
        self._playwright = None
        stop = getattr(playwright, "stop", None)
        if callable(stop):
            with suppress(Exception):
                stop()
            return
        if manager is not None:
            stop = getattr(manager, "stop", None)
            if callable(stop):
                with suppress(Exception):
                    stop()


# Compatibility aliases for callers created before the Edge profile architecture.
ChromiumExtensionDownloader = EdgeProfileDownloader
EdgeDownloader = EdgeProfileDownloader


def download_video(
    video: PlaylistVideo,
    settings: config.AutomationSettings | None = None,
    **downloader_options: Any,
) -> Path:
    """Own a short-lived browser session and download one video."""
    resolved = config.load_automation_settings() if settings is None else settings
    options = dict(downloader_options)
    download_dir = (
        _configured_import_directory()
        if options.get("download_dir") is None
        else Path(options["download_dir"]).expanduser().resolve()
    )
    minimum_file_size = options.get(
        "minimum_file_size",
        DEFAULT_MINIMUM_DOWNLOAD_BYTES,
    )
    existing = find_existing_download(
        download_dir,
        video.video_id,
        minimum_file_size=minimum_file_size,
    )
    if existing is not None:
        return existing
    options["download_dir"] = download_dir
    with EdgeProfileDownloader(resolved, **options) as downloader:
        return downloader.download(video)


def recover_anonymous_download(
    source_path: str | Path,
    video_id: str,
    title: str,
    *,
    download_dir: str | Path | None = None,
    minimum_file_size: int = DEFAULT_MINIMUM_DOWNLOAD_BYTES,
) -> Path:
    """Validate and atomically finalize one explicitly identified anonymous MP4."""
    if minimum_file_size < 0:
        raise ValueError("minimum file size must not be negative")
    if parse_youtube_video_id(f"https://www.youtube.com/watch?v={video_id}") != video_id:
        raise DownloaderConfigError(
            "recovery_video_id_invalid",
            "Recovery requires an explicit valid 11-character YouTube video ID.",
        )
    if not isinstance(title, str) or not title.strip():
        raise DownloaderConfigError(
            "recovery_title_invalid",
            "Recovery requires the explicit non-empty title verified in automation state.",
        )

    directory = (
        _configured_import_directory()
        if download_dir is None
        else Path(download_dir).expanduser().resolve()
    )
    source = Path(source_path).expanduser().absolute()
    validation_error = _anonymous_mp4_validation_error(
        source,
        directory,
        minimum_file_size=minimum_file_size,
    )
    if validation_error is not None:
        raise DownloaderConfigError(
            "recovery_source_invalid",
            "The explicit recovery source is not a safe complete anonymous MP4: "
            f"{validation_error}",
        )
    existing = find_existing_download(
        directory,
        video_id,
        minimum_file_size=minimum_file_size,
    )
    if existing is not None and existing != source:
        raise DownloaderConfigError(
            "recovery_destination_exists",
            f"A complete finalized MP4 already exists for {video_id}: {existing}",
        )
    video = PlaylistVideo(
        video_id=video_id,
        title=title.strip(),
        url=f"https://www.youtube.com/watch?v={video_id}",
        position=0,
    )
    return _atomic_finalize_download(
        source,
        directory,
        video,
        minimum_file_size=minimum_file_size,
        trusted_mp4=True,
    )


def _environment_path(
    environment: Mapping[str, str],
    name: str,
) -> Path | None:
    value = next(
        (
            candidate
            for key, candidate in environment.items()
            if key.casefold() == name.casefold()
        ),
        "",
    )
    return Path(value) if value.strip() else None


def _read_edge_app_paths() -> tuple[Path, ...]:
    if os.name != "nt":
        return ()
    try:
        import winreg
    except ImportError:
        return ()

    subkey = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe"
    paths: list[Path] = []
    views = [0]
    for name in ("KEY_WOW64_64KEY", "KEY_WOW64_32KEY"):
        view = getattr(winreg, name, 0)
        if view not in views:
            views.append(view)
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in views:
            try:
                with winreg.OpenKey(
                    hive,
                    subkey,
                    0,
                    winreg.KEY_READ | view,
                ) as key:
                    value, _ = winreg.QueryValueEx(key, None)
            except OSError:
                continue
            if isinstance(value, str) and value.strip():
                paths.append(Path(value))
    return tuple(paths)


def _extension_directory_version_key(name: str) -> tuple[int, ...] | None:
    match = _EXTENSION_VERSION_PATTERN.fullmatch(name)
    if match is None:
        return None
    parts = tuple(int(part) for part in match.group("version").split("."))
    revision = int(match.group("revision") or 0)
    return (*parts, *((0,) * (4 - len(parts))), revision)


def _read_extension_manifest(extension_dir: Path) -> dict[str, Any]:
    manifest_path = extension_dir / "manifest.json"
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise DownloaderConfigError(
            "extension_incompatible",
            f"The selected extension version has no manifest.json: {extension_dir}",
        ) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise DownloaderConfigError(
            "extension_incompatible",
            f"Cannot read the selected extension manifest {manifest_path}: {exc}",
        ) from exc
    if not isinstance(payload, dict):
        raise DownloaderConfigError(
            "extension_incompatible",
            f"The extension manifest at {manifest_path} is not a JSON object.",
        )
    return payload


def _validate_extension_manifest(
    extension_dir: Path,
    manifest: Mapping[str, Any],
) -> None:
    if manifest.get("manifest_version") != 3:
        raise DownloaderConfigError(
            "extension_incompatible",
            "The installed Video downloader extension is not Manifest V3. "
            "Install a compatible current version.",
        )
    background = manifest.get("background")
    service_worker = (
        background.get("service_worker")
        if isinstance(background, dict)
        else None
    )
    if (
        not isinstance(service_worker, str)
        or not service_worker.strip()
        or not _extension_script_exists(extension_dir, service_worker)
    ):
        raise DownloaderConfigError(
            "extension_incompatible",
            "The installed Manifest V3 Video downloader extension has no valid background "
            "service worker.",
        )
    permissions = manifest.get("permissions")
    if (
        not isinstance(permissions, list)
        or "downloads" not in permissions
    ):
        raise DownloaderConfigError(
            "extension_incompatible",
            "The Video downloader Manifest V3 extension no longer declares the required "
            "downloads permission.",
        )

    content_scripts = manifest.get("content_scripts")
    if not isinstance(content_scripts, list):
        content_scripts = []
    for content_script in content_scripts:
        if not isinstance(content_script, dict):
            continue
        matches = content_script.get("matches")
        scripts = content_script.get("js")
        if (
            isinstance(matches, list)
            and any(
                isinstance(pattern, str) and _matches_youtube(pattern)
                for pattern in matches
            )
            and isinstance(scripts, list)
            and scripts
            and all(
                isinstance(script, str)
                and script.strip()
                and _extension_script_exists(extension_dir, script)
                for script in scripts
            )
        ):
            return
    raise DownloaderConfigError(
        "extension_incompatible",
        "The Video downloader extension has no valid YouTube content script. "
        "Its selectors or permissions may have changed; reinstall a compatible version.",
    )


def _matches_youtube(pattern: str) -> bool:
    if pattern == "<all_urls>":
        return True
    candidate = pattern.replace("*://", "https://", 1)
    try:
        hostname = (urlparse(candidate).hostname or "").lower().lstrip("*.")
    except ValueError:
        return False
    return hostname == "youtube.com" or hostname.endswith(".youtube.com")


def _extension_script_exists(extension_dir: Path, relative_script: str) -> bool:
    try:
        root = extension_dir.resolve()
        script_path = (extension_dir / relative_script).resolve()
        script_path.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False
    return script_path.is_file()


def _is_download_candidate(path: Path) -> bool:
    return (
        not path.name.startswith(".")
        and path.suffix.casefold() == ".mp4"
    )


def _is_qualifying_anonymous_mp4(
    path: Path,
    download_dir: Path,
    *,
    minimum_file_size: int,
) -> bool:
    return (
        _anonymous_mp4_validation_error(
            path,
            download_dir,
            minimum_file_size=minimum_file_size,
        )
        is None
    )


def _anonymous_mp4_validation_error(
    path: Path,
    download_dir: Path,
    *,
    minimum_file_size: int,
) -> str | None:
    if _ANONYMOUS_DOWNLOAD_NAME.fullmatch(path.name) is None:
        return "the filename is not a bare UUID"
    try:
        directory = download_dir.expanduser().resolve(strict=True)
        candidate = path.expanduser().absolute()
        if candidate.parent.resolve(strict=True) != directory:
            return "the file is not directly inside the configured download directory"
        if candidate.is_symlink():
            return "symbolic links are not accepted"
        candidate_stat = candidate.lstat()
        if not stat.S_ISREG(candidate_stat.st_mode):
            return "the path is not a regular file"
        if candidate.resolve(strict=True).parent != directory:
            return "the resolved path escapes the configured download directory"
        if candidate_stat.st_size <= minimum_file_size:
            return "the file does not exceed the configured minimum size"
        if _has_incomplete_companion(candidate):
            return "a .crdownload companion still exists"
        if not _has_mp4_ftyp_signature(candidate):
            return "the first 32 bytes do not contain a compatible MP4 ftyp box"
    except OSError as exc:
        return f"the file could not be safely inspected: {exc}"
    return None


def _has_mp4_ftyp_signature(path: Path) -> bool:
    try:
        with path.open("rb") as source:
            header = source.read(64)
    except OSError:
        return False
    search_end = min(len(header) - 8, 32)
    for type_offset in range(4, max(search_end + 1, 4)):
        if header[type_offset : type_offset + 4] != b"ftyp":
            continue
        box_start = type_offset - 4
        box_size = int.from_bytes(header[box_start:type_offset], "big")
        if box_size < 16:
            continue
        brand_start = type_offset + 4
        brand_end = min(box_start + box_size, len(header))
        if brand_start + 8 > brand_end:
            continue
        brands = [header[brand_start : brand_start + 4]]
        brands.extend(
            header[offset : offset + 4]
            for offset in range(brand_start + 8, brand_end - 3, 4)
        )
        if any(_is_mp4_compatible_brand(brand) for brand in brands):
            return True
    return False


def _is_mp4_compatible_brand(brand: bytes) -> bool:
    return (
        brand in _MP4_COMPATIBLE_BRANDS
        or len(brand) == 4
        and (
            brand.startswith(b"iso")
            and brand[3:4] in b"23456789"
            or brand.startswith(b"mp4")
            and brand[3:4].isdigit()
        )
    )


def _has_incomplete_companion(path: Path) -> bool:
    return Path(f"{path}.crdownload").exists()


def _query_selector(page: Any, selector: str) -> Any | None:
    query_selector = getattr(page, "query_selector", None)
    if callable(query_selector):
        with suppress(Exception):
            return query_selector(selector)
    locator_factory = getattr(page, "locator", None)
    if callable(locator_factory):
        with suppress(Exception):
            locator = locator_factory(selector)
            if locator.count() > 0:
                return locator.first
    return None


def _download_attribute_filename(link: Any) -> str | None:
    get_attribute = getattr(link, "get_attribute", None)
    if not callable(get_attribute):
        return None
    with suppress(Exception):
        value = get_attribute("download")
        if isinstance(value, str) and value.strip():
            return value
    return None


def _configured_import_directory() -> Path:
    from ..import_center import load_import_directory

    return load_import_directory().expanduser().resolve()


def _ensure_profile_isolated(
    profile_dir: Path,
    extension_dir: Path | None,
    environment: Mapping[str, str],
) -> None:
    profile = profile_dir.expanduser().resolve()
    local_app_data = _environment_path(environment, "LOCALAPPDATA")
    protected: list[tuple[str, Path]] = []
    if extension_dir is not None:
        protected.append(
            ("extension installation", extension_dir.expanduser().resolve())
        )
    if local_app_data is not None:
        protected.append(
            (
                "Edge user-data directory (including the Default profile)",
                (
                    local_app_data
                    / "Microsoft"
                    / "Edge"
                    / "User Data"
                ).resolve(),
            )
        )
    for label, protected_path in protected:
        if _paths_overlap(profile, protected_path):
            raise DownloaderConfigError(
                "profile_not_isolated",
                "DKOL_AUTOMATION_EDGE_PROFILE_DIR must be an independent automation "
                f"profile and cannot overlap the {label}: {protected_path}",
            )


def _paths_overlap(first: Path, second: Path) -> bool:
    first_identity = os.path.normcase(str(first))
    second_identity = os.path.normcase(str(second))
    if first_identity == second_identity:
        return True
    try:
        first.relative_to(second)
        return True
    except ValueError:
        pass
    try:
        second.relative_to(first)
        return True
    except ValueError:
        return False


def _sync_playwright_factory() -> Any:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise DownloaderConfigError(
            "playwright_missing",
            "Playwright is not installed. Install the project automation extra before "
            "running the Edge profile downloader.",
        ) from exc
    return sync_playwright()


def edge_profile_is_locked(profile_dir: str | Path) -> bool:
    """Return whether an Edge process holds the dedicated profile lock."""
    root = Path(profile_dir)
    for name in ("lockfile", "SingletonLock"):
        marker = root / name
        if not marker.exists():
            continue
        if _windows_file_is_locked(marker):
            return True
    return False


def ensure_edge_profile_isolated(
    profile_dir: str | Path,
    *,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Reject the user's normal Edge user-data tree as an automation profile."""
    _ensure_profile_isolated(
        Path(profile_dir),
        None,
        os.environ if environ is None else environ,
    )


def _windows_file_is_locked(path: Path) -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        create_file = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
        create_file.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        create_file.restype = wintypes.HANDLE
        handle = create_file(
            str(path),
            0x80000000,
            0,
            None,
            3,
            0x80,
            None,
        )
        invalid_handle = wintypes.HANDLE(-1).value
        if handle == invalid_handle:
            return ctypes.get_last_error() in {5, 32, 33}
        ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(handle)
    except Exception:
        return True
    return False


def _wait_for_extension_service_worker(
    context: Any,
    extension_id: str,
    *,
    timeout_ms: int,
) -> Any:
    def matches(worker: Any) -> bool:
        try:
            parsed = urlparse(str(worker.url))
        except Exception:
            return False
        return (
            parsed.scheme == "chrome-extension"
            and parsed.netloc.casefold() == extension_id.casefold()
        )

    with suppress(Exception):
        for worker in context.service_workers:
            if matches(worker):
                return worker
    registered_url = _registered_edge_extension_worker_url(
        context,
        extension_id,
        timeout_ms=min(timeout_ms, 10_000),
    )
    if registered_url is not None:
        return SimpleNamespace(url=registered_url)
    try:
        worker = context.wait_for_event(
            "serviceworker",
            predicate=matches,
            timeout=timeout_ms,
        )
    except Exception as exc:
        raise DownloaderConfigError(
            "extension_not_installed",
            "System Microsoft Edge did not expose the configured extension service worker "
            f"chrome-extension://{extension_id}/... within {timeout_ms} ms. Run "
            "`dkol automate setup-browser`, install or enable the extension in that "
            "dedicated profile, close Edge, and retry verification.",
        ) from exc
    if not matches(worker):
        raise DownloaderConfigError(
            "extension_not_installed",
            "System Microsoft Edge exposed an extension service worker, but it did not "
            f"belong to configured extension {extension_id}. Run "
            "`dkol automate setup-browser` and verify the dedicated profile installation.",
        )
    return worker


def _registered_edge_extension_worker_url(
    context: Any,
    extension_id: str,
    *,
    timeout_ms: int,
) -> str | None:
    page: Any | None = None
    script = """
    extensionId => {
        const visit = root => {
            for (const element of root.querySelectorAll("*")) {
                if (element.tagName === "EXTENSION-CARD") {
                    const data = element.data || element._data || {};
                    if (data.id === extensionId && data.enabled !== false) {
                        for (const view of data.views || []) {
                            if (
                                view.type === "EXTENSION_SERVICE_WORKER_BACKGROUND"
                                && typeof view.url === "string"
                            ) {
                                return view.url;
                            }
                        }
                    }
                }
                if (element.shadowRoot) {
                    const found = visit(element.shadowRoot);
                    if (found) {
                        return found;
                    }
                }
            }
            return null;
        };
        return visit(document);
    }
    """
    try:
        page = context.new_page()
        page.goto(
            "edge://extensions",
            wait_until="domcontentloaded",
            timeout=timeout_ms,
        )
        page.wait_for_function(script, arg=extension_id, timeout=timeout_ms)
        worker_url = page.evaluate(script, extension_id)
        if not isinstance(worker_url, str):
            return None
        parsed = urlparse(worker_url)
        if (
            parsed.scheme == "chrome-extension"
            and parsed.netloc.casefold() == extension_id.casefold()
        ):
            return worker_url
    except Exception:
        return None
    finally:
        if page is not None:
            with suppress(Exception):
                page.close()
    return None


def _read_context_browser_version(context: Any) -> str:
    try:
        browser = context.browser
        version = browser.version
        if callable(version):
            version = version()
    except Exception:
        return "unknown"
    return _redact_sensitive_text(str(version))[:200] or "unknown"


def _suggested_download_names(downloads: Iterable[Any]) -> list[str]:
    names: list[str] = []
    for download in downloads:
        suggested = _suggested_download_filename(download)
        if suggested is not None:
            names.append(suggested)
    return names


def _suggested_download_filename(download: Any) -> str | None:
    with suppress(Exception):
        suggested = download.suggested_filename
        if isinstance(suggested, str) and suggested.strip():
            return suggested
    return None


def _complete_playwright_download(
    download: Any,
    *,
    evidence_path: Path,
    selected_selector: str,
    download_dir: Path,
    video: PlaylistVideo,
    minimum_file_size: int,
) -> Path:
    _validate_observed_download_suggestions((download,))
    if selected_selector not in {ITAG_18_SELECTOR, ITAG_22_SELECTOR}:
        raise DownloaderConfigError(
            "extension_incompatible",
            "The selected extension link is no longer a supported progressive MP4 format.",
        )
    failure_reader = getattr(download, "failure", None)
    if not callable(failure_reader):
        raise DownloaderRetryableError(
            "download_event_invalid",
            "Playwright emitted a download event without a failure() status API.",
        )
    try:
        failure = failure_reader()
    except Exception as exc:
        raise DownloaderRetryableError(
            "download_event_status_failed",
            f"Playwright could not determine whether the download completed: {exc}",
        ) from exc
    if failure:
        failure_text = _redact_sensitive_text(str(failure))[:500]
        cancelled = "cancel" in failure_text.casefold()
        raise DownloaderRetryableError(
            "download_cancelled" if cancelled else "download_event_failed",
            (
                "Playwright reported that the selected video download was cancelled: "
                if cancelled
                else "Playwright reported that the selected video download failed: "
            )
            + failure_text,
        )

    path_reader = getattr(download, "path", None)
    if not callable(path_reader):
        raise DownloaderRetryableError(
            "download_event_invalid",
            "Playwright emitted a download event without a path() API.",
        )
    try:
        raw_path = path_reader()
    except Exception as exc:
        raise DownloaderRetryableError(
            "download_event_path_unavailable",
            f"Playwright could not expose the completed download path: {exc}",
        ) from exc
    if raw_path is None:
        raise DownloaderRetryableError(
            "download_event_path_unavailable",
            "Playwright reported completion but returned no download path.",
        )
    event_path = Path(raw_path)
    if _path_identity(event_path) != _path_identity(evidence_path):
        raise DownloaderRetryableError(
            "download_event_correlation_failed",
            "The Playwright download path did not match the unique stable filesystem "
            f"candidate ({event_path} != {evidence_path}).",
        )
    _validate_completed_download(
        event_path,
        download_dir,
        video,
        minimum_file_size=minimum_file_size,
        trusted_mp4=True,
    )
    return event_path


def _validate_observed_download_suggestions(downloads: Iterable[Any]) -> None:
    for download in downloads:
        suggested = _suggested_download_filename(download)
        if suggested is None:
            continue
        if Path(suggested).suffix.casefold() == ".mp4":
            continue
        raise DownloaderConfigError(
            "extension_incompatible",
            "The selected progressive MP4 link produced a non-MP4 Playwright download "
            f"({suggested}). The extension format mapping has changed and must be updated "
            "before retrying.",
        )


def _cancel_downloads(downloads: Iterable[Any]) -> None:
    for download in downloads:
        cancel = getattr(download, "cancel", None)
        if callable(cancel):
            with suppress(Exception):
                cancel()


def _events_matching_candidate(
    downloads: Iterable[Any],
    candidate: Path,
    event_names: set[str],
) -> list[Any]:
    resolved = list(downloads)
    if not _is_download_candidate(candidate):
        return resolved if len(resolved) == 1 else []
    matching = [
        download
        for download in resolved
        if (
            (suggested := _suggested_download_filename(download)) is not None
            and _filename_matches_expected(
                candidate.name,
                _normalized_mp4_names((suggested,)),
            )
        )
    ]
    if matching:
        return matching
    return resolved if not event_names and len(resolved) == 1 else []


def _download_ambiguous_error(
    candidates: Iterable[Path],
    *,
    description: str,
) -> DownloaderRetryableError:
    safe_names = ", ".join(
        json.dumps(
            _redact_sensitive_text(path.name),
            ensure_ascii=False,
        )
        for path in sorted(
            candidates,
            key=lambda candidate: candidate.name.casefold(),
        )
    )
    return DownloaderRetryableError(
        "download_ambiguous",
        f"Multiple {description} created or changed after the format click became "
        f"stable: {safe_names}. No candidate was selected; retry the download.",
    )


def _is_changed_download_file(
    path: Path,
    stamp: FileSnapshot,
    before: Mapping[Path, FileSnapshot],
) -> bool:
    return (
        not path.name.startswith(".")
        and path.suffix.casefold() != ".crdownload"
        and (path not in before or before[path] != stamp)
    )


def _path_identity(path: Path) -> str:
    return os.path.normcase(str(path.expanduser().resolve()))


def _extension_background_filename(value: str) -> str:
    raw = str(value).strip().strip('"')
    filename = re.split(r"[\\/]", raw)[-1].strip()
    filename = _EXTENSION_BACKGROUND_PUNCTUATION.sub("-", filename)
    filename = re.sub(r'[\\/:*?"<>|]', "_", filename)
    filename = filename[:240]
    return re.sub(r"\s+", " ", filename)


def _filename_matches_expected(candidate: str, expected: Iterable[str]) -> bool:
    normalized_candidate = _normalize_mp4_filename(candidate)
    if normalized_candidate is None:
        return False
    candidate_path = Path(normalized_candidate)
    for expected_name in expected:
        normalized_expected = _normalize_mp4_filename(expected_name)
        if normalized_expected is None:
            continue
        if normalized_candidate == normalized_expected:
            return True
        expected_path = Path(normalized_expected)
        if candidate_path.suffix != expected_path.suffix:
            continue
        match = _CHROME_UNIQUIFY_SUFFIX.search(candidate_path.stem)
        if match is not None and candidate_path.stem[: match.start()] == expected_path.stem:
            return True
    return False


def _normalized_mp4_names(names: Iterable[str]) -> set[str]:
    return {
        normalized
        for name in names
        if (normalized := _normalize_mp4_filename(name)) is not None
    }


def _normalize_mp4_filename(value: str) -> str | None:
    raw = str(value).strip().strip('"')
    filename = re.split(r"[\\/]", raw)[-1].strip()
    if not filename or Path(filename).suffix.casefold() != ".mp4":
        return None
    return filename.casefold()


def _ensure_directory_writable(directory: Path) -> None:
    probe = directory / f".dkol-write-probe-{uuid4().hex}.tmp"
    try:
        with probe.open("xb"):
            pass
        probe.unlink()
    except OSError as exc:
        with suppress(OSError):
            probe.unlink()
        raise DownloaderConfigError(
            "download_directory_unwritable",
            "The configured download directory is not writable. Grant the automation "
            f"account create, rename, and delete permission for {directory}: {exc}",
        ) from exc


def _atomic_finalize_download(
    source: Path,
    download_dir: Path,
    video: PlaylistVideo,
    *,
    minimum_file_size: int,
    trusted_mp4: bool = False,
) -> Path:
    _validate_completed_download(
        source,
        download_dir,
        video,
        minimum_file_size=minimum_file_size,
        trusted_mp4=trusted_mp4,
    )

    title = sanitize_windows_title(video.title)
    base = download_dir / f"{video.video_id}_{title}.mp4"
    if source == base:
        return source

    existing = find_existing_download(
        download_dir,
        video.video_id,
        minimum_file_size=minimum_file_size,
    )
    if existing is not None and existing != source:
        return existing

    for collision in range(_MAX_FINALIZE_COLLISIONS):
        target = (
            base
            if collision == 0
            else base.with_name(f"{base.stem} ({collision + 1}){base.suffix}")
        )
        try:
            with target.open("xb"):
                pass
        except FileExistsError:
            continue
        except OSError as exc:
            raise DownloaderConfigError(
                "download_directory_unwritable",
                "The completed MP4 cannot reserve destination "
                f"{target} for source {source}. Grant the automation account write "
                f"permission in {download_dir}: {exc}",
            ) from exc
        try:
            os.replace(source, target)
            return target
        except OSError as exc:
            with suppress(OSError):
                if target.exists() and target.stat().st_size == 0:
                    target.unlink()
            raise DownloaderConfigError(
                "download_directory_unwritable",
                "The completed MP4 could not be atomically moved from "
                f"{source} to {target}. Verify both paths are on compatible writable "
                f"filesystems and grant rename/delete permission: {exc}",
            ) from exc
    raise DownloaderConfigError(
        "download_destination_collision",
        "No destination filename is available for the completed MP4 after "
        f"{_MAX_FINALIZE_COLLISIONS} collisions. Remove stale files for "
        f"{video.video_id} from {download_dir} before retrying.",
    )


def _validate_completed_download(
    source: Path,
    download_dir: Path,
    video: PlaylistVideo,
    *,
    minimum_file_size: int,
    trusted_mp4: bool,
) -> None:
    if not trusted_mp4 and source.suffix.casefold() != ".mp4":
        raise DownloaderRetryableError(
            "download_incomplete",
            f"The downloaded file {source} for {video.video_id} is not an MP4.",
        )
    try:
        source_stat = source.stat()
        if not stat.S_ISREG(source_stat.st_mode):
            raise DownloaderRetryableError(
                "download_incomplete",
                f"The downloaded file for {video.video_id} is not a complete MP4.",
            )
        if (
            source_stat.st_size <= minimum_file_size
            or _has_incomplete_companion(source)
        ):
            raise DownloaderRetryableError(
                "download_incomplete",
                f"The downloaded file for {video.video_id} is not a complete MP4.",
            )
    except PermissionError as exc:
        raise DownloaderConfigError(
            "download_directory_unwritable",
            f"The completed MP4 source {source} cannot be accessed for finalization. "
            "Grant the automation account read, rename, and delete permission in "
            f"{download_dir}: {exc}",
        ) from exc
    except OSError as exc:
        raise DownloaderConfigError(
            "download_directory_unwritable",
            f"The completed MP4 source {source} cannot be inspected for finalization. "
            "Verify the source and destination filesystems are available and grant the "
            f"automation account read, rename, and delete permission in {download_dir}: {exc}",
        ) from exc


def _safe_page_url(page: Any | None) -> str:
    if page is None:
        return "unavailable"
    try:
        raw_url = str(page.url)
        parsed = urlparse(raw_url)
    except Exception:
        return "unavailable"
    hostname = (parsed.hostname or "").lower()
    if (
        parsed.scheme in {"http", "https"}
        and (hostname == "youtube.com" or hostname.endswith(".youtube.com"))
        and parsed.path.rstrip("/") == "/watch"
    ):
        video_ids = parse_qs(parsed.query).get("v", [])
        query = urlencode({"v": video_ids[0]}) if video_ids else ""
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", query, ""))
    if parsed.scheme in {"http", "https"}:
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
    return raw_url.split("?", 1)[0].split("#", 1)[0]


def _require_requested_video_id(page: Any, requested_video_id: str) -> None:
    try:
        page_url = str(page.url)
    except Exception:
        page_url = ""
    actual_video_id = parse_youtube_video_id(page_url)
    if actual_video_id == requested_video_id:
        return
    actual = actual_video_id or "unavailable"
    raise DownloaderRetryableError(
        "video_id_mismatch",
        f"YouTube resolved requested video {requested_video_id} to {actual} "
        f"({_safe_page_url(page)}). The playlist may be stale; retry discovery before "
        "downloading.",
    )


def _bounded_page_text(page: Any | None, limit: int) -> str:
    if page is None:
        return "unavailable"
    try:
        text = page.locator("body").inner_text(timeout=5_000)
    except Exception as exc:
        return f"unavailable ({type(exc).__name__})"
    return str(text)[:limit]


def _bounded_page_dom(page: Any | None, limit: int) -> str:
    if page is None:
        return "unavailable"
    try:
        html = str(page.content())
    except Exception as exc:
        return f"unavailable ({type(exc).__name__})"
    tags = re.findall(r"<[A-Za-z][^<>]{0,2048}>", html)
    prioritized = [
        *(
            tag
            for tag in tags
            if re.search(r"\bid\s*=", tag, flags=re.IGNORECASE)
        ),
        *(
            tag
            for tag in tags
            if not re.search(r"\bid\s*=", tag, flags=re.IGNORECASE)
        ),
    ]
    fragments: list[str] = []
    seen: set[str] = set()
    for tag in prioritized:
        redacted = _redact_sensitive_text(tag)
        if redacted in seen:
            continue
        seen.add(redacted)
        fragments.append(redacted)
        if sum(len(fragment) + 1 for fragment in fragments) >= limit:
            break
    return "\n".join(fragments)[:limit] or "unavailable"


def _bounded_diagnostic_section(label: str, value: str, limit: int) -> str:
    if limit <= 0:
        return ""
    prefix = f"{label}:\n"
    if len(prefix) >= limit:
        return prefix[:limit]
    content_limit = limit - len(prefix) - 1
    if content_limit <= 0:
        return prefix
    if len(value) > content_limit:
        marker = "..."
        if content_limit <= len(marker):
            value = value[:content_limit]
        else:
            value = f"{value[: content_limit - len(marker)]}{marker}"
    return f"{prefix}{value}\n"


def _redact_sensitive_text(value: str) -> str:
    redacted = _BEARER_PATTERN.sub("Bearer <redacted>", value)
    redacted = _COOKIE_PATTERN.sub(
        lambda match: (
            f"{match.group('name')}{match.group('separator')}<redacted>"
        ),
        redacted,
    )
    redacted = _SENSITIVE_ASSIGNMENT_PATTERN.sub(
        lambda match: f"{match.group(1)}=<redacted>",
        redacted,
    )
    redacted = redact_credentials(redacted)

    def redact_url(match: re.Match[str]) -> str:
        raw = match.group(0)
        with suppress(ValueError):
            parsed = urlparse(raw)
            hostname = (parsed.hostname or "").lower()
            query = parse_qs(parsed.query)
            if (
                (hostname == "youtube.com" or hostname.endswith(".youtube.com"))
                and parsed.path.rstrip("/") == "/watch"
                and set(query) <= {"v"}
            ):
                return raw
            if parsed.query or (parsed.hostname or "").lower().endswith("googlevideo.com"):
                return "<redacted-url>"
        return raw

    return _URL_PATTERN.sub(redact_url, redacted)


__all__ = [
    "ChromiumExtensionDownloader",
    "DEFAULT_MINIMUM_DOWNLOAD_BYTES",
    "EdgeProfileDownloader",
    "ITAG_18_SELECTOR",
    "ITAG_22_SELECTOR",
    "YTDL_BUTTON_SELECTOR",
    "YOUTUBE_BOT_GATE_TEXT",
    "DownloadDiagnostic",
    "DownloaderConfigError",
    "DownloaderError",
    "DownloaderErrorCategory",
    "DownloaderRetryableError",
    "EdgeDownloader",
    "ExtensionInstallation",
    "FileSnapshot",
    "download_video",
    "edge_profile_is_locked",
    "ensure_edge_profile_isolated",
    "extension_download_filename",
    "find_existing_download",
    "locate_edge_extension",
    "locate_microsoft_edge",
    "poll_for_completed_download",
    "recover_anonymous_download",
    "sanitize_windows_title",
    "select_download_format",
    "snapshot_download_directory",
    "youtube_bot_gate_visible",
    "write_download_diagnostic",
]
