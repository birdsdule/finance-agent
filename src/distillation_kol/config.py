"""项目配置：两个 KOL 的身份与采集参数、模型与路径。

真实 handle/channel 请在 data/kols.toml 或环境变量里覆盖；这里给占位默认值。
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import time
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv

load_dotenv()

# 项目根（src 的上两级）
ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = Path(os.getenv("DKOL_DATA_DIR", ROOT / "data"))
DB_PATH = Path(os.getenv("DKOL_DB_PATH", DATA_DIR / "dkol.db"))
MANUAL_DIR = DATA_DIR / "manual"  # X 抓取失败时的手动导入兜底目录
# Per-call ask/debate reports (gitignored). Grouped by day so they double as a daily digest.
CONSULT_DIR = Path(os.getenv("DKOL_CONSULT_DIR", ROOT / "consults"))
# Persistent daily-briefing cache (gitignored via data/). Generated once per
# (database, kol, day), then read back so repeated views don't re-hit the LLM.
BRIEF_CACHE_DIR = Path(os.getenv("DKOL_BRIEF_CACHE_DIR", DATA_DIR / "briefings"))
# Independent cache for network fact verification. Numeric settings are parsed
# lazily by load_verification_settings() so malformed environment values cannot
# break unrelated commands during config import.
VERIFICATION_CACHE_DIR = Path(
    os.getenv("DKOL_VERIFICATION_CACHE_DIR", DATA_DIR / "briefing_verifications")
)
# Dashboard import center: scan a local drop folder and persist background job state.
IMPORT_DIR = Path(os.getenv("DKOL_IMPORT_DIR", Path.home() / "Downloads" / "rhino"))
IMPORT_SETTINGS_FILE = DATA_DIR / "import_center.json"
IMPORT_JOB_DIR = Path(os.getenv("DKOL_IMPORT_JOB_DIR", DATA_DIR / "import_jobs"))

# Daily YouTube automation. Parsing stays lazy so unrelated config imports remain safe.
DEFAULT_AUTOMATION_PLAYLIST_URL = (
    "https://www.youtube.com/playlist?list=PLWlvs-IMtETjc_nxOd602B-k7kxfIDz-M"
)
DEFAULT_AUTOMATION_EDGE_EXTENSION_ID = "kdchaffofkjcknmfgaimnahkifbcipdf"
DEFAULT_AUTOMATION_KOL_ID = "yt_blogger"
DEFAULT_AUTOMATION_SCHEDULER_TASK_NAME = "DistillationKOL-YouTubeDaily"
DEFAULT_AUTOMATION_DAILY_START = "10:00"
DEFAULT_AUTOMATION_DAILY_END = "14:00"

_EXTENSION_ID_PATTERN = re.compile(r"[a-p]{32}")
_HHMM_PATTERN = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")


class AutomationConfigError(ValueError):
    """An invalid setting prevents the daily automation from starting."""

    def __init__(self, setting: str, value: str, reason: str) -> None:
        self.setting = setting
        self.value = value
        super().__init__(f"Invalid automation setting {setting}={value!r}: {reason}")


@dataclass(frozen=True, slots=True)
class AutomationSettings:
    playlist_url: str
    root: Path
    state_path: Path
    runs_dir: Path
    logs_dir: Path
    diagnostics_dir: Path
    # Deprecated storage name retained so direct/test callers lose no configuration.
    # New code should use edge_profile_dir.
    chromium_profile_dir: Path
    edge_extension_id: str
    kol_id: str
    playlist_scan_limit: int
    max_videos_per_run: int
    import_retry_limit: int
    scheduler_task_name: str
    daily_start: time
    daily_end: time
    repeat_minutes: int
    page_wait_seconds: int
    selector_wait_seconds: int
    download_timeout_seconds: int
    download_stable_seconds: int

    @property
    def edge_profile_dir(self) -> Path:
        """Dedicated Edge user-data directory.

        ``chromium_profile_dir`` remains as a deprecated compatibility alias.
        """
        return self.chromium_profile_dir


@dataclass(frozen=True, slots=True)
class VerificationSettings:
    cache_dir: Path
    max_claims: int
    max_results: int


def _bounded_env_int(
    environ: Mapping[str, str],
    name: str,
    default: int,
    maximum: int,
) -> int:
    try:
        value = int(environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    if value <= 0:
        return default
    return min(value, maximum)


def load_verification_settings(
    environ: Mapping[str, str] | None = None,
) -> VerificationSettings:
    """Load bounded verification settings without making config import fragile."""
    env = os.environ if environ is None else environ
    cache_dir = Path(env.get("DKOL_VERIFICATION_CACHE_DIR", str(VERIFICATION_CACHE_DIR)))
    return VerificationSettings(
        cache_dir=cache_dir,
        max_claims=_bounded_env_int(env, "DKOL_VERIFICATION_MAX_CLAIMS", 8, 8),
        max_results=_bounded_env_int(env, "DKOL_VERIFICATION_MAX_RESULTS", 4, 4),
    )


def _positive_int(env: Mapping[str, str], setting: str, default: int) -> int:
    raw_value = env.get(setting, str(default))
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise AutomationConfigError(setting, raw_value, "must be a positive integer") from exc
    if value <= 0:
        raise AutomationConfigError(setting, raw_value, "must be a positive integer")
    return value


def _hhmm(env: Mapping[str, str], setting: str, default: str) -> time:
    raw_value = env.get(setting, default)
    if _HHMM_PATTERN.fullmatch(raw_value) is None:
        raise AutomationConfigError(setting, raw_value, "must use strict 24-hour HH:MM format")
    hour, minute = (int(part) for part in raw_value.split(":"))
    return time(hour, minute)


def _nonempty_string(env: Mapping[str, str], setting: str, default: str) -> str:
    raw_value = env.get(setting, default)
    value = raw_value.strip()
    if not value:
        raise AutomationConfigError(setting, raw_value, "must not be empty")
    return value


def _resolved_path(
    env: Mapping[str, str],
    setting: str,
    default: str | Path,
    *,
    base: Path,
) -> Path:
    raw_value = env.get(setting, str(default))
    if not raw_value.strip():
        raise AutomationConfigError(setting, raw_value, "must not be empty")
    try:
        path = Path(raw_value).expanduser()
        if not path.is_absolute():
            path = base / path
        return path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise AutomationConfigError(setting, raw_value, "must be a valid path") from exc


def _playlist_url(env: Mapping[str, str]) -> str:
    setting = "DKOL_AUTOMATION_PLAYLIST_URL"
    raw_value = env.get(setting, DEFAULT_AUTOMATION_PLAYLIST_URL)
    value = raw_value.strip()
    try:
        parsed = urlparse(value)
        hostname = (parsed.hostname or "").lower()
        playlist_ids = parse_qs(parsed.query).get("list", [])
    except ValueError as exc:
        raise AutomationConfigError(
            setting,
            raw_value,
            "must be an HTTPS YouTube playlist URL with a list parameter",
        ) from exc
    is_youtube = hostname == "youtube.com" or hostname.endswith(".youtube.com")
    if (
        parsed.scheme != "https"
        or not is_youtube
        or parsed.path.rstrip("/") != "/playlist"
        or not any(playlist_id.strip() for playlist_id in playlist_ids)
    ):
        raise AutomationConfigError(
            setting,
            raw_value,
            "must be an HTTPS YouTube playlist URL with a list parameter",
        )
    return value


def _extension_id(env: Mapping[str, str]) -> str:
    setting = "DKOL_AUTOMATION_EDGE_EXTENSION_ID"
    raw_value = env.get(setting, DEFAULT_AUTOMATION_EDGE_EXTENSION_ID)
    value = raw_value.strip()
    if _EXTENSION_ID_PATTERN.fullmatch(value) is None:
        raise AutomationConfigError(
            setting,
            raw_value,
            "must be a 32-character lowercase Edge extension ID",
        )
    return value


def load_automation_settings(
    env: Mapping[str, str] | None = None,
    *,
    project_root: str | Path = ROOT,
) -> AutomationSettings:
    """Load and validate daily automation settings from an environment mapping."""
    environment = os.environ if env is None else env
    resolved_project_root = Path(project_root).expanduser().resolve()
    data_dir = _resolved_path(
        environment,
        "DKOL_DATA_DIR",
        "data",
        base=resolved_project_root,
    )
    automation_root = _resolved_path(
        environment,
        "DKOL_AUTOMATION_ROOT",
        data_dir / "automation",
        base=resolved_project_root,
    )
    daily_start = _hhmm(
        environment,
        "DKOL_AUTOMATION_DAILY_START",
        DEFAULT_AUTOMATION_DAILY_START,
    )
    daily_end_raw = environment.get(
        "DKOL_AUTOMATION_DAILY_END",
        DEFAULT_AUTOMATION_DAILY_END,
    )
    daily_end = _hhmm(
        environment,
        "DKOL_AUTOMATION_DAILY_END",
        DEFAULT_AUTOMATION_DAILY_END,
    )
    if daily_end <= daily_start:
        raise AutomationConfigError(
            "DKOL_AUTOMATION_DAILY_END",
            daily_end_raw,
            "must be after DKOL_AUTOMATION_DAILY_START",
        )

    return AutomationSettings(
        playlist_url=_playlist_url(environment),
        root=automation_root,
        state_path=_resolved_path(
            environment,
            "DKOL_AUTOMATION_STATE_PATH",
            "youtube_playlist_state.json",
            base=automation_root,
        ),
        runs_dir=_resolved_path(
            environment,
            "DKOL_AUTOMATION_RUNS_DIR",
            "runs",
            base=automation_root,
        ),
        logs_dir=_resolved_path(
            environment,
            "DKOL_AUTOMATION_LOGS_DIR",
            "logs",
            base=automation_root,
        ),
        diagnostics_dir=_resolved_path(
            environment,
            "DKOL_AUTOMATION_DIAGNOSTICS_DIR",
            "diagnostics",
            base=automation_root,
        ),
        chromium_profile_dir=_resolved_path(
            environment,
            (
                "DKOL_AUTOMATION_EDGE_PROFILE_DIR"
                if "DKOL_AUTOMATION_EDGE_PROFILE_DIR" in environment
                else "DKOL_AUTOMATION_CHROMIUM_PROFILE_DIR"
            ),
            "edge-profile",
            base=automation_root,
        ),
        edge_extension_id=_extension_id(environment),
        kol_id=_nonempty_string(
            environment,
            "DKOL_AUTOMATION_KOL_ID",
            DEFAULT_AUTOMATION_KOL_ID,
        ),
        playlist_scan_limit=_positive_int(
            environment,
            "DKOL_AUTOMATION_PLAYLIST_SCAN_LIMIT",
            10,
        ),
        max_videos_per_run=_positive_int(
            environment,
            "DKOL_AUTOMATION_MAX_VIDEOS_PER_RUN",
            3,
        ),
        import_retry_limit=_positive_int(
            environment,
            "DKOL_AUTOMATION_IMPORT_RETRY_LIMIT",
            3,
        ),
        scheduler_task_name=_nonempty_string(
            environment,
            "DKOL_AUTOMATION_SCHEDULER_TASK_NAME",
            DEFAULT_AUTOMATION_SCHEDULER_TASK_NAME,
        ),
        daily_start=daily_start,
        daily_end=daily_end,
        repeat_minutes=_positive_int(
            environment,
            "DKOL_AUTOMATION_REPEAT_MINUTES",
            30,
        ),
        page_wait_seconds=_positive_int(
            environment,
            "DKOL_AUTOMATION_PAGE_WAIT_SECONDS",
            60,
        ),
        selector_wait_seconds=_positive_int(
            environment,
            "DKOL_AUTOMATION_SELECTOR_WAIT_SECONDS",
            90,
        ),
        download_timeout_seconds=_positive_int(
            environment,
            "DKOL_AUTOMATION_DOWNLOAD_TIMEOUT_SECONDS",
            30 * 60,
        ),
        download_stable_seconds=_positive_int(
            environment,
            "DKOL_AUTOMATION_DOWNLOAD_STABLE_SECONDS",
            10,
        ),
    )


def resolve_db_path(db_path: str | Path | None = None) -> Path:
    """Return one canonical absolute path for database access and identity."""
    return Path(db_path if db_path is not None else DB_PATH).expanduser().resolve()


def db_path_identity(db_path: str | Path | None = None) -> str:
    """Return a platform-normalized identity suitable for comparisons and hashes."""
    return os.path.normcase(str(resolve_db_path(db_path)))


def db_path_hash(
    db_path: str | Path | None = None,
    *,
    length: int = 12,
) -> str:
    """Return a deterministic short hash of the normalized database identity."""
    return sha256(db_path_identity(db_path).encode("utf-8")).hexdigest()[:length]


# --- LLM provider (distillation + agents) ---
# "maestro"/"openai": OpenAI-compatible endpoint (e.g. local Agent Maestro serving
# Claude — no public Anthropic key needed). "azure": Azure OpenAI. "anthropic": direct.
LLM_PROVIDER = os.getenv("DKOL_LLM_PROVIDER", "maestro")
# Local Agent Maestro defaults (mirrors Ev2PipeGen_Agent_New).
MAESTRO_BASE_URL = os.getenv("DKOL_MAESTRO_BASE_URL", "http://localhost:23333/api/openai/v1")
MAESTRO_API_KEY = os.getenv("DKOL_MAESTRO_API_KEY", "agent-maestro-local")
# Model id as the gateway names it (set to whatever Claude id your Maestro exposes).
LLM_MODEL = os.getenv("DKOL_LLM_MODEL", "claude-sonnet-4-5")
# Per-call request timeout (seconds). Without this the OpenAI client waits ~10 min on a
# stalled gateway; a shorter cap lets our retry loop recover from an occasional hang.
LLM_TIMEOUT = float(os.getenv("DKOL_LLM_TIMEOUT", "120"))
# Per-role overrides default to LLM_MODEL.
EXTRACT_MODEL = os.getenv("DKOL_EXTRACT_MODEL", LLM_MODEL)
AGENT_MODEL = os.getenv("DKOL_AGENT_MODEL", LLM_MODEL)
RESEARCH_MODEL = os.getenv("DKOL_RESEARCH_MODEL", LLM_MODEL)

# --- Web research (Tavily) ---
# Tavily is an LLM-oriented search API. Plain REST via httpx (a core dep), so no extra
# package. Set the key to enable `dkol research` live web lookups.
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "")
TAVILY_BASE = os.getenv("TAVILY_BASE", "https://api.tavily.com")
# Max Tavily results kept per search query.
RESEARCH_MAX_RESULTS = int(os.getenv("DKOL_RESEARCH_MAX_RESULTS", "5"))
# Bound the synthesis prompt so the gateway doesn't stall on a huge request.
RESEARCH_MAX_QUERIES = int(os.getenv("DKOL_RESEARCH_MAX_QUERIES", "6"))
RESEARCH_MAX_SOURCES = int(os.getenv("DKOL_RESEARCH_MAX_SOURCES", "8"))

# YouTube ingest
# Browser to pull logged-in YouTube cookies from (clears bot-gate + member videos).
# One of: chrome, edge, firefox, brave, chromium, vivaldi, opera, safari. Empty = no cookies.
# NOTE: the browser must be fully closed, or it locks its cookie DB (Windows).
YT_COOKIES_BROWSER = os.getenv("DKOL_YT_BROWSER", "chrome")
# Alternative to live browser cookies: a Netscape cookies.txt export (works while the
# browser stays open). Takes precedence over YT_COOKIES_BROWSER when the file exists.
YT_COOKIEFILE = os.getenv("DKOL_YT_COOKIEFILE", str(DATA_DIR / "cookies.txt"))
# Preferred subtitle languages, first match wins.
YT_SUB_LANGS = os.getenv("DKOL_YT_SUB_LANGS", "zh-Hans,zh-CN,zh,zh-Hant").split(",")
# JS runtime for yt-dlp's challenge solver (needed to access audio/formats).
# Comma-separated; "node" works if Node.js is installed. Empty disables.
YT_JS_RUNTIME = os.getenv("DKOL_YT_JS_RUNTIME", "node")
# Seconds to wait between per-video fetches, to avoid YouTube's anti-bot throttle
# during bulk ingest. Bumped up for large batches.
YT_REQUEST_DELAY = float(os.getenv("DKOL_YT_REQUEST_DELAY", "4"))

# Transcription backend: "azure" (Azure OpenAI Whisper) | "local" (faster-whisper) | "none".
TRANSCRIBE_BACKEND = os.getenv("DKOL_TRANSCRIBE_BACKEND", "azure")
WHISPER_LANG = os.getenv("DKOL_WHISPER_LANG", "zh")

# Audio format for download. "worstaudio" picks the lowest-bitrate stream (~51k opus),
# which keeps files well under Azure's 25 MB/request limit even for ~60 min videos,
# and is plenty for speech recognition.
YT_AUDIO_FORMAT = os.getenv("DKOL_YT_AUDIO_FORMAT", "worstaudio/bestaudio")

# --- Azure OpenAI Whisper backend ---
AZURE_OPENAI_ENDPOINT = os.getenv("AZURE_OPENAI_ENDPOINT", "")  # https://<name>.openai.azure.com
AZURE_OPENAI_API_KEY = os.getenv("AZURE_OPENAI_API_KEY", "")
AZURE_WHISPER_DEPLOYMENT = os.getenv("AZURE_WHISPER_DEPLOYMENT", "whisper")
AZURE_OPENAI_API_VERSION = os.getenv("AZURE_OPENAI_API_VERSION", "2024-06-01")

# --- Local faster-whisper backend (offline fallback) ---
WHISPER_MODEL = os.getenv("DKOL_WHISPER_MODEL", "large-v3")
WHISPER_DEVICE = os.getenv("DKOL_WHISPER_DEVICE", "cpu")  # "cuda" if you have an NVIDIA GPU
WHISPER_COMPUTE = os.getenv("DKOL_WHISPER_COMPUTE", "int8")


@dataclass
class KOLConfig:
    kol_id: str
    name: str
    source: str  # "x" | "youtube"
    handle: str = ""  # X handle（不含 @）
    channel_url: str = ""  # YouTube 频道 URL
    poll_days: int = 1  # 增量轮询周期（天）


# 占位默认配置；两个 KOL 各一条。真实身份待用户提供后填入 data/kols.toml。
DEFAULT_KOLS: dict[str, KOLConfig] = {
    "x_blogger": KOLConfig(
        kol_id="x_blogger",
        name="<X blogger TBD>",
        source="x",
        handle="REPLACE_ME",
    ),
    "yt_blogger": KOLConfig(
        kol_id="yt_blogger",
        name="<YouTube blogger TBD>",
        source="youtube",
        channel_url="https://www.youtube.com/@REPLACE_ME",
    ),
}


def load_kols() -> dict[str, KOLConfig]:
    """从 data/kols.toml 读取覆盖；不存在则用占位默认。"""
    toml_path = DATA_DIR / "kols.toml"
    if not toml_path.exists():
        return dict(DEFAULT_KOLS)
    with toml_path.open("rb") as f:
        raw = tomllib.load(f)
    kols: dict[str, KOLConfig] = {}
    for kol_id, cfg in raw.get("kol", {}).items():
        kols[kol_id] = KOLConfig(kol_id=kol_id, **cfg)
    return kols or dict(DEFAULT_KOLS)


# --- X (Twitter) ingest ---
# twitterapi.io: cheap pay-per-result tweet fetching ($0.15/1k, free starter credits).
# Set the key to enable automatic fetching; takes precedence over nitter/manual.
TWITTERAPI_KEY = os.getenv("TWITTERAPI_KEY", "")
TWITTERAPI_BASE = os.getenv("TWITTERAPI_BASE", "https://api.twitterapi.io")
# Seconds between paginated requests, to stay under the free-tier QPS limit (429).
TWITTERAPI_DELAY = float(os.getenv("TWITTERAPI_DELAY", "1.5"))
# Optional nitter instance base URL for best-effort scraping (most public ones are
# dead, so manual import is the reliable path). Empty = skip nitter.
X_NITTER_BASE = os.getenv("DKOL_X_NITTER_BASE", "")


def manual_dir_for(kol_id: str) -> Path:
    """Drop-folder for hand-exported X content: data/manual/<kol_id>/*.jsonl|json|txt."""
    return MANUAL_DIR / kol_id


def anthropic_api_key() -> str | None:
    return os.getenv("ANTHROPIC_API_KEY")
