"""YouTube ingest: list channel videos, fetch transcripts.

Fetch strategy per video (tier 1 -> 2):
  1. manual/auto subtitles in a preferred language (via yt-dlp, cookies-from-browser)
  2. fallback: download audio -> faster-whisper (only if installed)

Full-video download (tier 3) is intentionally out of scope.
"""

from __future__ import annotations

import logging
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from .. import config
from ..config import KOLConfig
from ..models import RawItem, Source as SourceEnum
from .base import vtt_to_text
from .spoken_date import extract_spoken_date

log = logging.getLogger(__name__)

WATCH = "https://www.youtube.com/watch?v="

# Manual-import file types (data/manual/<kol_id>/): audio gets transcribed;
# transcript/subtitle files are used as-is.
_AUDIO_EXTS = {".m4a", ".mp3", ".opus", ".webm", ".wav", ".aac", ".flac", ".ogg", ".mp4"}
_TRANSCRIPT_EXTS = {".txt", ".vtt", ".srt"}
IMPORT_EXTS = frozenset(_AUDIO_EXTS | _TRANSCRIPT_EXTS)

_DATE_RE = re.compile(r"(\d{4})[-_.]?(\d{2})[-_.]?(\d{2})")


def _date_from_name(name: str) -> datetime | None:
    """Best-effort published date from a filename prefix like '2026-06-30_title.m4a'."""
    m = _DATE_RE.search(name)
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
    except ValueError:
        return None


