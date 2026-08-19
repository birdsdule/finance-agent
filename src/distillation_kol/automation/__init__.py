"""Public data types and statuses for daily YouTube automation."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class RunOutcome(StrEnum):
    NO_NEW_VIDEO = "no_new_video"
    DRY_RUN = "dry_run"
    IMPORT_RUNNING = "import_running"
    DEFERRED = "deferred"
    COMPLETED = "completed"
    DOWNLOADED_IMPORT_STARTED = "downloaded_import_started"
    COMPLETED_WITH_ERRORS = "completed_with_errors"
    RETRYABLE_FAILURE = "retryable_failure"
    RETRYABLE_ERROR = "retryable_error"
    CONFIGURATION_ERROR = "configuration_error"
    ALREADY_RUNNING = "already_running"


class RunStatus(StrEnum):
    SUCCESS = "success"
    DEFERRED = "deferred"
    FAILURE = "failure"
    ALREADY_RUNNING = "already_running"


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
    InProgressRunRecord,
    MAX_CONSUMED_IMPORT_JOB_IDS,
    PlaylistStateMismatchError,
    RunRecord,
    RunRecordAlreadyExistsError,
    StateRevisionConflictError,
    StateStore,
    VideoRecord,
    load_latest_in_progress_run_record,
    load_latest_run_record,
)
from .downloader import (  # noqa: E402
    ChromiumExtensionDownloader,
    DownloaderConfigError,
    DownloaderError,
    DownloaderErrorCategory,
    DownloaderRetryableError,
    EdgeDownloader,
    EdgeProfileDownloader,
    ExtensionInstallation,
    download_video,
    recover_anonymous_download,
)
from .browser_setup import (  # noqa: E402
    AutomationBrowserSetupError,
    AutomationBrowserSetupResult,
    AutomationBrowserSetupStatus,
    setup_automation_browser,
)
from .youtube_daily import RunResult, run_youtube_daily  # noqa: E402
from .scheduler import (  # noqa: E402
    ScheduledTaskStatus,
    SchedulerError,
    UnsupportedPlatformError,
    generate_scheduled_task_xml,
    get_scheduled_task_status,
    install_scheduled_task,
    uninstall_scheduled_task,
)
from .control import (  # noqa: E402
    AutomationLaunch,
    AutomationLaunchError,
    AutomationStatus,
    AutomationStatusError,
    LaunchCleanupError,
    get_automation_status,
    launch_youtube_daily_process,
    safe_error_message,
)

__all__ = [
    "AutomationLaunch",
    "AutomationLaunchError",
    "AutomationBrowserSetupError",
    "AutomationBrowserSetupResult",
    "AutomationBrowserSetupStatus",
    "AutomationState",
    "AutomationStateError",
    "AutomationStatus",
    "AutomationStatusError",
    "LaunchCleanupError",
    "ChromiumExtensionDownloader",
    "DownloaderConfigError",
    "DownloaderError",
    "DownloaderErrorCategory",
    "DownloaderRetryableError",
    "EdgeDownloader",
    "EdgeProfileDownloader",
    "ExtensionInstallation",
    "InProgressRunRecord",
    "MAX_CONSUMED_IMPORT_JOB_IDS",
    "PlaylistVideo",
    "PlaylistStateMismatchError",
    "RunOutcome",
    "RunStatus",
    "RunRecord",
    "RunRecordAlreadyExistsError",
    "RunResult",
    "ScheduledTaskStatus",
    "SchedulerError",
    "StateRevisionConflictError",
    "StateStore",
    "UnsupportedPlatformError",
    "VideoRecord",
    "VideoStatus",
    "download_video",
    "recover_anonymous_download",
    "generate_scheduled_task_xml",
    "get_scheduled_task_status",
    "install_scheduled_task",
    "get_automation_status",
    "run_youtube_daily",
    "launch_youtube_daily_process",
    "load_latest_in_progress_run_record",
    "load_latest_run_record",
    "safe_error_message",
    "setup_automation_browser",
    "uninstall_scheduled_task",
]
