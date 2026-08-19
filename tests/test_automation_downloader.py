from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from distillation_kol import config
from distillation_kol.automation import PlaylistVideo
from distillation_kol.automation import downloader as downloader_module
from distillation_kol.automation.downloader import (
    ChromiumExtensionDownloader,
    DEFAULT_MINIMUM_DOWNLOAD_BYTES,
    DownloaderConfigError,
    DownloaderErrorCategory,
    DownloaderRetryableError,
    EdgeDownloader,
    EdgeProfileDownloader,
    ExtensionInstallation,
    download_video,
    extension_download_filename,
    find_existing_download,
    locate_edge_extension,
    locate_microsoft_edge,
    poll_for_completed_download,
    sanitize_windows_title,
    select_download_format,
    snapshot_download_directory,
    write_download_diagnostic,
)


VIDEO_ID = "AbCdEfGhI_0"
ANONYMOUS_NAME = "016a405b-1349-4608-af04-166f53279f2f"


def _mp4_bytes(*, brand=b"mp42", payload_size=32):
    return (
        b"\x00\x00\x00\x18ftyp"
        + brand
        + b"\x00\x00\x00\x00isommp42"
        + b"x" * payload_size
    )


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


def _edge_executable(tmp_path):
    executable = tmp_path / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.write_bytes(b"edge")
    return executable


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
    (directory / "background.js").write_text("// fixture", encoding="utf-8")
    (directory / "manifest.json").write_text(
        json.dumps(
            {
                "name": "Video downloader",
                "version": version,
                "manifest_version": manifest_version,
                "key": "fixture-key",
                "background": {"service_worker": "background.js"},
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


def test_edge_downloader_remains_a_compatibility_alias():
    assert EdgeDownloader is EdgeProfileDownloader
    assert ChromiumExtensionDownloader is EdgeProfileDownloader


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


def test_extension_is_discovered_only_in_dedicated_edge_profile(tmp_path):
    extension_id = "abcdefghijklmnopabcdefghijklmnop"
    profile_dir = tmp_path / "edge-profile"
    version_dir = profile_dir / "Default" / "Extensions" / extension_id / "0.9.1_0"
    _write_manifest(version_dir, version="0.9.1")

    installation = locate_edge_extension(extension_id, profile_dir=profile_dir)

    assert installation.path == version_dir
    assert installation.version == "0.9.1"


def test_edge_locator_prefers_valid_standard_program_files_install(tmp_path):
    program_files = tmp_path / "Program Files (x86)"
    executable = (
        program_files / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    )
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"edge")

    located = locate_microsoft_edge(
        environ={"ProgramFiles(x86)": str(program_files)},
        app_paths_reader=lambda: (),
    )

    assert located == executable.resolve()


def test_edge_locator_uses_valid_app_paths_and_rejects_wrong_binary_name(tmp_path):
    wrong = tmp_path / "browser.exe"
    wrong.write_bytes(b"wrong")
    executable = tmp_path / "registered" / "msedge.exe"
    executable.parent.mkdir()
    executable.write_bytes(b"edge")

    located = locate_microsoft_edge(
        environ={},
        app_paths_reader=lambda: (wrong, executable),
    )

    assert located == executable.resolve()


def test_edge_locator_reports_missing_system_edge(tmp_path):
    missing = tmp_path / "missing" / "msedge.exe"

    with pytest.raises(DownloaderConfigError) as exc_info:
        locate_microsoft_edge(
            environ={},
            app_paths_reader=lambda: (missing,),
        )

    assert exc_info.value.code == "edge_not_installed"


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


def test_store_installed_extension_does_not_require_manifest_key(tmp_path):
    extension_id = "abcdefghijklmnopabcdefghijklmnop"
    version_dir = tmp_path / extension_id / "1.0.0_0"
    _write_manifest(version_dir, version="1.0.0")
    manifest_path = version_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("key")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    installation = locate_edge_extension(
        extension_id,
        extension_root=version_dir.parent,
    )

    assert installation.version == "1.0.0"


def test_extension_requires_background_service_worker(tmp_path):
    extension_id = "abcdefghijklmnopabcdefghijklmnop"
    version_dir = tmp_path / extension_id / "1.0.0_0"
    _write_manifest(version_dir, version="1.0.0")
    manifest_path = version_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["background"] = {"service_worker": "missing.js"}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(DownloaderConfigError) as exc_info:
        locate_edge_extension(extension_id, extension_root=version_dir.parent)

    assert exc_info.value.code == "extension_incompatible"
    assert "service worker" in str(exc_info.value)


def test_extension_missing_is_explicit_configuration_error(tmp_path):
    with pytest.raises(DownloaderConfigError) as exc_info:
        locate_edge_extension(
            "abcdefghijklmnopabcdefghijklmnop",
            extension_root=tmp_path / "missing",
        )

    assert exc_info.value.code == "extension_not_installed"
    assert "setup-browser" in str(exc_info.value)


def test_windows_title_sanitization_removes_invalid_and_reserved_names():
    assert sanitize_windows_title('  A<>:"/\\|?*\x00 title...  ') == "A title"
    assert sanitize_windows_title("CON") == "_CON"
    assert sanitize_windows_title("   ") == "video"
    assert len(sanitize_windows_title("x" * 150)) == 100


def test_extension_filename_matches_installed_091_windows_pipeline():
    assert extension_download_filename(
        "  Macro #1 & Tech @ Close... - YouTube  "
    ) == "Macro 1 - Tech - Close.mp4"
    assert extension_download_filename('Rates: "A/B" | outlook?.') == (
        "Rates AB outlook.mp4"
    )
    assert len(extension_download_filename("x" * 300)) == 240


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


def test_youtube_auth_gate_takes_precedence_over_format_unavailable():
    page = SelectorPage({"#ytdl_link_18": FakeElement()})
    page.locator = lambda selector: SimpleNamespace(
        inner_text=lambda **kwargs: "Sign in to confirm you’re not a bot"
    )

    with pytest.raises(DownloaderConfigError) as exc_info:
        select_download_format(page, timeout_ms=7_000)

    assert exc_info.value.code == "youtube_auth_required"
    assert exc_info.value.retryable is False
    assert "dkol automate setup-browser" in str(exc_info.value)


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
        wait=clock.sleep,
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
        wait=clock.sleep,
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
        wait=clock.sleep,
        expected_filenames=("Expected safe title.mp4",),
    )

    assert result == expected
    assert unrelated_mp4.is_file()
    assert unrelated_webm.is_file()
    assert clock.value >= 5


@pytest.mark.parametrize("suffix", ["", " (1)", " (2)", " (99)"])
def test_polling_accepts_only_exact_or_chrome_uniquify_filename(tmp_path, suffix):
    before = snapshot_download_directory(tmp_path)
    candidate = tmp_path / f"Macro 1 - Tech - Close{suffix}.mp4"
    candidate.write_bytes(b"x" * 30)
    clock = FakeClock()

    result = poll_for_completed_download(
        tmp_path,
        before,
        minimum_file_size=10,
        stable_seconds=1,
        timeout_seconds=3,
        monotonic=clock.monotonic,
        wait=clock.sleep,
        expected_filenames=("Macro 1 - Tech - Close.mp4",),
    )

    assert result == candidate


def test_polling_waits_when_two_stable_controlled_candidates_are_ambiguous(tmp_path):
    before = snapshot_download_directory(tmp_path)
    exact = tmp_path / "Same title.mp4"
    uniquified = tmp_path / "Same title (1).mp4"
    exact.write_bytes(b"x" * 30)
    uniquified.write_bytes(b"x" * 30)

    def mutate(sleep_count):
        if sleep_count == 2:
            uniquified.unlink()

    clock = FakeClock(mutate)

    result = poll_for_completed_download(
        tmp_path,
        before,
        minimum_file_size=10,
        stable_seconds=1,
        timeout_seconds=4,
        poll_interval_seconds=1,
        monotonic=clock.monotonic,
        wait=clock.sleep,
        expected_filenames=("Same title.mp4",),
    )

    assert result == exact
    assert clock.value == 2


def test_polling_selects_stable_candidate_when_controlled_peer_is_incomplete(tmp_path):
    before = snapshot_download_directory(tmp_path)
    exact = tmp_path / "Same title.mp4"
    incomplete = tmp_path / "Same title (1).mp4"
    exact.write_bytes(b"x" * 30)
    incomplete.write_bytes(b"x" * 30)
    (tmp_path / "Same title (1).mp4.crdownload").write_bytes(b"x" * 10)
    clock = FakeClock()

    result = poll_for_completed_download(
        tmp_path,
        before,
        minimum_file_size=10,
        stable_seconds=1,
        timeout_seconds=3,
        poll_interval_seconds=1,
        monotonic=clock.monotonic,
        wait=clock.sleep,
        expected_filenames=("Same title.mp4",),
    )

    assert result == exact
    assert clock.value == 1


def test_polling_persistent_ambiguity_is_retryable_and_lists_safe_filenames(tmp_path):
    before = snapshot_download_directory(tmp_path)
    exact = tmp_path / "Same title.mp4"
    uniquified = tmp_path / "Same title (1).mp4"
    exact.write_bytes(b"x" * 30)
    uniquified.write_bytes(b"x" * 30)
    clock = FakeClock()

    with pytest.raises(DownloaderRetryableError) as exc_info:
        poll_for_completed_download(
            tmp_path,
            before,
            minimum_file_size=10,
            stable_seconds=1,
            timeout_seconds=3,
            poll_interval_seconds=1,
            monotonic=clock.monotonic,
            wait=clock.sleep,
            expected_filenames=("Same title.mp4",),
        )

    error = exc_info.value
    message = str(error)
    assert error.code == "download_ambiguous"
    assert error.category is DownloaderErrorCategory.RETRYABLE
    assert error.retryable is True
    assert clock.value == 3
    assert exact.name in message
    assert uniquified.name in message
    assert str(tmp_path) not in message
    assert "http" not in message.casefold()


def test_polling_rejects_uncontrolled_filename_variant(tmp_path):
    before = snapshot_download_directory(tmp_path)
    (tmp_path / "Macro 1 - Tech - Close copy.mp4").write_bytes(b"x" * 30)
    clock = FakeClock()

    with pytest.raises(DownloaderRetryableError) as exc_info:
        poll_for_completed_download(
            tmp_path,
            before,
            minimum_file_size=10,
            stable_seconds=1,
            timeout_seconds=2,
            monotonic=clock.monotonic,
            wait=clock.sleep,
            expected_filenames=("Macro 1 - Tech - Close.mp4",),
        )

    assert exc_info.value.code == "download_timeout"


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
            wait=clock.sleep,
            expected_filenames=("never.mp4",),
        )

    assert exc_info.value.code == "download_timeout"
    assert "incomplete" in str(exc_info.value).lower()