class YouTubeSource:
    def __init__(self, cfg: KOLConfig):
        self.cfg = cfg
        self.browser = config.YT_COOKIES_BROWSER or None
        self.cookiefile = config.YT_COOKIEFILE if Path(config.YT_COOKIEFILE).exists() else None
        self.sub_langs = [s.strip() for s in config.YT_SUB_LANGS if s.strip()]

    # ---- public API ----
    def fetch_new(self, known_urls: set[str], limit: int = 20, full: bool = False) -> list[RawItem]:
        items: list[RawItem] = []
        # Online path: list + fetch each video. If YouTube bot-gates the channel
        # listing entirely, degrade gracefully to manual import rather than crashing.
        try:
            new_ids = [(v, t) for v, t in self._list_video_ids(limit) if WATCH + v not in known_urls]
        except Exception as e:  # noqa: BLE001 - bot-gate / network; manual import still works
            log.warning("online video listing failed (%s); relying on manual import", e)
            new_ids = []
        for i, (vid, _title) in enumerate(new_ids):
            if i > 0 and config.YT_REQUEST_DELAY > 0:
                time.sleep(config.YT_REQUEST_DELAY)  # pace requests to dodge throttling
            item = self._fetch_one(vid)
            if item is not None:
                items.append(item)
        # Manual import fallback/supplement: hand-dropped audio or transcript files.
        items.extend(self._load_manual(known_urls))
        # de-dup within this batch (downstream also dedups by content hash)
        seen = set(known_urls)
        unique: list[RawItem] = []
        for it in items:
            if it.url in seen:
                continue
            seen.add(it.url)
            unique.append(it)
        return unique

    # ---- manual import (bot-gate-proof fallback) ----
    def _load_manual(self, known_urls: set[str]) -> list[RawItem]:
        """Ingest hand-dropped files from data/manual/<kol_id>/.

        Supports audio (transcribed via the configured backend) and ready-made
        transcript/subtitle files. Files whose derived url is already stored are
        skipped BEFORE transcription, so re-running never re-pays for Whisper.
        """
        folder = config.manual_dir_for(self.cfg.kol_id)
        if not folder.exists():
            return []
        out: list[RawItem] = []
        for path in sorted(folder.iterdir()):
            item = self._item_from_file(path, known_urls)
            if item is not None:
                out.append(item)
        return out

    def import_files(self, paths: list[str], known_urls: set[str]):
        """Yield a RawItem per importable audio/transcript file, one at a time, so the
        caller can persist each before the next is transcribed (crash-safe batches).
        Used by `ingest --file`/`--dir`."""
        media = [Path(p) for p in paths if Path(p).suffix.lower() in IMPORT_EXTS]
        total = len(media)
        for done, path in enumerate(media, 1):
            if not path.is_file():
                raise FileNotFoundError(path)
            log.info("[%d/%d] processing %s", done, total, path.name)
            item = self._item_from_file(path, known_urls, strict=True)
            if item is None:
                log.info("[%d/%d] skipped (already stored or empty): %s", done, total, path.name)
                continue
            log.info("[%d/%d] transcribed %s -> %s (%d chars)",
                     done, total, path.name, item.published_at.date() if item.published_at else "n.d.",
                     len(item.text))
            yield item

    def import_dir(self, directory: str, known_urls: set[str]):
        """Yield a RawItem per audio/transcript file in a folder (filename order)."""
        folder = Path(directory)
        if not folder.is_dir():
            log.warning("import --dir: not a directory: %s", folder)
            return
        yield from self.import_files([str(p) for p in sorted(folder.iterdir())], known_urls)

    def _item_from_file(
        self,
        path: Path,
        known_urls: set[str],
        *,
        strict: bool = False,
    ) -> RawItem | None:
        """Turn one audio/transcript file into a RawItem (skip unknown types & already-stored)."""
        if not path.is_file():
            return None
        ext = path.suffix.lower()
        if ext not in _AUDIO_EXTS and ext not in _TRANSCRIPT_EXTS:
            return None
        url = f"manual://{self.cfg.kol_id}/{path.name}"
        if url in known_urls:
            return None  # already ingested; don't re-read / re-transcribe
        text = self._read_manual_file(path, ext, strict=strict)
        if not text:
            if strict:
                raise ValueError(f"未能从文件读取或转写文本: {path.name}")
            return None
        # Prefer the date the KOL speaks aloud (the real market day) over the filename.
        # Anchor the year to the filename date, or the file's mtime when the filename
        # carries no date (Whisper mishears the spoken year, so we never trust it alone).
        filename_date = _date_from_name(path.name)
        anchor = filename_date or datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).date()
        spoken = extract_spoken_date(text, anchor=anchor)
        published = spoken or filename_date or anchor
        if spoken is not None:
            log.info("%s: using spoken date %s (filename date was %s)",
                     path.name, spoken, filename_date)
        return RawItem(
            kol_id=self.cfg.kol_id,
            source=SourceEnum.YOUTUBE,
            url=url,
            published_at=published,
            text=text,
            fetched_at=datetime.now(timezone.utc),
        )

    def _read_manual_file(self, path: Path, ext: str, *, strict: bool = False) -> str:
        if ext in _TRANSCRIPT_EXTS:
            raw = path.read_text(encoding="utf-8", errors="ignore")
            return vtt_to_text(raw) if ext in {".vtt", ".srt"} else raw.strip()
        # audio -> transcribe via the configured backend (Azure/local)
        from ..transcribe import transcribe
        if (config.TRANSCRIBE_BACKEND or "none").lower() == "none":
            if strict:
                raise RuntimeError(f"未配置音视频转写后端: {path.name}")
            log.info("transcription disabled; skipping manual audio %s", path.name)
            return ""
        try:
            return transcribe(path)
        except Exception as e:  # noqa: BLE001 - one bad file shouldn't kill the batch
            if strict:
                raise
            log.warning("manual transcription failed for %s: %s", path.name, e)
            return ""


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
            upload = _parse_upload_date(info)
            anchor = upload.date() if upload else None
            spoken = extract_spoken_date(text, anchor=anchor)
            published = None
            if spoken is not None:
                from datetime import datetime as _dt
                published = _dt(spoken.year, spoken.month, spoken.day, tzinfo=timezone.utc)
            else:
                published = upload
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
