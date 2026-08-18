from __future__ import annotations

from distillation_kol import config
from distillation_kol.automation import PlaylistVideo
from distillation_kol.automation.browser_setup import (
    AutomationBrowserSetupError,
    FORMAT_LINK_SELECTOR,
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


class FakeClock:
    def __init__(self):
        self.value = 0.0

    def monotonic(self):
        return self.value


class FakeBody:
    def __init__(self, page):
        self.page = page

    def inner_text(self, **kwargs):
        return (
            "Sign in to confirm you’re not a bot"
            if self.page.gate_visible
            else "Latest update"
        )


class FakeSetupPage:
    def __init__(self, clock, states):
        self.clock = clock
        self.states = list(states)
        self.state_index = 0
        self.goto_call = None
        self.wait_calls = []
        self.closed = False

    @property
    def gate_visible(self):
        return self.states[self.state_index][0]

    @property
    def format_ready(self):
        return self.states[self.state_index][1]

    def goto(self, url, **kwargs):
        self.goto_call = (url, kwargs)

    def locator(self, selector):
        assert selector == "body"
        return FakeBody(self)

    def query_selector(self, selector):
        assert selector == FORMAT_LINK_SELECTOR
        return object() if self.format_ready else None

    def wait_for_timeout(self, timeout_ms):
        self.wait_calls.append(timeout_ms)
        self.clock.value += timeout_ms / 1000
        if self.state_index + 1 < len(self.states):
            self.state_index += 1

    def close(self):
        self.closed = True


class FakeSetupDownloader:
    def __init__(self, page):
        self.page = page
        self.context = self
        self.exited = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.exited = True
        return False

    def new_page(self):
        return self.page


def _run_setup(tmp_path, states, *, timeout_seconds=3):
    settings = _settings(tmp_path)
    clock = FakeClock()
    page = FakeSetupPage(clock, states)
    downloader = FakeSetupDownloader(page)
    result = setup_automation_browser(
        settings,
        timeout_seconds=timeout_seconds,
        downloader_factory=lambda resolved: downloader,
        discover=lambda page, resolved: [VIDEO],
        monotonic=clock.monotonic,
    )
    return result, page, downloader


def test_setup_browser_returns_immediately_when_already_authenticated(tmp_path):
    result, page, downloader = _run_setup(tmp_path, [(False, True)])

    assert result.video_id == VIDEO.video_id
    assert result.title == VIDEO.title
    assert result.url == f"https://www.youtube.com/watch?v={VIDEO.video_id}"
    assert result.waited_seconds == 0
    assert page.wait_calls == []
    assert page.goto_call == (
        result.url,
        {"wait_until": "domcontentloaded", "timeout": 5_000},
    )
    assert page.closed is True
    assert downloader.exited is True


def test_setup_browser_waits_through_login_transition_with_playwright_timeout(
    tmp_path,
):
    result, page, downloader = _run_setup(
        tmp_path,
        [(True, False), (False, False), (False, True)],
    )

    assert result.video_id == VIDEO.video_id
    assert result.waited_seconds == 2
    assert page.wait_calls == [1_000, 1_000]
    assert page.closed is True
    assert downloader.exited is True


def test_setup_browser_timeout_is_typed_and_closes_everything(tmp_path):
    settings = _settings(tmp_path)
    clock = FakeClock()
    page = FakeSetupPage(clock, [(True, False)])
    downloader = FakeSetupDownloader(page)

    try:
        setup_automation_browser(
            settings,
            timeout_seconds=2.5,
            downloader_factory=lambda resolved: downloader,
            discover=lambda page, resolved: [VIDEO],
            monotonic=clock.monotonic,
        )
    except AutomationBrowserSetupError as error:
        assert error.code == "youtube_auth_timeout"
        assert error.retryable is False
        assert "one-time sign-in" in str(error)
    else:
        raise AssertionError("setup_automation_browser did not time out")

    assert page.wait_calls == [1_000, 1_000, 500]
    assert page.closed is True
    assert downloader.exited is True