def test_polling_accepts_one_stable_anonymous_mp4_immediately(tmp_path):
    before = snapshot_download_directory(tmp_path)
    candidate = tmp_path / ANONYMOUS_NAME
    candidate.write_bytes(_mp4_bytes())
    clock = FakeClock()

    result = poll_for_completed_download(
        tmp_path,
        before,
        minimum_file_size=10,
        stable_seconds=1,
        timeout_seconds=30 * 60,
        poll_interval_seconds=1,
        monotonic=clock.monotonic,
        wait=clock.sleep,
        expected_filenames=("Expected title.mp4",),
    )

    assert result == candidate
    assert clock.value == 1


def test_polling_accepts_anonymous_mp4_changed_after_snapshot(tmp_path):
    candidate = tmp_path / ANONYMOUS_NAME
    candidate.write_bytes(b"old")
    before = snapshot_download_directory(tmp_path)

    def mutate(sleep_count):
        if sleep_count == 1:
            candidate.write_bytes(_mp4_bytes())

    clock = FakeClock(mutate)
    result = poll_for_completed_download(
        tmp_path,
        before,
        minimum_file_size=10,
        stable_seconds=1,
        timeout_seconds=5,
        poll_interval_seconds=1,
        monotonic=clock.monotonic,
        wait=clock.sleep,
    )

    assert result == candidate
    assert clock.value == 2


