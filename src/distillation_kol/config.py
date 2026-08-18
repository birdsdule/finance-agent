"""项目配置：两个 KOL 的身份与采集参数、模型与路径。

真实 handle/channel 请在 data/kols.toml 或环境变量里覆盖；这里给占位默认值。
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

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
# Dashboard import center: scan a local drop folder and persist background job state.
IMPORT_DIR = Path(os.getenv("DKOL_IMPORT_DIR", Path.home() / "Downloads" / "rhino"))
IMPORT_SETTINGS_FILE = DATA_DIR / "import_center.json"
IMPORT_JOB_DIR = Path(os.getenv("DKOL_IMPORT_JOB_DIR", DATA_DIR / "import_jobs"))

# Daily YouTube automation. All browser data stays in a dedicated Edge profile.
AUTOMATION_PLAYLIST_URL = os.getenv(
    "DKOL_AUTOMATION_PLAYLIST_URL",
    "https://www.youtube.com/playlist?list=PLWlvs-IMtETjc_nxOd602B-k7kxfIDz-M",
)
AUTOMATION_ROOT = Path(os.getenv("DKOL_AUTOMATION_ROOT", DATA_DIR / "automation"))
AUTOMATION_STATE_PATH = Path(
    os.getenv(
        "DKOL_AUTOMATION_STATE_PATH",
        AUTOMATION_ROOT / "youtube_playlist_state.json",
    )
)
AUTOMATION_RUNS_DIR = Path(
    os.getenv("DKOL_AUTOMATION_RUNS_DIR", AUTOMATION_ROOT / "runs")
)
AUTOMATION_LOGS_DIR = Path(
    os.getenv("DKOL_AUTOMATION_LOGS_DIR", AUTOMATION_ROOT / "logs")
)
AUTOMATION_DIAGNOSTICS_DIR = Path(
    os.getenv(
        "DKOL_AUTOMATION_DIAGNOSTICS_DIR",
        AUTOMATION_ROOT / "diagnostics",
    )
)
AUTOMATION_EDGE_PROFILE_DIR = Path(
    os.getenv(
        "DKOL_AUTOMATION_EDGE_PROFILE_DIR",
        AUTOMATION_ROOT / "edge-profile",
    )
)
AUTOMATION_EDGE_EXTENSION_ID = os.getenv(
    "DKOL_AUTOMATION_EDGE_EXTENSION_ID",
    "kdchaffofkjcknmfgaimnahkifbcipdf",
)
AUTOMATION_KOL_ID = os.getenv("DKOL_AUTOMATION_KOL_ID", "yt_blogger")
AUTOMATION_PLAYLIST_SCAN_LIMIT = int(
    os.getenv("DKOL_AUTOMATION_PLAYLIST_SCAN_LIMIT", "10")
)
AUTOMATION_MAX_VIDEOS_PER_RUN = int(
    os.getenv("DKOL_AUTOMATION_MAX_VIDEOS_PER_RUN", "3")
)
AUTOMATION_SCHEDULER_TASK_NAME = os.getenv(
    "DKOL_AUTOMATION_SCHEDULER_TASK_NAME",
    "DistillationKOL-YouTubeDaily",
)
AUTOMATION_DAILY_START = os.getenv("DKOL_AUTOMATION_DAILY_START", "10:00")
AUTOMATION_DAILY_END = os.getenv("DKOL_AUTOMATION_DAILY_END", "14:00")
AUTOMATION_REPEAT_MINUTES = int(
    os.getenv("DKOL_AUTOMATION_REPEAT_MINUTES", "30")
)
AUTOMATION_PAGE_WAIT_SECONDS = int(
    os.getenv("DKOL_AUTOMATION_PAGE_WAIT_SECONDS", "60")
)
AUTOMATION_SELECTOR_WAIT_SECONDS = int(
    os.getenv("DKOL_AUTOMATION_SELECTOR_WAIT_SECONDS", "90")
)
AUTOMATION_DOWNLOAD_TIMEOUT_SECONDS = int(
    os.getenv("DKOL_AUTOMATION_DOWNLOAD_TIMEOUT_SECONDS", str(30 * 60))
)
AUTOMATION_DOWNLOAD_STABLE_SECONDS = int(
    os.getenv("DKOL_AUTOMATION_DOWNLOAD_STABLE_SECONDS", "10")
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
