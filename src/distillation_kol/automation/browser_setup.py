"""Setup and verification for the dedicated Microsoft Edge automation profile."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from .. import config
from . import PlaylistVideo
from .downloader import (
    DownloaderError,
    EdgeProfileDownloader,
    edge_profile_is_locked,
    ensure_edge_profile_isolated,
    locate_microsoft_edge,
    youtube_bot_gate_visible,
)
from .playlist import discover_playlist_videos

FORMAT_LINK_SELECTOR = 'a[id^="ytdl_link_"][href][download]'
EDGE_ADDONS_URL_TEMPLATE = "https://microsoftedge.microsoft.com/addons/detail/{extension_id}"


class AutomationBrowserSetupStatus(StrEnum):
    READY = "ready"
    LAUNCHED = "launched"
    PROFILE_LOCKED = "profile_locked"


@dataclass(frozen=True, slots=True)
class AutomationBrowserSetupResult:
    video_id: str = ""
    title: str = ""
    url: str = ""
    waited_seconds: float = 0.0
    status: AutomationBrowserSetupStatus = AutomationBrowserSetupStatus.READY
    profile_dir: Path | None = None
    extension_version: str = ""
    process_id: int | None = None
    reason_code: str | None = None
    addons_url: str = ""


class AutomationBrowserSetupError(RuntimeError):
    """An expected interactive browser setup or verification failure."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.retryable = False
        super().__init__(message)


def setup_automation_browser(
    settings: config.AutomationSettings | None = None,
    *,
    timeout_seconds: float,
    verify_only: bool = False,
    downloader_factory: Callable[[config.AutomationSettings], Any] | None = None,
    discover: Callable[
        [Any, config.AutomationSettings], list[PlaylistVideo]
    ] = discover_playlist_videos,
    monotonic: Callable[[], float] = time.monotonic,
    edge_locator: Callable[..., Path] = locate_microsoft_edge,
    lock_checker: Callable[[str | Path], bool] = edge_profile_is_locked,
    process_factory: Callable[..., Any] = subprocess.Popen,
    environ: Mapping[str, str] | None = None,
) -> AutomationBrowserSetupResult:
    """Verify a closed profile, or open normal Edge so the user can finish setup."""
    if timeout_seconds <= 0:
        raise ValueError("browser setup timeout must be positive")
    resolved = config.load_automation_settings() if settings is None else settings
    environment = os.environ if environ is None else environ
    ensure_edge_profile_isolated(resolved.edge_profile_dir, environ=environment)
    addons_url = edge_addons_url(resolved.edge_extension_id)

    if lock_checker(resolved.edge_profile_dir):
        return AutomationBrowserSetupResult(
            status=AutomationBrowserSetupStatus.PROFILE_LOCKED,
            profile_dir=resolved.edge_profile_dir,
            reason_code="edge_profile_in_use",
            addons_url=addons_url,
            url=resolved.playlist_url,
        )

    edge_executable = edge_locator(environ=environment)
    factory = downloader_factory or (
        lambda value: EdgeProfileDownloader(
            value,
            edge_executable=edge_executable,
            environ=environment,
        )
    )
    try:
        return _verify_automation_browser(
            resolved,
            timeout_seconds=timeout_seconds,
            downloader_factory=factory,
            discover=discover,
            monotonic=monotonic,
            addons_url=addons_url,
        )
    except (AutomationBrowserSetupError, DownloaderError) as exc:
        if verify_only:
            raise
        return _launch_normal_edge_setup(
            resolved,
            edge_executable=edge_executable,
            addons_url=addons_url,
            reason_code=exc.code,
            process_factory=process_factory,
        )


def edge_addons_url(extension_id: str) -> str:
    return EDGE_ADDONS_URL_TEMPLATE.format(extension_id=extension_id)