@pytest.mark.parametrize(
    ("payload", "companion"),
    [
        (b"x" * 64, False),
        (_mp4_bytes(payload_size=0)[:10], False),
        (_mp4_bytes(), True),
    ],
)
def test_polling_ignores_invalid_anonymous_candidates(
    tmp_path,
    payload,
    companion,
):
    before = snapshot_download_directory(tmp_path)
    candidate = tmp_path / ANONYMOUS_NAME
    candidate.write_bytes(payload)
    if companion:
        Path(f"{candidate}.crdownload").write_bytes(b"partial")
    (tmp_path / "not-a-uuid").write_bytes(_mp4_bytes())
    clock = FakeClock()

    with pytest.raises(DownloaderRetryableError) as exc_info:
        poll_for_completed_download(
            tmp_path,
            before,
            minimum_file_size=10,
            stable_seconds=1,
            timeout_seconds=2,
            poll_interval_seconds=1,
            monotonic=clock.monotonic,
            wait=clock.sleep,
        )

    assert exc_info.value.code == "download_timeout"


def test_polling_rejects_anonymous_symlink_path_escape(tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside.mp4"
    outside.write_bytes(_mp4_bytes())
    candidate = tmp_path / ANONYMOUS_NAME
    try:
        candidate.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"file symlinks are unavailable: {exc}")
    before = {}
    clock = FakeClock()

    with pytest.raises(DownloaderRetryableError) as exc_info:
        poll_for_completed_download(
            tmp_path,
            before,
            minimum_file_size=10,
            stable_seconds=1,
            timeout_seconds=2,
            poll_interval_seconds=1,
            monotonic=clock.monotonic,
            wait=clock.sleep,
        )

    assert exc_info.value.code == "download_timeout"


