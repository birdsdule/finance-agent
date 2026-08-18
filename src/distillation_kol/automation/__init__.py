"""Public data types and statuses for daily YouTube automation."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class RunOutcome(StrEnum):
    NO_NEW_VIDEO = "no_new_video"
    COMPLETED = "completed"
    COMPLETED_WITH_ERRORS = "completed_with_errors"
    RETRYABLE_ERROR = "retryable_error"
    CONFIGURATION_ERROR = "configuration_error"


class VideoStatus(StrEnum):
    DISCOVERED = "discovered"
    DOWNLOADING = "downloading"
    DOWNLOADED = "downloaded"
    FORMAT_UNAVAILABLE = "format_unavailable"
    IMPORT_RUNNING = "import_running"
    COMPLETED = "completed"
    COMPLETED_WITH_ERRORS = "completed_with_errors"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class PlaylistVideo:
    video_id: str
    title: str
    url: str
    position: int


from .state import (  # noqa: E402
    AutomationState,
    AutomationStateError,
    PlaylistStateMismatchError,
    RunRecord,
    RunRecordAlreadyExistsError,
    StateRevisionConflictError,
    StateStore,
    VideoRecord,
)
from .downloader import (  # noqa: E402
    ChromiumExtensionDownloader,
    DownloaderConfigError,
    DownloaderError,
    DownloaderErrorCategory,
    DownloaderRetryableError,
    EdgeDownloader,
    ExtensionInstallation,
    download_video,
)

__all__ = [
    "AutomationState",
    "AutomationStateError",
    "ChromiumExtensionDownloader",
    "DownloaderConfigError",
    "DownloaderError",
    "DownloaderErrorCategory",
    "DownloaderRetryableError",
    "EdgeDownloader",
    "ExtensionInstallation",
    "PlaylistVideo",
    "PlaylistStateMismatchError",
    "RunOutcome",
    "RunRecord",
    "RunRecordAlreadyExistsError",
    "StateRevisionConflictError",
    "StateStore",
    "VideoRecord",
    "VideoStatus",
    "download_video",
]
