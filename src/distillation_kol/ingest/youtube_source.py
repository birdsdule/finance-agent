"""YouTube ingest: list channel videos, fetch transcripts.

Fetch strategy per video (tier 1 -> 2):
  1. manual/auto subtitles in a preferred language (via yt-dlp, cookies-from-browser)
  2. fallback: download audio -> faster-whisper (only if installed)

Full-video download (tier 3) is intentionally out of scope.
"""

from __future__ import annotations

import logging
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from .. import config
from ..config import KOLConfig
from ..models import RawItem, Source as SourceEnum
from .base import vtt_to_text

log = logging.getLogger(__name__)

WATCH = "https://www.youtube.com/watch?v="


class YouTubeSource:
    def __init__(self, cfg: KOLConfig):
        self.cfg = cfg
        self.browser = config.YT_COOKIES_BROWSER or None
        self.cookiefile = config.YT_COOKIEFILE if Path(config.YT_COOKIEFILE).exists() else None
        self.sub_langs = [s.strip() for s in config.YT_SUB_LANGS if s.strip()]

    # ---- public API ----
    def fetch_new(self, known_urls: set[str], limit: int = 20, full: bool = False) -> list[RawItem]:
        items: list[RawItem] = []
        new_ids = [(v, t) for v, t in self._list_video_ids(limit) if WATCH + v not in known_urls]
        for i, (vid, _title) in enumerate(new_ids):
            if i > 0 and config.YT_REQUEST_DELAY > 0:
                time.sleep(config.YT_REQUEST_DELAY)  # pace requests to dodge throttling
            item = self._fetch_one(vid)
            if item is not None:
                items.append(item)
        return items

    # ---- yt-dlp plumbing ----
    def _base_opts(self) -> dict:
        opts: dict = {"quiet": True, "no_warnings": True, "ignoreerrors": True}
        if self.cookiefile:
            opts["cookiefile"] = self.cookiefile
        elif self.browser:
            opts["cookiesfrombrowser"] = (self.browser,)
        runtimes = [r.strip() for r in (config.YT_JS_RUNTIME or "").split(",") if r.strip()]
        if runtimes:
            # Needed so yt-dlp can solve YouTube's JS challenge and expose audio formats.
            opts["js_runtimes"] = {r: {"path": None} for r in runtimes}
        return opts

    def _extract(self, url: str, opts: dict, download: bool):
        """Run yt-dlp; if cookies fail to load (locked/missing DB), retry without them."""
        from yt_dlp import YoutubeDL

        try:
            with YoutubeDL(opts) as ydl:
                return ydl.extract_info(url, download=download)
        except Exception as e:  # noqa: BLE001
            msg = str(e).lower()
            # Retry without cookies ONLY for a cookie-DB *load* failure (locked/encrypted
            # browser store) — NOT for the bot-gate, whose message also mentions cookies.
            cookie_load_failed = "could not copy" in msg or "failed to load cookies" in msg
            if cookie_load_failed and ("cookiesfrombrowser" in opts or "cookiefile" in opts):
                log.warning("cookie load failed (%s); retrying without cookies", e)
                stripped = {k: v for k, v in opts.items() if k not in ("cookiesfrombrowser", "cookiefile")}
                with YoutubeDL(stripped) as ydl:
                    return ydl.extract_info(url, download=download)
            raise

    def _list_video_ids(self, limit: int) -> list[tuple[str, str]]:
        """Recent video IDs (newest first), metadata-only (flat)."""
        url = self.cfg.channel_url.rstrip("/") + "/videos"
        opts = self._base_opts() | {"extract_flat": "in_playlist", "playlistend": limit}
        info = self._extract(url, opts, download=False)
        entries = (info or {}).get("entries") or []
        return [(e["id"], e.get("title", "")) for e in entries if e and e.get("id")]

    def _fetch_one(self, vid: str) -> RawItem | None:
        url = WATCH + vid
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            info, text = self._download_subs(vid, tmp)
            if not text:
                text = self._transcribe_audio(vid, tmp)
            if not text:
                log.warning("no transcript for %s (no captions, transcription off/failed)", vid)
                return None
            published = _parse_upload_date(info)
            return RawItem(
                kol_id=self.cfg.kol_id,
                source=SourceEnum.YOUTUBE,
                url=url,
                published_at=published,
                text=text,
                fetched_at=datetime.now(timezone.utc),
            )

    def _download_subs(self, vid: str, tmp: Path) -> tuple[dict | None, str]:
        """Download subtitles; return (info, plain_text). Empty text if none."""
        opts = self._base_opts() | {
            "skip_download": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "subtitleslangs": self.sub_langs,
            "subtitlesformat": "vtt",
            "outtmpl": str(tmp / "%(id)s.%(ext)s"),
        }
        info = self._extract(WATCH + vid, opts, download=True)
        vtt = self._pick_subtitle_file(tmp, vid)
        if vtt is None:
            return info, ""
        return info, vtt_to_text(vtt.read_text(encoding="utf-8", errors="ignore"))

    def _pick_subtitle_file(self, tmp: Path, vid: str) -> Path | None:
        """Prefer language order in sub_langs; yt-dlp names files <id>.<lang>.vtt."""
        files = list(tmp.glob(f"{vid}*.vtt"))
        if not files:
            return None
        for lang in self.sub_langs:
            for f in files:
                if f.name == f"{vid}.{lang}.vtt" or f".{lang}." in f.name:
                    return f
        return files[0]

    def _transcribe_audio(self, vid: str, tmp: Path) -> str:
        """Download a compact audio stream and transcribe it (Azure/local backend)."""
        from ..transcribe import transcribe

        if (config.TRANSCRIBE_BACKEND or "none").lower() == "none":
            log.info("transcription disabled; no transcript for %s", vid)
            return ""
        audio_tmpl = str(tmp / "%(id)s.%(ext)s")
        opts = self._base_opts() | {"format": config.YT_AUDIO_FORMAT, "outtmpl": audio_tmpl}
        try:
            self._extract(WATCH + vid, opts, download=True)
        except Exception as e:  # noqa: BLE001 - network/format errors are non-fatal
            log.warning("audio download failed for %s: %s", vid, e)
            return ""
        audio = next((p for p in tmp.glob(f"{vid}.*") if p.suffix != ".vtt"), None)
        if audio is None:
            return ""
        try:
            return transcribe(audio)
        except Exception as e:  # noqa: BLE001 - one failed transcription shouldn't kill the batch
            log.warning("transcription failed for %s: %s", vid, e)
            return ""


def _parse_upload_date(info: dict | None) -> datetime | None:
    raw = (info or {}).get("upload_date")  # 'YYYYMMDD'
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y%m%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