def _verify_automation_browser(
    settings: config.AutomationSettings,
    *,
    timeout_seconds: float,
    downloader_factory: Callable[[config.AutomationSettings], Any],
    discover: Callable[[Any, config.AutomationSettings], list[PlaylistVideo]],
    monotonic: Callable[[], float],
    addons_url: str,
) -> AutomationBrowserSetupResult:
    started = monotonic()
    with downloader_factory(settings) as downloader:
        context = getattr(downloader, "context", None)
        if context is None:
            raise AutomationBrowserSetupError(
                "browser_context_missing",
                "Microsoft Edge started without an automation browser context.",
            )
        try:
            page = context.new_page()
        except Exception as exc:
            raise AutomationBrowserSetupError(
                "browser_page_failed",
                f"The automation browser could not create a verification page: {exc}",
            ) from exc
        try:
            try:
                videos = discover(page, settings)
            except Exception as exc:
                raise AutomationBrowserSetupError(
                    "playlist_discovery_failed",
                    f"The latest playlist video could not be discovered: {exc}",
                ) from exc
            if not videos:
                raise AutomationBrowserSetupError(
                    "playlist_empty",
                    "The configured YouTube playlist did not expose a latest video.",
                )
            video = videos[0]
            watch_url = f"https://www.youtube.com/watch?v={video.video_id}"
            try:
                page.goto(
                    watch_url,
                    wait_until="domcontentloaded",
                    timeout=settings.page_wait_seconds * 1000,
                )
            except Exception as exc:
                raise AutomationBrowserSetupError(
                    "watch_page_navigation_failed",
                    f"The latest YouTube watch page could not be opened: {exc}",
                ) from exc

            if youtube_bot_gate_visible(page):
                raise AutomationBrowserSetupError(
                    "youtube_auth_required",
                    "YouTube still requires sign-in in the dedicated Edge profile. Run "
                    "`dkol automate setup-browser`, sign in, and close Edge.",
                )
            wait_for_selector = getattr(page, "wait_for_selector", None)
            if callable(wait_for_selector):
                with suppress(Exception):
                    wait_for_selector(
                        FORMAT_LINK_SELECTOR,
                        state="attached",
                        timeout=max(1, round(timeout_seconds * 1000)),
                    )
            if youtube_bot_gate_visible(page):
                raise AutomationBrowserSetupError(
                    "youtube_auth_required",
                    "YouTube still requires sign-in in the dedicated Edge profile. Run "
                    "`dkol automate setup-browser`, sign in, and close Edge.",
                )
            if not _format_link_ready(page):
                raise AutomationBrowserSetupError(
                    "extension_format_unavailable",
                    "The installed Video downloader extension did not expose a format link "
                    "with href/download attributes on the latest watch page. Open setup, "
                    "confirm DOWNLOAD AS is visible, close Edge, and verify again.",
                )
            extension = getattr(downloader, "extension", None)
            return AutomationBrowserSetupResult(
                video_id=video.video_id,
                title=video.title,
                url=watch_url,
                waited_seconds=max(0.0, monotonic() - started),
                status=AutomationBrowserSetupStatus.READY,
                profile_dir=settings.edge_profile_dir,
                extension_version=str(getattr(extension, "version", "")),
                addons_url=addons_url,
            )
        finally:
            with suppress(Exception):
                page.close()


def _launch_normal_edge_setup(
    settings: config.AutomationSettings,
    *,
    edge_executable: Path,
    addons_url: str,
    reason_code: str,
    process_factory: Callable[..., Any],
) -> AutomationBrowserSetupResult:
    try:
        settings.edge_profile_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise AutomationBrowserSetupError(
            "edge_profile_unavailable",
            f"The dedicated Edge profile directory could not be created: {exc}",
        ) from exc
    argv = [
        str(edge_executable),
        f"--user-data-dir={settings.edge_profile_dir}",
        addons_url,
        settings.playlist_url,
    ]
    try:
        process = process_factory(argv)
    except OSError as exc:
        raise AutomationBrowserSetupError(
            "edge_launch_failed",
            f"Normal Microsoft Edge could not be launched for setup: {exc}",
        ) from exc
    return AutomationBrowserSetupResult(
        status=AutomationBrowserSetupStatus.LAUNCHED,
        profile_dir=settings.edge_profile_dir,
        process_id=getattr(process, "pid", None),
        reason_code=reason_code,
        addons_url=addons_url,
        url=settings.playlist_url,
    )


def _format_link_ready(page: Any) -> bool:
    try:
        return page.query_selector(FORMAT_LINK_SELECTOR) is not None
    except Exception:
        return False


__all__ = [
    "AutomationBrowserSetupError",
    "AutomationBrowserSetupResult",
    "AutomationBrowserSetupStatus",
    "EDGE_ADDONS_URL_TEMPLATE",
    "FORMAT_LINK_SELECTOR",
    "edge_addons_url",
    "setup_automation_browser",
]
