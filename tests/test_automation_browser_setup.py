from __future__ import annotations

from types import SimpleNamespace

import pytest

from distillation_kol import config
from distillation_kol.automation import PlaylistVideo
from distillation_kol.automation.browser_setup import (
    AutomationBrowserSetupError,
    AutomationBrowserSetupStatus,
    FORMAT_LINK_SELECTOR,
    edge_addons_url,
    setup_automation_browser,
)

VIDEO = PlaylistVideo(
    video_id="AAAAAAAAAAA",
    title="Latest update",
    url="https://www.youtube.com/watch?v=AAAAAAAAAAA&list=playlist",
    position=0,
)


def _settings(tmp_path):
    return config.load_automation_settings(
        {
            "DKOL_AUTOMATION_ROOT": str(tmp_path / "automation"),
            "DKOL_AUTOMATION_PAGE_WAIT_SECONDS": "5",
        },
        project_root=tmp_path,
    )


def _edge_executable(tmp_path):
    executable = tmp_path / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"edge")
    return executable


class FakeBody:
    def __init__(self, page):
        self.page = page

    def inner_text(self, **kwargs):
        return "Sign in to confirm you’re not a bot" if self.page.auth_gate else "Latest"


class FakeSetupPage:
    def __init__(self, *, auth_gate=False, format_ready=True):
        self.auth_gate = auth_gate
        self.format_ready = format_ready
        self.goto_call = None
        self.wait_for_selector_calls = []
        self.closed = False

    def goto(self, url, **kwargs):
        self.goto_call = (url, kwargs)

    def locator(self, selector):
        assert selector == "body"
        return FakeBody(self)

    def wait_for_selector(self, selector, **kwargs):
        self.wait_for_selector_calls.append((selector, kwargs))
        return object() if self.format_ready else None

    def query_selector(self, selector):
        assert selector == FORMAT_LINK_SELECTOR
        return object() if self.format_ready else None

    def close(self):
        self.closed = True


class FakeSetupDownloader:
    def __init__(self, page):
        self.page = page
        self.context = self
        self.extension = SimpleNamespace(version="0.9.1")
        self.exited = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.exited = True
        return False

    def new_page(self):
        return self.page


def test_setup_browser_verify_reports_ready_and_closes_playwright_edge(tmp_path):
    settings = _settings(tmp_path)
    page = FakeSetupPage()
    downloader = FakeSetupDownloader(page)
    launches = []

    result = setup_automation_browser(
        settings,
        timeout_seconds=30,
        verify_only=True,
        downloader_factory=lambda resolved: downloader,
        discover=lambda page, resolved: [VIDEO],
        edge_locator=lambda **kwargs: _edge_executable(tmp_path),
        lock_checker=lambda profile: False,
        process_factory=lambda argv: launches.append(argv),
    )

    assert result.status == AutomationBrowserSetupStatus.READY
    assert result.video_id == VIDEO.video_id
    assert result.title == VIDEO.title
    assert result.extension_version == "0.9.1"
    assert result.profile_dir == settings.edge_profile_dir
    assert page.goto_call == (
        f"https://www.youtube.com/watch?v={VIDEO.video_id}",
        {"wait_until": "domcontentloaded", "timeout": 5_000},
    )
    assert page.wait_for_selector_calls == [
        (
            FORMAT_LINK_SELECTOR,
            {"state": "attached", "timeout": 30_000},
        )
    ]
    assert page.closed is True
    assert downloader.exited is True
    assert launches == []


def test_setup_browser_auth_gate_launches_normal_edge_store_and_playlist(tmp_path):
    settings = _settings(tmp_path)
    page = FakeSetupPage(auth_gate=True, format_ready=False)
    downloader = FakeSetupDownloader(page)
    calls = []
    executable = _edge_executable(tmp_path)

    result = setup_automation_browser(
        settings,
        timeout_seconds=30,
        downloader_factory=lambda resolved: downloader,
        discover=lambda page, resolved: [VIDEO],
        edge_locator=lambda **kwargs: executable,
        lock_checker=lambda profile: False,
        process_factory=lambda argv: calls.append(argv) or SimpleNamespace(pid=1234),
    )

    assert result.status == AutomationBrowserSetupStatus.LAUNCHED
    assert result.reason_code == "youtube_auth_required"
    assert result.process_id == 1234
    assert calls == [
        [
            str(executable),
            f"--user-data-dir={settings.edge_profile_dir}",
            edge_addons_url(settings.edge_extension_id),
            settings.playlist_url,
        ]
    ]
    argv = calls[0]
    assert not any("remote-debugging" in arg for arg in argv)
    assert "--enable-automation" not in argv
    assert not any("load-extension" in arg for arg in argv)
    assert page.closed is True
    assert downloader.exited is True


def test_setup_browser_verify_preserves_youtube_auth_gate(tmp_path):
    settings = _settings(tmp_path)
    page = FakeSetupPage(auth_gate=True, format_ready=False)
    downloader = FakeSetupDownloader(page)
    launches = []

    with pytest.raises(AutomationBrowserSetupError) as exc_info:
        setup_automation_browser(
            settings,
            timeout_seconds=30,
            verify_only=True,
            downloader_factory=lambda resolved: downloader,
            discover=lambda page, resolved: [VIDEO],
            edge_locator=lambda **kwargs: _edge_executable(tmp_path),
            lock_checker=lambda profile: False,
            process_factory=lambda argv: launches.append(argv),
        )

    assert exc_info.value.code == "youtube_auth_required"
    assert launches == []
    assert page.closed is True
    assert downloader.exited is True


def test_setup_browser_profile_locked_skips_verification_and_launch(tmp_path):
    settings = _settings(tmp_path)
    calls = []

    result = setup_automation_browser(
        settings,
        timeout_seconds=30,
        verify_only=True,
        downloader_factory=lambda resolved: pytest.fail("must not verify locked profile"),
        edge_locator=lambda **kwargs: pytest.fail("must not locate Edge for locked profile"),
        lock_checker=lambda profile: True,
        process_factory=lambda argv: calls.append(argv),
    )

    assert result.status == AutomationBrowserSetupStatus.PROFILE_LOCKED
    assert result.reason_code == "edge_profile_in_use"
    assert result.profile_dir == settings.edge_profile_dir
    assert calls == []


def test_setup_browser_verify_requires_at_least_one_format_link(tmp_path):
    settings = _settings(tmp_path)
    page = FakeSetupPage(format_ready=False)
    downloader = FakeSetupDownloader(page)

    with pytest.raises(AutomationBrowserSetupError) as exc_info:
        setup_automation_browser(
            settings,
            timeout_seconds=30,
            verify_only=True,
            downloader_factory=lambda resolved: downloader,
            discover=lambda page, resolved: [VIDEO],
            edge_locator=lambda **kwargs: _edge_executable(tmp_path),
            lock_checker=lambda profile: False,
        )

    assert exc_info.value.code == "extension_format_unavailable"
