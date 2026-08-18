from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from distillation_kol import config
from distillation_kol.automation import PlaylistVideo
from distillation_kol.automation import downloader as downloader_module
from distillation_kol.automation.downloader import (
    DEFAULT_MINIMUM_DOWNLOAD_BYTES,
    DownloaderConfigError,
    DownloaderRetryableError,
    EdgeDownloader,
    ExtensionInstallation,
    download_video,
    find_existing_download,
    locate_edge_executable,
    locate_edge_extension,
    poll_for_completed_download,
    sanitize_windows_title,
    select_download_format,
    snapshot_download_directory,
    write_download_diagnostic,
)


VIDEO_ID = "AbCdEfGhI_0"


def _settings(tmp_path, **overrides):
    env = {
        "DKOL_AUTOMATION_ROOT": str(tmp_path / "automation"),
        "DKOL_AUTOMATION_PAGE_WAIT_SECONDS": "5",
        "DKOL_AUTOMATION_SELECTOR_WAIT_SECONDS": "7",
        "DKOL_AUTOMATION_DOWNLOAD_TIMEOUT_SECONDS": "20",
        "DKOL_AUTOMATION_DOWNLOAD_STABLE_SECONDS": "2",
        **overrides,
    }
    return config.load_automation_settings(env, project_root=tmp_path)


def _video(title="Daily: market / update"):
    return PlaylistVideo(
        video_id=VIDEO_ID,
        title=title,
        url=f"https://www.youtube.com/watch?v={VIDEO_ID}&list=ignored",
        position=0,
    )


