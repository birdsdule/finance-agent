"""Interactive one-time setup for the dedicated YouTube automation profile."""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from .. import config
from . import PlaylistVideo
from .downloader import ChromiumExtensionDownloader, youtube_bot_gate_visible
from .playlist import discover_playlist_videos

FORMAT_LINK_SELECTOR = 'a[id^="ytdl_link_"][href][download]'
SETUP_POLL_INTERVAL_SECONDS = 1.0


@dataclass(frozen=True, slots=True)
class AutomationBrowserSetupResult:
    video_id: str
    title: str
    url: str
    waited_seconds: float


class AutomationBrowserSetupError(RuntimeError):
    """An expected interactive browser setup failure."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.retryable = False
        super().__init__(message)


def setup_automation_browser(
    settings: config.AutomationSettings | None = None,
    *,
    timeout_seconds: float,
    downloader_factory: Callable[[config.AutomationSettings], Any] | None = None,
    discover: Callable[
        [Any, config.AutomationSettings], list[PlaylistVideo]
    ] = discover_playlist_videos,
    monotonic: Callable[[], float] = time.monotonic,
) -> AutomationBrowserSetupResult:
    """Keep the visible dedicated profile open until YouTube and the extension are ready."""
    if timeout_seconds <= 0:
        raise ValueError("browser setup timeout must be positive")
    resolved = config.load_automation_settings() if settings is None else settings
    factory = downloader_factory or ChromiumExtensionDownloader

    with factory(resolved) as downloader:
        context = getattr(downloader, "context", None)
        if context is None:
            raise AutomationBrowserSetupError(
                "browser_context_missing",
                "Chromium started without an automation browser context.",
            )
        try:
            page = context.new_page()
        except Exception as exc:
            raise AutomationBrowserSetupError(
                "browser_page_failed",
                f"The automation browser could not create a setup page: {exc}",
            ) from exc
        try:
            try:
                videos = discover(page, resolved)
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
                    timeout=resolved.page_wait_seconds * 1000,
                )
            except Exception as exc:
                raise AutomationBrowserSetupError(
                    "watch_page_navigation_failed",
                    f"The latest YouTube watch page could not be opened: {exc}",
                ) from exc

            started = monotonic()
            deadline = started + timeout_seconds
            while True:
                gate_visible = youtube_bot_gate_visible(page)
                if not gate_visible and _format_link_ready(page):
                    return AutomationBrowserSetupResult(
                        video_id=video.video_id,
                        title=video.title,
                        url=watch_url,
                        waited_seconds=max(0.0, monotonic() - started),
                    )

                remaining = deadline - monotonic()
                if remaining <= 0:
                    if gate_visible:
                        raise AutomationBrowserSetupError(
                            "youtube_auth_timeout",
                            "YouTube still shows its bot confirmation gate. Complete the "
                            "one-time sign-in in the visible automation browser and run "
                            "`dkol automate setup-browser` again.",
                        )
                    raise AutomationBrowserSetupError(
                        "extension_format_timeout",
                        "YouTube authentication succeeded, but the Video downloader "
                        "extension did not expose a format link with href/download "
                        "attributes before the setup timeout.",
                    )
                page.wait_for_timeout(
                    max(
                        1,
                        round(
                            min(SETUP_POLL_INTERVAL_SECONDS, remaining) * 1000
                        ),
                    )
                )
        finally:
            with suppress(Exception):
                page.close()


def _format_link_ready(page: Any) -> bool:
    try:
        return page.query_selector(FORMAT_LINK_SELECTOR) is not None
    except Exception:
        return False


__all__ = [
    "AutomationBrowserSetupError",
    "AutomationBrowserSetupResult",
    "FORMAT_LINK_SELECTOR",
    "setup_automation_browser",
]