def test_polling_multiple_anonymous_mp4s_are_immediately_ambiguous(tmp_path):
    before = snapshot_download_directory(tmp_path)
    first = tmp_path / ANONYMOUS_NAME
    second = tmp_path / "38f3a9c6-c012-4cee-a831-ba747c06a89c"
    first.write_bytes(_mp4_bytes())
    second.write_bytes(_mp4_bytes(brand=b"isom"))
    clock = FakeClock()

    with pytest.raises(DownloaderRetryableError) as exc_info:
        poll_for_completed_download(
            tmp_path,
            before,
            minimum_file_size=10,
            stable_seconds=1,
            timeout_seconds=30 * 60,
            poll_interval_seconds=1,
            monotonic=clock.monotonic,
            wait=clock.sleep,
        )

    assert exc_info.value.code == "download_ambiguous"
    assert clock.value == 1
    assert first.name in str(exc_info.value)
    assert second.name in str(exc_info.value)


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
        browser_version="Edge 151.0",
        extension_version="0.9.1",
        max_text_chars=700,
    )

    text = artifacts.text_path.read_text(encoding="utf-8")
    assert artifacts.screenshot_path.is_file()
    assert len(text) <= 700
    assert "Microsoft Edge version: Edge 151.0" in text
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


def test_redaction_covers_quoted_keys_and_full_authorization_credentials():
    secrets = (
        "json-api-secret",
        "dict-cookie-secret",
        "dict-cookie-second-secret",
        "access-secret",
        "password-secret",
        "token-secret",
        "apikey-secret",
        "basic-secret",
        "bearer-secret",
        "custom-secret",
    )
    value = (
        "download failure category=configuration context=format\n"
        '{"api_key":"json-api-secret","access_token":"access-secret"}\n'
        "{'cookie':'dict-cookie-secret; b=dict-cookie-second-secret',"
        "'password':'password-secret','token':'token-secret'}\n"
        "Authorization: ApiKey apikey-secret\n"
        "Authorization: Basic basic-secret\n"
        "Authorization: Bearer bearer-secret\n"
        "Authorization: CustomScheme custom-secret"
    )

    redacted = downloader_module._redact_sensitive_text(value)

    assert "category=configuration" in redacted
    assert "context=format" in redacted
    assert redacted.count("Authorization: <redacted>") == 4
    assert all(secret not in redacted for secret in secrets)