def _write_manifest(
    directory,
    *,
    version,
    manifest_version=3,
    permissions=("downloads",),
    matches=("https://www.youtube.com/*",),
):
    directory.mkdir(parents=True)
    (directory / "content.js").write_text("// fixture", encoding="utf-8")
    (directory / "manifest.json").write_text(
        json.dumps(
            {
                "name": "Video downloader",
                "version": version,
                "manifest_version": manifest_version,
                "permissions": list(permissions),
                "content_scripts": [
                    {
                        "matches": list(matches),
                        "js": ["content.js"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


def test_edge_path_prefers_program_files_x86_then_program_files(tmp_path):
    x86 = tmp_path / "Program Files (x86)"
    x64 = tmp_path / "Program Files"
    x86_edge = x86 / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    x64_edge = x64 / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    x86_edge.parent.mkdir(parents=True)
    x64_edge.parent.mkdir(parents=True)
    x86_edge.write_bytes(b"edge")
    x64_edge.write_bytes(b"edge")

    located = locate_edge_executable(
        environ={
            "ProgramFiles(x86)": str(x86),
            "ProgramFiles": str(x64),
        },
        registry_reader=lambda: [tmp_path / "registry" / "msedge.exe"],
    )

    assert located == x86_edge


def test_edge_path_uses_registered_app_path_after_standard_paths(tmp_path):
    registered = tmp_path / "registered" / "msedge.exe"
    registered.parent.mkdir()
    registered.write_bytes(b"edge")

    located = locate_edge_executable(
        environ={"ProgramFiles": str(tmp_path / "missing")},
        registry_reader=lambda: [f'"{registered}"'],
    )

    assert located == registered


def test_edge_path_missing_is_explicit_configuration_error(tmp_path):
    with pytest.raises(DownloaderConfigError) as exc_info:
        locate_edge_executable(
            environ={"ProgramFiles": str(tmp_path / "missing")},
            registry_reader=lambda: [],
        )

    assert exc_info.value.code == "edge_not_found"
    assert exc_info.value.retryable is False
    assert "Microsoft Edge" in str(exc_info.value)


def test_extension_selects_highest_numeric_version(tmp_path):
    extension_id = "abcdefghijklmnopabcdefghijklmnop"
    extension_root = tmp_path / extension_id
    _write_manifest(extension_root / "0.9.9_0", version="0.9.9")
    _write_manifest(extension_root / "0.10.0_0", version="0.10.0")
    _write_manifest(extension_root / "not-a-version", version="99.0")

    installation = locate_edge_extension(
        extension_id,
        extension_root=extension_root,
    )

    assert installation.path == extension_root / "0.10.0_0"
    assert installation.version == "0.10.0"
    assert installation.manifest["manifest_version"] == 3


@pytest.mark.parametrize(
    ("manifest_version", "permissions", "matches", "expected"),
    [
        (2, ("downloads",), ("https://www.youtube.com/*",), "Manifest V3"),
        (3, (), ("https://www.youtube.com/*",), "downloads"),
        (3, ("downloads",), ("https://example.com/*",), "YouTube"),
    ],
)
def test_extension_rejects_incompatible_highest_manifest(
    tmp_path,
    manifest_version,
    permissions,
    matches,
    expected,
):
    extension_id = "abcdefghijklmnopabcdefghijklmnop"
    extension_root = tmp_path / extension_id
    _write_manifest(
        extension_root / "1.0.0_0",
        version="1.0.0",
        manifest_version=manifest_version,
        permissions=permissions,
        matches=matches,
    )

    with pytest.raises(DownloaderConfigError) as exc_info:
        locate_edge_extension(extension_id, extension_root=extension_root)

    assert exc_info.value.code == "extension_incompatible"
    assert expected in str(exc_info.value)


def test_extension_rejects_manifest_version_that_does_not_match_directory(tmp_path):
    extension_id = "abcdefghijklmnopabcdefghijklmnop"
    extension_root = tmp_path / extension_id
    _write_manifest(extension_root / "1.2.0_0", version="1.1.0")

    with pytest.raises(DownloaderConfigError) as exc_info:
        locate_edge_extension(extension_id, extension_root=extension_root)

    assert exc_info.value.code == "extension_incompatible"
    assert "directory" in str(exc_info.value)


def test_extension_missing_is_explicit_configuration_error(tmp_path):
    with pytest.raises(DownloaderConfigError) as exc_info:
        locate_edge_extension(
            "abcdefghijklmnopabcdefghijklmnop",
            extension_root=tmp_path / "missing",
        )

    assert exc_info.value.code == "extension_not_found"
    assert "reinstall" in str(exc_info.value).lower()


def test_windows_title_sanitization_removes_invalid_and_reserved_names():
    assert sanitize_windows_title('  A<>:"/\\|?*\x00 title...  ') == "A title"
    assert sanitize_windows_title("CON") == "_CON"
    assert sanitize_windows_title("   ") == "video"
    assert len(sanitize_windows_title("x" * 150)) == 100


def test_existing_download_reuses_only_large_complete_prefixed_mp4(tmp_path):
    (tmp_path / f"{VIDEO_ID}_old.mp4").write_bytes(b"x" * 30)
    (tmp_path / f"{VIDEO_ID}_small.mp4").write_bytes(b"x" * 5)
    incomplete = tmp_path / f"{VIDEO_ID}_unfinished.mp4"
    incomplete.write_bytes(b"x" * 30)
    Path(f"{incomplete}.crdownload").write_bytes(b"partial")
    (tmp_path / f"{VIDEO_ID.swapcase()}_wrong-case.mp4").write_bytes(b"x" * 30)
    (tmp_path / "OtherVideo0_unrelated.mp4").write_bytes(b"x" * 30)

    existing = find_existing_download(
        tmp_path,
        VIDEO_ID,
        minimum_file_size=10,
    )

    assert existing == tmp_path / f"{VIDEO_ID}_old.mp4"


def test_one_shot_download_reuses_existing_file_without_starting_browser(tmp_path):
    settings = _settings(tmp_path)
    existing = tmp_path / f"{VIDEO_ID}_existing.mp4"
    existing.write_bytes(b"x" * 30)

    result = download_video(
        _video(),
        settings,
        download_dir=tmp_path,
        minimum_file_size=10,
        playwright_factory=lambda: pytest.fail("browser must not start"),
    )

    assert result == existing


class FakeElement:
    def __init__(self, on_click=None, *, attributes=None):
        self.clicked = False
        self._on_click = on_click
        self._attributes = attributes or {}

    def click(self):
        self.clicked = True
        if self._on_click is not None:
            self._on_click()

    def get_attribute(self, name):
        return self._attributes.get(name)


class SelectorPage:
    def __init__(self, selectors):
        self.selectors = selectors
        self.wait_calls = []

    def wait_for_selector(self, selector, **kwargs):
        self.wait_calls.append((selector, kwargs))
        return object()

    def query_selector(self, selector):
        return self.selectors.get(selector)


def test_format_selection_prefers_itag18():
    itag18 = FakeElement()
    itag22 = FakeElement()
    page = SelectorPage({"#ytdl_link_18": itag18, "#ytdl_link_22": itag22})

    selector, link = select_download_format(page, timeout_ms=7_000)

    assert selector == "#ytdl_link_18"
    assert link is itag18
    assert page.wait_calls[0][0] == "#ytdl_link_18, #ytdl_link_22"


def test_format_selection_falls_back_to_itag22():
    itag22 = FakeElement()
    page = SelectorPage({"#ytdl_link_22": itag22})

    selector, link = select_download_format(page, timeout_ms=7_000)

    assert selector == "#ytdl_link_22"
    assert link is itag22


def test_format_selection_missing_is_non_retryable_extension_incompatibility():
    page = SelectorPage({})

    with pytest.raises(DownloaderConfigError) as exc_info:
        select_download_format(page, timeout_ms=7_000)

    assert exc_info.value.code == "format_unavailable"
    assert exc_info.value.retryable is False
    assert "itag 18" in str(exc_info.value)
    assert "selectors" in str(exc_info.value)


class FakeClock:
    def __init__(self, on_sleep=None):
        self.value = 0.0
        self.sleep_count = 0
        self.on_sleep = on_sleep

    def monotonic(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds
        self.sleep_count += 1
        if self.on_sleep is not None:
            self.on_sleep(self.sleep_count)


def test_polling_ignores_old_incomplete_small_and_accepts_stable_complete(tmp_path):
    old = tmp_path / "old.mp4"
    old.write_bytes(b"x" * 20)
    before = snapshot_download_directory(tmp_path)
    completed = tmp_path / "new.mp4"
    partial = tmp_path / "new.mp4.crdownload"

    def mutate(sleep_count):
        if sleep_count == 1:
            partial.write_bytes(b"x" * 20)
        elif sleep_count == 2:
            (tmp_path / "small.mp4").write_bytes(b"x" * 5)
        elif sleep_count == 3:
            partial.unlink()
            completed.write_bytes(b"x" * 20)

    clock = FakeClock(mutate)

    result = poll_for_completed_download(
        tmp_path,
        before,
        minimum_file_size=10,
        stable_seconds=2,
        timeout_seconds=10,
        poll_interval_seconds=1,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        expected_filenames=("new.mp4",),
    )

    assert result == completed
    assert result != old
    assert clock.value >= 5


def test_polling_recognizes_an_existing_file_changed_after_click(tmp_path):
    candidate = tmp_path / "changed.mp4"
    candidate.write_bytes(b"x" * 5)
    before = snapshot_download_directory(tmp_path)

    def mutate(sleep_count):
        if sleep_count == 1:
            candidate.write_bytes(b"x" * 20)

    clock = FakeClock(mutate)

    result = poll_for_completed_download(
        tmp_path,
        before,
        minimum_file_size=10,
        stable_seconds=1,
        timeout_seconds=5,
        poll_interval_seconds=1,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        expected_filenames=("changed.mp4",),
    )

    assert result == candidate


def test_polling_ignores_concurrent_unrelated_mp4_and_other_extensions(tmp_path):
    before = snapshot_download_directory(tmp_path)
    expected = tmp_path / "Expected safe title.mp4"
    unrelated_mp4 = tmp_path / "other-video.mp4"
    unrelated_webm = tmp_path / "Expected safe title.webm"

    def mutate(sleep_count):
        if sleep_count == 1:
            unrelated_mp4.write_bytes(b"x" * 30)
        elif sleep_count == 2:
            unrelated_webm.write_bytes(b"x" * 30)
        elif sleep_count == 3:
            expected.write_bytes(b"x" * 30)

    clock = FakeClock(mutate)

    result = poll_for_completed_download(
        tmp_path,
        before,
        minimum_file_size=10,
        stable_seconds=2,
        timeout_seconds=10,
        poll_interval_seconds=1,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        expected_filenames=("../Expected: safe title.mp4",),
    )

    assert result == expected
    assert unrelated_mp4.is_file()
    assert unrelated_webm.is_file()
    assert clock.value >= 5


def test_polling_timeout_is_retryable_and_does_not_return_incomplete(tmp_path):
    before = snapshot_download_directory(tmp_path)
    (tmp_path / "never.mp4.crdownload").write_bytes(b"x" * 30)
    clock = FakeClock()

    with pytest.raises(DownloaderRetryableError) as exc_info:
        poll_for_completed_download(
            tmp_path,
            before,
            minimum_file_size=10,
            stable_seconds=2,
            timeout_seconds=3,
            poll_interval_seconds=1,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            expected_filenames=("never.mp4",),
        )

    assert exc_info.value.code == "download_timeout"
    assert "incomplete" in str(exc_info.value).lower()


class DiagnosticBody:
    def inner_text(self, **kwargs):
        return (
            "api_key=super-secret\n"
            "Cookie: session=session-secret; csrf=csrf-secret; preferences=prefs-secret\n"
            "Set-Cookie: refresh=refresh-secret; Path=/; HttpOnly\n"
            "https://r1.googlevideo.com/videoplayback?signature=signed-value&token=abc "
            + "x" * 2_000
        )


class DiagnosticPage:
    url = f"https://www.youtube.com/watch?v={VIDEO_ID}&signature=do-not-log"

    def screenshot(self, *, path, **kwargs):
        Path(path).write_bytes(b"png")

    def locator(self, selector):
        assert selector == "body"
        return DiagnosticBody()

    def content(self):
        return (
            '<html><body><a id="ytdl_link_18" class="format-link" '
            'href="https://r1.googlevideo.com/videoplayback?signature=dom-secret'
            '&token=dom-token">MP4</a><div id="download-panel"></div></body></html>'
        )


def test_diagnostic_is_bounded_and_redacts_secrets_and_signed_urls(tmp_path):
    artifacts = write_download_diagnostic(
        DiagnosticPage(),
        diagnostics_dir=tmp_path,
        video_id=VIDEO_ID,
        error=RuntimeError("Authorization: Bearer bearer-secret token=query-secret"),
        edge_version="Microsoft Edge 140.0",
        extension_version="0.9.1",
        max_text_chars=700,
    )

    text = artifacts.text_path.read_text(encoding="utf-8")
    assert artifacts.screenshot_path.is_file()
    assert len(text) <= 700
    assert "Microsoft Edge 140.0" in text
    assert "0.9.1" in text
    assert VIDEO_ID in text
    assert f"https://www.youtube.com/watch?v={VIDEO_ID}" in text
    assert "super-secret" not in text
    assert "bearer-secret" not in text
    assert "session-secret" not in text
    assert "csrf-secret" not in text
    assert "prefs-secret" not in text
    assert "refresh-secret" not in text
    assert "signed-value" not in text
    assert "query-secret" not in text
    assert "dom-secret" not in text
    assert "dom-token" not in text
    assert "googlevideo.com/videoplayback?" not in text
    assert "Cookie: <redacted>" in text
    assert "Set-Cookie: <redacted>" in text
    assert 'id="ytdl_link_18"' in text
    assert 'id="download-panel"' in text
    assert "Bounded DOM structure excerpt:" in text
    assert "<redacted>" in text


def test_diagnostic_long_error_cannot_displace_dom_structure(tmp_path):
    artifacts = write_download_diagnostic(
        DiagnosticPage(),
        diagnostics_dir=tmp_path,
        video_id=VIDEO_ID,
        error=RuntimeError("very-long-error-" * 2_000),
        edge_version="Microsoft Edge 140.0",
        extension_version="0.9.1",
        max_text_chars=700,
    )

    text = artifacts.text_path.read_text(encoding="utf-8")
    assert len(text) <= 700
    assert "Bounded DOM structure excerpt:" in text
    assert 'id="ytdl_link_18"' in text
    assert 'id="download-panel"' in text
    assert "very-long-error-" * 20 not in text


class FakePlaywrightManager:
    def __init__(self):
        self.stopped = False
        self.playwright = SimpleNamespace(chromium=object())

    def start(self):
        return self.playwright

    def stop(self):
        self.stopped = True


class FakeContext:
    def __init__(self, page=None):
        self.page = page
        self.closed = False

    def new_page(self):
        return self.page

    def close(self):
        self.closed = True


class FakeDownload:
    def __init__(
        self,
        source,
        *,
        suggested_filename="extension-output.mp4",
        failure=None,
        path_error=None,
    ):
        self.source = Path(source) if source is not None else None
        self.suggested_filename = suggested_filename
        self.failure_message = failure
        self.path_error = path_error
        self.failure_calls = 0
        self.path_calls = 0
        self.save_as_calls = []

    def failure(self):
        self.failure_calls += 1
        return self.failure_message

    def path(self):
        self.path_calls += 1
        if self.path_error is not None:
            raise self.path_error
        return self.source

    def save_as(self, path):
        destination = Path(path)
        self.save_as_calls.append(destination)
        if self.source is None:
            raise RuntimeError("no source")
        destination.write_bytes(self.source.read_bytes())


def test_context_uses_isolated_profile_extension_args_downloads_and_closes(tmp_path):
    settings = _settings(tmp_path)
    edge = tmp_path / "msedge.exe"
    edge.write_bytes(b"edge")
    extension_path = tmp_path / "extension-id" / "0.9.1_0"
    extension_path.mkdir(parents=True)
    extension = ExtensionInstallation(
        path=extension_path,
        version="0.9.1",
        manifest={"manifest_version": 3},
    )
    download_dir = tmp_path / "downloads"
    manager = FakePlaywrightManager()
    context = FakeContext()
    launch_options = {}

    def context_factory(**kwargs):
        launch_options.update(kwargs)
        return context

    with EdgeDownloader(
        settings,
        download_dir=download_dir,
        edge_path=edge,
        extension=extension,
        playwright_factory=lambda: manager,
        context_factory=context_factory,
        edge_version_reader=lambda _: "Microsoft Edge 140.0",
    ) as downloader:
        assert downloader.context is context

    assert launch_options["user_data_dir"] == str(settings.edge_profile_dir)
    assert launch_options["headless"] is False
    assert launch_options["executable_path"] == str(edge)
    assert launch_options["accept_downloads"] is True
    assert launch_options["downloads_path"] == str(download_dir)
    assert f"--disable-extensions-except={extension_path}" in launch_options["args"]
    assert f"--load-extension={extension_path}" in launch_options["args"]
    assert "--no-first-run" in launch_options["args"]
    assert "--no-default-browser-check" in launch_options["args"]
    assert context.closed is True
    assert manager.stopped is True


def test_context_rejects_default_edge_profile(tmp_path):
    local_app_data = tmp_path / "LocalAppData"
    default_profile = (
        local_app_data / "Microsoft" / "Edge" / "User Data" / "Default"
    )
    settings = _settings(
        tmp_path,
        DKOL_AUTOMATION_EDGE_PROFILE_DIR=str(default_profile),
    )

    with pytest.raises(DownloaderConfigError) as exc_info:
        EdgeDownloader(
            settings,
            download_dir=tmp_path / "downloads",
            environ={"LOCALAPPDATA": str(local_app_data)},
        ).__enter__()

    assert exc_info.value.code == "profile_not_isolated"
    assert "Default" in str(exc_info.value)


def test_context_classifies_download_directory_setup_permission_error(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    download_dir = tmp_path / "downloads"
    edge = tmp_path / "msedge.exe"
    edge.write_bytes(b"edge")
    extension_path = tmp_path / "extension-id" / "0.9.1_0"
    extension_path.mkdir(parents=True)
    original_mkdir = Path.mkdir

    def deny_download_directory(self, *args, **kwargs):
        if self == download_dir:
            raise PermissionError("access denied")
        return original_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", deny_download_directory)

    with pytest.raises(DownloaderConfigError) as exc_info:
        EdgeDownloader(
            settings,
            download_dir=download_dir,
            edge_path=edge,
            extension=ExtensionInstallation(extension_path, "0.9.1", {}),
        ).__enter__()

    assert exc_info.value.code == "automation_directory_unavailable"
    assert exc_info.value.retryable is False


def test_context_rejects_existing_unwritable_download_directory(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    edge = tmp_path / "msedge.exe"
    edge.write_bytes(b"edge")
    extension_path = tmp_path / "extension-id" / "0.9.1_0"
    extension_path.mkdir(parents=True)
    original_open = Path.open

    def deny_write_probe(self, *args, **kwargs):
        if self.parent == download_dir and self.name.startswith(".dkol-write-probe-"):
            raise PermissionError("directory is read-only")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_write_probe)

    with pytest.raises(DownloaderConfigError) as exc_info:
        EdgeDownloader(
            settings,
            download_dir=download_dir,
            edge_path=edge,
            extension=ExtensionInstallation(extension_path, "0.9.1", {}),
        ).__enter__()

    assert exc_info.value.code == "download_directory_unwritable"
    assert exc_info.value.retryable is False


class DownloadPage:
    def __init__(
        self,
        download_dir,
        *,
        available=("#ytdl_link_18",),
        anchor_download=None,
        downloaded_filename="extension-output.mp4",
        emit_download_event=True,
        event_download=None,
        write_download_file=True,
    ):
        self.download_dir = download_dir
        self.available = set(available)
        self.downloaded_filename = downloaded_filename
        self.emit_download_event = emit_download_event
        self.event_download = event_download
        self.write_download_file = write_download_file
        self.goto_call = None
        self.wait_calls = []
        self.handlers = {}
        self.closed = False
        self.button = FakeElement()
        self.links = {
            selector: FakeElement(
                lambda selector=selector: self._download(selector),
                attributes={"download": anchor_download},
            )
            for selector in self.available
        }
        self.clicked_format = None
        self.url = "about:blank"

    def goto(self, url, **kwargs):
        self.goto_call = (url, kwargs)
        self.url = url

    def wait_for_selector(self, selector, **kwargs):
        self.wait_calls.append((selector, kwargs))
        if selector == "#ytdl_btn":
            return self.button
        return object()

    def query_selector(self, selector):
        return self.links.get(selector)

    def on(self, event, handler):
        self.handlers[event] = handler

    def remove_listener(self, event, handler):
        if self.handlers.get(event) is handler:
            self.handlers.pop(event)

    def locator(self, selector):
        return DiagnosticBody()

    def content(self):
        return '<html><body><button id="ytdl_btn"></button></body></html>'

    def screenshot(self, *, path, **kwargs):
        Path(path).write_bytes(b"png")

    def close(self):
        self.closed = True

    def _download(self, selector):
        self.clicked_format = selector
        self.download_dir.mkdir(parents=True, exist_ok=True)
        downloaded = self.download_dir / self.downloaded_filename
        if self.write_download_file:
            downloaded.write_bytes(b"x" * 30)
        handler = self.handlers.get("download")
        if handler is not None and self.emit_download_event:
            handler(
                self.event_download
                or FakeDownload(
                    downloaded,
                    suggested_filename=self.downloaded_filename,
                )
            )


def _download_from_test_page(tmp_path, page, *, clock=None):
    settings = _settings(tmp_path)
    edge = tmp_path / "msedge.exe"
    edge.write_bytes(b"edge")
    extension_path = tmp_path / "extension-id" / "0.9.1_0"
    extension_path.mkdir(parents=True, exist_ok=True)
    manager = FakePlaywrightManager()
    context = FakeContext(page)
    options = {}
    if clock is not None:
        options.update(monotonic=clock.monotonic, sleep=clock.sleep)

    with EdgeDownloader(
        settings,
        download_dir=page.download_dir,
        minimum_file_size=10,
        edge_path=edge,
        extension=ExtensionInstallation(extension_path, "0.9.1", {}),
        playwright_factory=lambda: manager,
        context_factory=lambda **kwargs: context,
        **options,
    ) as downloader:
        return downloader.download(_video())


def test_downloader_consumes_guid_event_path_without_directory_polling(
    tmp_path,
    monkeypatch,
):
    download_dir = tmp_path / "downloads"
    event_source = tmp_path / "playwright-artifacts" / "6d54a77d8dbd4bd0"
    event_source.parent.mkdir()
    event_source.write_bytes(b"x" * 30)
    event_download = FakeDownload(
        event_source,
        suggested_filename="selected-format.mp4",
    )
    page = DownloadPage(
        download_dir,
        event_download=event_download,
        write_download_file=False,
    )
    monkeypatch.setattr(
        downloader_module,
        "poll_for_completed_download",
        lambda *args, **kwargs: pytest.fail("event-backed download must not poll"),
    )

    result = _download_from_test_page(tmp_path, page)

    assert result == download_dir / f"{VIDEO_ID}_Daily market update.mp4"
    assert result.read_bytes() == b"x" * 30
    assert event_download.failure_calls == 1
    assert event_download.path_calls == 1
    assert not event_source.exists()


def test_downloader_uses_save_as_when_event_path_is_unavailable(tmp_path):
    download_dir = tmp_path / "downloads"
    event_source = tmp_path / "playwright-artifacts" / "remote-download"
    event_source.parent.mkdir()
    event_source.write_bytes(b"x" * 30)
    event_download = FakeDownload(
        event_source,
        suggested_filename="selected-format.mp4",
        path_error=RuntimeError("path is unavailable for remote browser"),
    )
    page = DownloadPage(
        download_dir,
        event_download=event_download,
        write_download_file=False,
    )

    result = _download_from_test_page(tmp_path, page)

    assert result == download_dir / f"{VIDEO_ID}_Daily market update.mp4"
    assert result.read_bytes() == b"x" * 30
    assert len(event_download.save_as_calls) == 1
    assert event_download.save_as_calls[0].parent == download_dir
    assert event_download.save_as_calls[0].suffix == ".mp4"


@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [
        ("canceled", "download_cancelled"),
        ("net::ERR_CONNECTION_RESET", "download_event_failed"),
    ],
)
def test_downloader_handles_failed_or_cancelled_event_explicitly(
    tmp_path,
    monkeypatch,
    failure,
    expected_code,
):
    download_dir = tmp_path / "downloads"
    event_download = FakeDownload(
        None,
        suggested_filename="selected-format.mp4",
        failure=failure,
    )
    page = DownloadPage(
        download_dir,
        event_download=event_download,
        write_download_file=False,
    )
    monkeypatch.setattr(
        downloader_module,
        "poll_for_completed_download",
        lambda *args, **kwargs: pytest.fail("failed event must not poll"),
    )

    with pytest.raises(DownloaderRetryableError) as exc_info:
        _download_from_test_page(tmp_path, page)

    assert exc_info.value.code == expected_code
    assert exc_info.value.retryable is True
    assert event_download.path_calls == 0


def test_downloader_rejects_non_mp4_event_suggestion(tmp_path):
    download_dir = tmp_path / "downloads"
    event_source = tmp_path / "playwright-artifacts" / "guid"
    event_source.parent.mkdir()
    event_source.write_bytes(b"x" * 30)
    page = DownloadPage(
        download_dir,
        event_download=FakeDownload(
            event_source,
            suggested_filename="unexpected.webm",
        ),
        write_download_file=False,
    )

    with pytest.raises(DownloaderConfigError) as exc_info:
        _download_from_test_page(tmp_path, page)

    assert exc_info.value.code == "extension_incompatible"
    assert exc_info.value.retryable is False
    assert event_source.is_file()


def test_downloader_rejects_undersized_event_path(tmp_path):
    download_dir = tmp_path / "downloads"
    event_source = tmp_path / "playwright-artifacts" / "guid"
    event_source.parent.mkdir()
    event_source.write_bytes(b"x" * 5)
    page = DownloadPage(
        download_dir,
        event_download=FakeDownload(
            event_source,
            suggested_filename="selected-format.mp4",
        ),
        write_download_file=False,
    )

    with pytest.raises(DownloaderRetryableError) as exc_info:
        _download_from_test_page(tmp_path, page)

    assert exc_info.value.code == "download_incomplete"
    assert event_source.is_file()


def test_downloader_consumes_event_that_arrives_during_polling_fallback(tmp_path):
    download_dir = tmp_path / "downloads"
    event_source = tmp_path / "playwright-artifacts" / "late-guid"
    event_source.parent.mkdir()
    event_source.write_bytes(b"x" * 30)
    event_download = FakeDownload(
        event_source,
        suggested_filename="selected-format.mp4",
    )
    page = DownloadPage(
        download_dir,
        emit_download_event=False,
        write_download_file=False,
    )

    def emit_event(sleep_count):
        if sleep_count == 1:
            page.handlers["download"](event_download)

    clock = FakeClock(emit_event)

    result = _download_from_test_page(tmp_path, page, clock=clock)

    assert result == download_dir / f"{VIDEO_ID}_Daily market update.mp4"
    assert event_download.failure_calls == 1
    assert event_download.path_calls == 1
    assert clock.sleep_count == 1


def test_downloader_navigates_standard_url_downloads_and_atomically_names_file(tmp_path):
    settings = _settings(tmp_path)
    download_dir = tmp_path / "downloads"
    page = DownloadPage(download_dir)
    context = FakeContext(page)
    manager = FakePlaywrightManager()
    edge = tmp_path / "msedge.exe"
    edge.write_bytes(b"edge")
    extension_path = tmp_path / "extension-id" / "0.9.1_0"
    extension_path.mkdir(parents=True)
    extension = ExtensionInstallation(extension_path, "0.9.1", {})
    clock = FakeClock()

    with EdgeDownloader(
        settings,
        download_dir=download_dir,
        minimum_file_size=10,
        edge_path=edge,
        extension=extension,
        playwright_factory=lambda: manager,
        context_factory=lambda **kwargs: context,
        edge_version_reader=lambda _: "Microsoft Edge 140.0",
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    ) as downloader:
        result = downloader.download(_video())

    assert page.goto_call == (
        f"https://www.youtube.com/watch?v={VIDEO_ID}",
        {"wait_until": "domcontentloaded", "timeout": 5_000},
    )
    assert page.wait_calls[0] == (
        "#ytdl_btn",
        {"state": "visible", "timeout": 7_000},
    )
    assert page.button.clicked is True
    assert page.clicked_format == "#ytdl_link_18"
    assert result == download_dir / f"{VIDEO_ID}_Daily market update.mp4"
    assert result.read_bytes() == b"x" * 30
    assert not (download_dir / "extension-output.mp4").exists()
    assert page.closed is True


def test_downloader_trusts_anchor_download_filename_without_download_event(tmp_path):
    settings = _settings(tmp_path)
    download_dir = tmp_path / "downloads"
    page = DownloadPage(
        download_dir,
        anchor_download="../anchor: output.mp4",
        downloaded_filename="anchor output.mp4",
        emit_download_event=False,
    )
    context = FakeContext(page)
    manager = FakePlaywrightManager()
    edge = tmp_path / "msedge.exe"
    edge.write_bytes(b"edge")
    extension_path = tmp_path / "extension-id" / "0.9.1_0"
    extension_path.mkdir(parents=True)
    clock = FakeClock()

    with EdgeDownloader(
        settings,
        download_dir=download_dir,
        minimum_file_size=10,
        edge_path=edge,
        extension=ExtensionInstallation(extension_path, "0.9.1", {}),
        playwright_factory=lambda: manager,
        context_factory=lambda **kwargs: context,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    ) as downloader:
        result = downloader.download(_video())

    assert result == download_dir / f"{VIDEO_ID}_Daily market update.mp4"
    assert not (download_dir / "anchor output.mp4").exists()


def test_downloader_accepts_narrow_sanitized_title_candidate(tmp_path):
    settings = _settings(tmp_path)
    download_dir = tmp_path / "downloads"
    page = DownloadPage(
        download_dir,
        downloaded_filename="Daily market update.mp4",
        emit_download_event=False,
    )
    context = FakeContext(page)
    manager = FakePlaywrightManager()
    edge = tmp_path / "msedge.exe"
    edge.write_bytes(b"edge")
    extension_path = tmp_path / "extension-id" / "0.9.1_0"
    extension_path.mkdir(parents=True)
    clock = FakeClock()

    with EdgeDownloader(
        settings,
        download_dir=download_dir,
        minimum_file_size=10,
        edge_path=edge,
        extension=ExtensionInstallation(extension_path, "0.9.1", {}),
        playwright_factory=lambda: manager,
        context_factory=lambda **kwargs: context,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    ) as downloader:
        result = downloader.download(_video())

    assert result == download_dir / f"{VIDEO_ID}_Daily market update.mp4"


def test_downloader_format_failure_writes_diagnostics(tmp_path):
    settings = _settings(tmp_path)
    download_dir = tmp_path / "downloads"
    page = DownloadPage(download_dir, available=())
    context = FakeContext(page)
    manager = FakePlaywrightManager()
    edge = tmp_path / "msedge.exe"
    edge.write_bytes(b"edge")
    extension_path = tmp_path / "extension-id" / "0.9.1_0"
    extension_path.mkdir(parents=True)

    with EdgeDownloader(
        settings,
        download_dir=download_dir,
        minimum_file_size=10,
        edge_path=edge,
        extension=ExtensionInstallation(extension_path, "0.9.1", {}),
        playwright_factory=lambda: manager,
        context_factory=lambda **kwargs: context,
        edge_version_reader=lambda _: "Microsoft Edge 140.0",
    ) as downloader:
        with pytest.raises(DownloaderConfigError) as exc_info:
            downloader.download(_video())

    assert exc_info.value.code == "format_unavailable"
    assert exc_info.value.retryable is False
    diagnostics = list(settings.diagnostics_dir.glob(f"*_{VIDEO_ID}_download.*"))
    assert {path.suffix for path in diagnostics} == {".png", ".txt"}


def test_finalize_rejects_non_mp4_without_renaming_it(tmp_path):
    source = tmp_path / "extension-output.webm"
    source.write_bytes(b"x" * 30)

    with pytest.raises(DownloaderRetryableError) as exc_info:
        downloader_module._atomic_finalize_download(
            source,
            tmp_path,
            _video(),
            minimum_file_size=10,
        )

    assert exc_info.value.code == "download_incomplete"
    assert source.is_file()
    assert not (tmp_path / f"{VIDEO_ID}_Daily market update.mp4").exists()


@pytest.mark.parametrize(
    "replace_error",
    [
        PermissionError("access denied"),
        OSError(18, "invalid cross-device link"),
        OSError(5, "device I/O error"),
    ],
)
def test_finalize_move_errors_are_non_retryable_filesystem_errors(
    tmp_path,
    monkeypatch,
    replace_error,
):
    source = tmp_path / "extension-output.mp4"
    source.write_bytes(b"x" * 30)
    target = tmp_path / f"{VIDEO_ID}_Daily market update.mp4"

    def deny_replace(source_path, target_path):
        raise replace_error

    monkeypatch.setattr(downloader_module.os, "replace", deny_replace)

    with pytest.raises(DownloaderConfigError) as exc_info:
        downloader_module._atomic_finalize_download(
            source,
            tmp_path,
            _video(),
            minimum_file_size=10,
        )

    assert exc_info.value.code == "download_directory_unwritable"
    assert exc_info.value.retryable is False
    assert str(source) in str(exc_info.value)
    assert str(target) in str(exc_info.value)
    assert source.is_file()


def test_finalize_source_stat_oserror_is_non_retryable_filesystem_error(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "extension-output.mp4"
    source.write_bytes(b"x" * 30)
    original_stat = type(source).stat

    def fail_source_stat(path, *args, **kwargs):
        if path == source:
            raise OSError(5, "device I/O error")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(type(source), "stat", fail_source_stat)

    with pytest.raises(DownloaderConfigError) as exc_info:
        downloader_module._atomic_finalize_download(
            source,
            tmp_path,
            _video(),
            minimum_file_size=10,
        )

    assert exc_info.value.code == "download_directory_unwritable"
    assert exc_info.value.retryable is False
    assert str(source) in str(exc_info.value)
    assert "finalization" in str(exc_info.value)


def test_persistent_finalize_collision_is_non_retryable_filesystem_error(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "extension-output.mp4"
    source.write_bytes(b"x" * 30)
    base = tmp_path / f"{VIDEO_ID}_Daily market update.mp4"
    base.write_bytes(b"")
    base.with_name(f"{base.stem} (2).mp4").write_bytes(b"")
    monkeypatch.setattr(downloader_module, "_MAX_FINALIZE_COLLISIONS", 2)

    with pytest.raises(DownloaderConfigError) as exc_info:
        downloader_module._atomic_finalize_download(
            source,
            tmp_path,
            _video(),
            minimum_file_size=10,
        )

    assert exc_info.value.code == "download_destination_collision"
    assert exc_info.value.retryable is False
    assert source.is_file()


def test_default_minimum_download_size_is_one_megabyte():
    assert DEFAULT_MINIMUM_DOWNLOAD_BYTES == 1024 * 1024