def test_diagnostic_long_error_cannot_displace_dom_structure(tmp_path):
    artifacts = write_download_diagnostic(
        DiagnosticPage(),
        diagnostics_dir=tmp_path,
        video_id=VIDEO_ID,
        error=RuntimeError("very-long-error-" * 2_000),
        browser_version="Edge 151.0",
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
    def __init__(
        self,
        page=None,
        *,
        service_workers=None,
        waited_worker=None,
        wait_error=None,
    ):
        self.page = page
        self.closed = False
        self.browser = SimpleNamespace(version="151.0.0.0")
        self.service_workers = (
            [
                SimpleNamespace(
                    url=(
                        "chrome-extension://"
                        f"{config.DEFAULT_AUTOMATION_EDGE_EXTENSION_ID}/background.js"
                    )
                )
            ]
            if service_workers is None
            else service_workers
        )
        self.waited_worker = waited_worker
        self.wait_error = wait_error
        self.wait_for_event_calls = []

    def new_page(self):
        return self.page

    def close(self):
        self.closed = True

    def wait_for_event(self, event, **kwargs):
        self.wait_for_event_calls.append((event, kwargs))
        if self.wait_error is not None:
            raise self.wait_error
        worker = self.waited_worker
        if worker is None or not kwargs["predicate"](worker):
            raise TimeoutError("service worker did not load")
        return worker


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
        self.cancel_calls = 0

    def failure(self):
        self.failure_calls += 1
        return self.failure_message

    def path(self):
        self.path_calls += 1
        if self.path_error is not None:
            raise self.path_error
        return self.source

    def cancel(self):
        self.cancel_calls += 1


def test_context_uses_system_edge_profile_without_extension_sideload_flags(tmp_path):
    settings = _settings(tmp_path)
    edge_executable = _edge_executable(tmp_path)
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

    with EdgeProfileDownloader(
        settings,
        download_dir=download_dir,
        extension=extension,
        edge_executable=edge_executable,
        playwright_factory=lambda: manager,
        context_factory=context_factory,
    ) as downloader:
        assert downloader.context is context
        assert downloader.browser_version == "151.0.0.0"

    assert launch_options["user_data_dir"] == str(settings.edge_profile_dir)
    assert launch_options["executable_path"] == str(edge_executable.resolve())
    assert launch_options["headless"] is False
    assert "channel" not in launch_options
    assert launch_options["accept_downloads"] is True
    assert launch_options["downloads_path"] == str(download_dir)
    assert launch_options["ignore_default_args"] == ["--disable-extensions"]
    assert not any("load-extension" in arg for arg in launch_options["args"])
    assert not any("disable-extensions-except" in arg for arg in launch_options["args"])
    assert "--no-first-run" in launch_options["args"]
    assert "--no-default-browser-check" in launch_options["args"]
    assert context.closed is True
    assert manager.stopped is True


def test_context_waits_for_configured_extension_service_worker(tmp_path):
    settings = _settings(tmp_path)
    edge_executable = _edge_executable(tmp_path)
    extension_path = tmp_path / "extension-id" / "0.9.1_0"
    extension_path.mkdir(parents=True)
    manager = FakePlaywrightManager()
    worker = SimpleNamespace(
        url=(
            "chrome-extension://"
            f"{settings.edge_extension_id}/background.js"
        )
    )
    context = FakeContext(service_workers=[], waited_worker=worker)

    with EdgeProfileDownloader(
        settings,
        download_dir=tmp_path / "downloads",
        extension=ExtensionInstallation(extension_path, "0.9.1", {}),
        edge_executable=edge_executable,
        playwright_factory=lambda: manager,
        context_factory=lambda **kwargs: context,
    ):
        pass

    event, options = context.wait_for_event_calls[0]
    assert event == "serviceworker"
    assert options["timeout"] == settings.selector_wait_seconds * 1000


class FakeExtensionManagementPage:
    def __init__(self, worker_url):
        self.worker_url = worker_url
        self.goto_call = None
        self.wait_for_function_calls = []
        self.closed = False

    def goto(self, url, **kwargs):
        self.goto_call = (url, kwargs)

    def wait_for_function(self, script, *, arg, **kwargs):
        self.wait_for_function_calls.append((script, arg, kwargs))

    def evaluate(self, script, argument):
        return self.worker_url

    def close(self):
        self.closed = True


def test_context_accepts_registered_store_extension_worker_from_edge_ui(tmp_path):
    settings = _settings(tmp_path)
    extension_path = tmp_path / "extension-id" / "0.9.1_0"
    extension_path.mkdir(parents=True)
    worker_url = (
        f"chrome-extension://{settings.edge_extension_id}/js/background.js"
    )
    page = FakeExtensionManagementPage(worker_url)
    context = FakeContext(page=page, service_workers=[])
    manager = FakePlaywrightManager()

    with EdgeProfileDownloader(
        settings,
        download_dir=tmp_path / "downloads",
        extension=ExtensionInstallation(extension_path, "0.9.1", {}),
        edge_executable=_edge_executable(tmp_path),
        playwright_factory=lambda: manager,
        context_factory=lambda **kwargs: context,
    ):
        pass

    assert page.goto_call == (
        "edge://extensions",
        {
            "wait_until": "domcontentloaded",
            "timeout": settings.selector_wait_seconds * 1000,
        },
    )
    assert page.wait_for_function_calls[0][1] == settings.edge_extension_id
    assert page.closed is True
    assert context.wait_for_event_calls == []


def test_context_discovers_installed_extension_from_dedicated_profile(tmp_path):
    settings = _settings(tmp_path)
    version_dir = (
        settings.edge_profile_dir
        / "Default"
        / "Extensions"
        / settings.edge_extension_id
        / "0.9.1_0"
    )
    _write_manifest(version_dir, version="0.9.1")
    manager = FakePlaywrightManager()
    context = FakeContext()

    with EdgeProfileDownloader(
        settings,
        download_dir=tmp_path / "downloads",
        edge_executable=_edge_executable(tmp_path),
        playwright_factory=lambda: manager,
        context_factory=lambda **kwargs: context,
    ) as downloader:
        assert downloader.extension is not None
        assert downloader.extension.path == version_dir
        assert downloader.extension.version == "0.9.1"


def test_context_closes_and_fails_when_extension_service_worker_never_loads(tmp_path):
    settings = _settings(tmp_path)
    edge_executable = _edge_executable(tmp_path)
    extension_path = tmp_path / "extension-id" / "0.9.1_0"
    extension_path.mkdir(parents=True)
    manager = FakePlaywrightManager()
    context = FakeContext(
        service_workers=[],
        wait_error=TimeoutError("service worker timeout"),
    )

    with pytest.raises(DownloaderConfigError) as exc_info:
        EdgeProfileDownloader(
            settings,
            download_dir=tmp_path / "downloads",
            extension=ExtensionInstallation(extension_path, "0.9.1", {}),
            edge_executable=edge_executable,
            playwright_factory=lambda: manager,
            context_factory=lambda **kwargs: context,
        ).__enter__()

    assert exc_info.value.code == "extension_not_installed"
    assert "setup-browser" in str(exc_info.value)
    assert exc_info.value.retryable is False
    assert context.closed is True
    assert manager.stopped is True


def test_context_reports_missing_dedicated_profile_install_before_playwright(tmp_path):
    settings = _settings(tmp_path)
    edge_executable = _edge_executable(tmp_path)
    manager = FakePlaywrightManager()

    with pytest.raises(DownloaderConfigError) as exc_info:
        EdgeProfileDownloader(
            settings,
            download_dir=tmp_path / "downloads",
            edge_executable=edge_executable,
            playwright_factory=lambda: manager,
        ).__enter__()

    assert exc_info.value.code == "extension_not_installed"
    assert "setup-browser" in str(exc_info.value)
    assert manager.stopped is False


def test_context_rejects_default_edge_profile(tmp_path):
    local_app_data = tmp_path / "LocalAppData"
    default_profile = (
        local_app_data / "Microsoft" / "Edge" / "User Data" / "Default"
    )
    settings = _settings(
        tmp_path,
        DKOL_AUTOMATION_CHROMIUM_PROFILE_DIR=str(default_profile),
    )

    with pytest.raises(DownloaderConfigError) as exc_info:
        EdgeProfileDownloader(
            settings,
            download_dir=tmp_path / "downloads",
            environ={"LOCALAPPDATA": str(local_app_data)},
        ).__enter__()

    assert exc_info.value.code == "profile_not_isolated"
    assert "Default" in str(exc_info.value)


def test_context_classifies_download_directory_setup_permission_error(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    edge_executable = _edge_executable(tmp_path)
    download_dir = tmp_path / "downloads"
    extension_path = tmp_path / "extension-id" / "0.9.1_0"
    extension_path.mkdir(parents=True)
    original_mkdir = Path.mkdir

    def deny_download_directory(self, *args, **kwargs):
        if self == download_dir:
            raise PermissionError("access denied")
        return original_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", deny_download_directory)

    with pytest.raises(DownloaderConfigError) as exc_info:
        EdgeProfileDownloader(
            settings,
            download_dir=download_dir,
            extension=ExtensionInstallation(extension_path, "0.9.1", {}),
            edge_executable=edge_executable,
        ).__enter__()

    assert exc_info.value.code == "automation_directory_unavailable"
    assert exc_info.value.retryable is False


def test_context_rejects_existing_unwritable_download_directory(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    edge_executable = _edge_executable(tmp_path)
    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    extension_path = tmp_path / "extension-id" / "0.9.1_0"
    extension_path.mkdir(parents=True)
    original_open = Path.open

    def deny_write_probe(self, *args, **kwargs):
        if self.parent == download_dir and self.name.startswith(".dkol-write-probe-"):
            raise PermissionError("directory is read-only")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_write_probe)

    with pytest.raises(DownloaderConfigError) as exc_info:
        EdgeProfileDownloader(
            settings,
            download_dir=download_dir,
            extension=ExtensionInstallation(extension_path, "0.9.1", {}),
            edge_executable=edge_executable,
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
        click_advance_seconds=0,
        navigation_url=None,
        late_redirect_url=None,
    ):
        self.download_dir = download_dir
        self.available = set(available)
        self.downloaded_filename = downloaded_filename
        self.emit_download_event = emit_download_event
        self.event_download = event_download
        self.write_download_file = write_download_file
        self.click_advance_seconds = click_advance_seconds
        self.navigation_url = navigation_url
        self.late_redirect_url = late_redirect_url
        self.goto_call = None
        self.wait_calls = []
        self.handlers = {}
        self.closed = False
        self.clock = None
        self.wait_timeout_calls = []
        self.button = FakeElement(self._late_redirect)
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
        self.url = self.navigation_url or url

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

    def wait_for_timeout(self, timeout_ms):
        self.wait_timeout_calls.append(timeout_ms)
        if self.clock is None:
            raise AssertionError("test page clock was not configured")
        self.clock.sleep(timeout_ms / 1000)

    def close(self):
        self.closed = True

    def _late_redirect(self):
        if self.late_redirect_url is not None:
            self.url = self.late_redirect_url

    def _download(self, selector):
        self.clicked_format = selector
        if self.clock is not None:
            self.clock.value += self.click_advance_seconds
        self.download_dir.mkdir(parents=True, exist_ok=True)
        downloaded = self.download_dir / self.downloaded_filename
        if self.write_download_file:
            downloaded.write_bytes(b"x" * 30)
        elif (
            self.event_download is not None
            and self.event_download.source is not None
            and self.event_download.source.parent == self.download_dir
            and self.event_download.source.exists()
        ):
            payload = self.event_download.source.read_bytes()
            self.event_download.source.write_bytes(payload + b"x")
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
    extension_path = tmp_path / "extension-id" / "0.9.1_0"
    extension_path.mkdir(parents=True, exist_ok=True)
    manager = FakePlaywrightManager()
    context = FakeContext(page)
    clock = clock or FakeClock()
    page.clock = clock

    with EdgeProfileDownloader(
        settings,
        download_dir=page.download_dir,
        minimum_file_size=10,
        extension=ExtensionInstallation(extension_path, "0.9.1", {}),
        edge_executable=_edge_executable(tmp_path),
        playwright_factory=lambda: manager,
        context_factory=lambda **kwargs: context,
        monotonic=clock.monotonic,
    ) as downloader:
        return downloader.download(_video())


def test_downloader_waits_for_guid_event_path_completion_evidence(tmp_path):
    download_dir = tmp_path / "downloads"
    event_source = download_dir / "6d54a77d8dbd4bd0"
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
    result = _download_from_test_page(tmp_path, page)

    assert result == download_dir / f"{VIDEO_ID}_Daily market update.mp4"
    assert result.read_bytes() == b"x" * 31
    assert event_download.failure_calls == 1
    assert event_download.path_calls == 1
    assert page.wait_timeout_calls
    assert not event_source.exists()


def test_downloader_reports_event_path_error_only_after_completion_evidence(tmp_path):
    download_dir = tmp_path / "downloads"
    event_source = download_dir / "remote-download"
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

    with pytest.raises(DownloaderRetryableError) as exc_info:
        _download_from_test_page(tmp_path, page)

    assert exc_info.value.code == "download_event_path_unavailable"
    assert event_download.failure_calls == 1
    assert event_download.path_calls == 1
    assert page.wait_timeout_calls


@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [
        ("canceled", "download_cancelled"),
        ("net::ERR_CONNECTION_RESET", "download_event_failed"),
    ],
)
def test_downloader_handles_failed_or_cancelled_event_explicitly(
    tmp_path,
    failure,
    expected_code,
):
    download_dir = tmp_path / "downloads"
    event_source = download_dir / "failed-guid"
    event_source.parent.mkdir()
    event_source.write_bytes(b"x" * 30)
    event_download = FakeDownload(
        event_source,
        suggested_filename="selected-format.mp4",
        failure=failure,
    )
    page = DownloadPage(
        download_dir,
        event_download=event_download,
        write_download_file=False,
    )
    with pytest.raises(DownloaderRetryableError) as exc_info:
        _download_from_test_page(tmp_path, page)

    assert exc_info.value.code == expected_code
    assert exc_info.value.retryable is True
    assert event_download.path_calls == 0
    assert page.wait_timeout_calls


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


def test_incomplete_event_reaches_deadline_and_is_cancelled_without_blocking(tmp_path):
    download_dir = tmp_path / "downloads"
    event_source = download_dir / "guid"
    event_source.parent.mkdir()
    event_source.write_bytes(b"x" * 5)
    event_download = FakeDownload(
        event_source,
        suggested_filename="selected-format.mp4",
    )
    page = DownloadPage(
        download_dir,
        event_download=event_download,
        write_download_file=False,
    )

    with pytest.raises(DownloaderRetryableError) as exc_info:
        _download_from_test_page(tmp_path, page)

    assert exc_info.value.code == "download_timeout"
    assert event_download.cancel_calls == 1
    assert event_download.failure_calls == 0
    assert event_download.path_calls == 0
    assert event_source.is_file()


def test_format_click_time_counts_against_single_download_deadline(tmp_path):
    download_dir = tmp_path / "downloads"
    event_source = download_dir / "slow-click-guid"
    event_source.parent.mkdir()
    event_source.write_bytes(b"x" * 5)
    event_download = FakeDownload(
        event_source,
        suggested_filename="selected-format.mp4",
    )
    page = DownloadPage(
        download_dir,
        event_download=event_download,
        write_download_file=False,
        click_advance_seconds=19,
    )
    clock = FakeClock()

    with pytest.raises(DownloaderRetryableError) as exc_info:
        _download_from_test_page(tmp_path, page, clock=clock)

    assert exc_info.value.code == "download_timeout"
    assert clock.value == 20
    assert event_download.cancel_calls == 1
    assert event_download.failure_calls == 0
    assert event_download.path_calls == 0


def test_downloader_consumes_event_that_arrives_during_polling_fallback(tmp_path):
    download_dir = tmp_path / "downloads"
    event_source = download_dir / "late-guid"
    event_source.parent.mkdir()
    event_source.write_bytes(b"x" * 30)
    event_download = FakeDownload(
        event_source,
        suggested_filename="selected-format.mp4",
    )
    page = DownloadPage(
        download_dir,
        emit_download_event=False,
        event_download=event_download,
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
    assert clock.sleep_count >= 3
    assert page.wait_timeout_calls


def test_downloader_navigates_standard_url_downloads_and_atomically_names_file(tmp_path):
    download_dir = tmp_path / "downloads"
    page = DownloadPage(download_dir)
    result = _download_from_test_page(tmp_path, page)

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


def test_downloader_allows_same_video_id_with_harmless_url_parameters(tmp_path):
    download_dir = tmp_path / "downloads"
    page = DownloadPage(
        download_dir,
        navigation_url=(
            f"https://www.youtube.com/watch?v={VIDEO_ID}&list=PL123&t=90s"
        ),
    )

    result = _download_from_test_page(tmp_path, page)

    assert result == download_dir / f"{VIDEO_ID}_Daily market update.mp4"
    assert page.button.clicked is True
    assert page.clicked_format == "#ytdl_link_18"


def test_downloader_rejects_navigation_video_id_mismatch_before_extension_click(
    tmp_path,
):
    download_dir = tmp_path / "downloads"
    page = DownloadPage(
        download_dir,
        navigation_url="https://www.youtube.com/watch?v=sxjTzyK1fLo",
    )

    with pytest.raises(DownloaderRetryableError) as exc_info:
        _download_from_test_page(tmp_path, page)

    assert exc_info.value.code == "video_id_mismatch"
    assert exc_info.value.retryable is True
    assert VIDEO_ID in str(exc_info.value)
    assert "sxjTzyK1fLo" in str(exc_info.value)
    assert page.button.clicked is False
    assert page.clicked_format is None
    assert list(download_dir.iterdir()) == []


def test_downloader_rejects_late_video_id_redirect_before_format_click(tmp_path):
    download_dir = tmp_path / "downloads"
    page = DownloadPage(
        download_dir,
        late_redirect_url="https://www.youtube.com/watch?v=sxjTzyK1fLo",
    )

    with pytest.raises(DownloaderRetryableError) as exc_info:
        _download_from_test_page(tmp_path, page)

    assert exc_info.value.code == "video_id_mismatch"
    assert page.button.clicked is True
    assert page.clicked_format is None
    assert list(download_dir.iterdir()) == []


def test_downloader_trusts_anchor_download_filename_without_download_event(tmp_path):
    download_dir = tmp_path / "downloads"
    page = DownloadPage(
        download_dir,
        anchor_download="../anchor: output.mp4",
        downloaded_filename="anchor- output.mp4",
        emit_download_event=False,
    )
    result = _download_from_test_page(tmp_path, page)

    assert result == download_dir / f"{VIDEO_ID}_Daily market update.mp4"
    assert not (download_dir / "anchor- output.mp4").exists()


@pytest.mark.parametrize("uniquify", ["", " (1)", " (2)"])
def test_downloader_accepts_exact_extension_filename_and_uniquify(tmp_path, uniquify):
    download_dir = tmp_path / "downloads"
    page = DownloadPage(
        download_dir,
        downloaded_filename=f"Daily market update{uniquify}.mp4",
        emit_download_event=False,
    )
    result = _download_from_test_page(tmp_path, page)

    assert result == download_dir / f"{VIDEO_ID}_Daily market update.mp4"


def test_downloader_format_failure_writes_diagnostics(tmp_path):
    settings = _settings(tmp_path)
    download_dir = tmp_path / "downloads"
    page = DownloadPage(download_dir, available=())

    with pytest.raises(DownloaderConfigError) as exc_info:
        _download_from_test_page(tmp_path, page)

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


def test_recover_anonymous_download_validates_and_atomically_finalizes(tmp_path):
    source = tmp_path / ANONYMOUS_NAME
    payload = _mp4_bytes()
    source.write_bytes(payload)

    result = downloader_module.recover_anonymous_download(
        source,
        VIDEO_ID,
        "Daily: market / update",
        download_dir=tmp_path,
        minimum_file_size=10,
    )

    assert result == tmp_path / f"{VIDEO_ID}_Daily market update.mp4"
    assert result.read_bytes() == payload
    assert not source.exists()


@pytest.mark.parametrize(
    ("payload", "companion"),
    [
        (b"not an mp4" * 8, False),
        (_mp4_bytes(payload_size=0)[:10], False),
        (_mp4_bytes(), True),
    ],
)
def test_recover_anonymous_download_rejects_invalid_incomplete_or_small_source(
    tmp_path,
    payload,
    companion,
):
    source = tmp_path / ANONYMOUS_NAME
    source.write_bytes(payload)
    if companion:
        Path(f"{source}.crdownload").write_bytes(b"partial")

    with pytest.raises(DownloaderConfigError) as exc_info:
        downloader_module.recover_anonymous_download(
            source,
            VIDEO_ID,
            "Daily market update",
            download_dir=tmp_path,
            minimum_file_size=10,
        )

    assert exc_info.value.code == "recovery_source_invalid"
    assert source.is_file()


def test_recover_anonymous_download_rejects_outside_source(tmp_path):
    source = tmp_path.parent / ANONYMOUS_NAME
    source.write_bytes(_mp4_bytes())

    with pytest.raises(DownloaderConfigError) as exc_info:
        downloader_module.recover_anonymous_download(
            source,
            VIDEO_ID,
            "Daily market update",
            download_dir=tmp_path,
            minimum_file_size=10,
        )

    assert exc_info.value.code == "recovery_source_invalid"
    assert source.is_file()


def test_recover_anonymous_download_rejects_symlink(tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-recovery.mp4"
    outside.write_bytes(_mp4_bytes())
    source = tmp_path / ANONYMOUS_NAME
    try:
        source.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"file symlinks are unavailable: {exc}")

    with pytest.raises(DownloaderConfigError) as exc_info:
        downloader_module.recover_anonymous_download(
            source,
            VIDEO_ID,
            "Daily market update",
            download_dir=tmp_path,
            minimum_file_size=10,
        )

    assert exc_info.value.code == "recovery_source_invalid"
    assert source.is_symlink()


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
