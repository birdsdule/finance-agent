"""X (Twitter) ingest.

X's API is paid/restricted and most public nitter instances are dead, so the
reliable path is **manual import**: drop hand-exported tweets into
data/manual/<kol_id>/ as .jsonl / .json / .txt. A best-effort nitter RSS adapter
runs first if DKOL_X_NITTER_BASE is set, then we fall back to the manual folder.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from .. import config
from ..config import KOLConfig
from ..models import RawItem, Source as SourceEnum

log = logging.getLogger(__name__)

_TEXT_KEYS = ("text", "full_text", "content", "tweet")
_URL_KEYS = ("url", "link", "permalink")
_DATE_KEYS = ("date", "created_at", "timestamp", "time")
_ID_KEYS = ("id", "id_str", "tweet_id")


class XSource:
    def __init__(self, cfg: KOLConfig):
        self.cfg = cfg

    def fetch_new(self, known_urls: set[str], limit: int = 50, full: bool = False) -> list[RawItem]:
        items: list[RawItem] = []
        if config.TWITTERAPI_KEY:
            items.extend(self._fetch_twitterapi(known_urls, limit, full=full))
        elif config.X_NITTER_BASE:
            items.extend(self._fetch_nitter(limit))
        items.extend(self._load_manual())
        # de-dup against what's already stored and within this batch
        seen = set(known_urls)
        unique: list[RawItem] = []
        for it in items:
            if it.url in seen:
                continue
            seen.add(it.url)
            unique.append(it)
        return unique[:limit] if limit else unique

    # ---- manual import (primary) ----
    def _load_manual(self) -> list[RawItem]:
        folder = config.manual_dir_for(self.cfg.kol_id)
        if not folder.exists():
            log.info("no manual folder for %s (%s)", self.cfg.kol_id, folder)
            return []
        out: list[RawItem] = []
        for path in sorted(folder.iterdir()):
            if path.suffix.lower() == ".jsonl":
                out.extend(self._parse_records(path, self._iter_jsonl(path)))
            elif path.suffix.lower() == ".json":
                out.extend(self._parse_records(path, self._iter_json(path)))
            elif path.suffix.lower() == ".txt":
                out.extend(self._parse_txt(path))
        return out

    def _iter_jsonl(self, path: Path):
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue

    def _iter_json(self, path: Path):
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        except json.JSONDecodeError:
            return
        # accept a bare list, or {"tweets": [...]} / {"data": [...]}
        if isinstance(data, dict):
            data = data.get("tweets") or data.get("data") or []
        if isinstance(data, list):
            yield from (d for d in data if isinstance(d, dict))

    def _parse_records(self, path: Path, records) -> list[RawItem]:
        out: list[RawItem] = []
        for i, rec in enumerate(records):
            text = next((str(rec[k]) for k in _TEXT_KEYS if rec.get(k)), "").strip()
            if not text:
                continue
            url = next((str(rec[k]) for k in _URL_KEYS if rec.get(k)), "")
            if not url:
                tid = next((str(rec[k]) for k in _ID_KEYS if rec.get(k)), str(i))
                handle = self.cfg.handle or self.cfg.kol_id
                url = f"https://x.com/{handle}/status/{tid}"
            raw_date = next((rec[k] for k in _DATE_KEYS if rec.get(k)), None)
            out.append(self._make_item(url, text, _parse_date(raw_date)))
        return out

    def _parse_txt(self, path: Path) -> list[RawItem]:
        """Plain text: tweets separated by blank lines. No real url/date available."""
        blocks = [b.strip() for b in path.read_text(encoding="utf-8", errors="ignore").split("\n\n")]
        out: list[RawItem] = []
        for i, block in enumerate(b for b in blocks if b):
            url = f"manual://{self.cfg.kol_id}/{path.name}#{i}"
            out.append(self._make_item(url, block, None))
        return out

    # ---- twitterapi.io (primary when key is set) ----
    def _fetch_twitterapi(self, known_urls: set[str], limit: int, full: bool = False) -> list[RawItem]:
        handle = self.cfg.handle
        if not handle:
            log.warning("twitterapi: no handle configured for %s", self.cfg.kol_id)
            return []
        url = f"{config.TWITTERAPI_BASE.rstrip('/')}/twitter/user/last_tweets"
        headers = {"X-API-Key": config.TWITTERAPI_KEY}
        out: list[RawItem] = []
        cursor = ""
        for page in range(500):  # hard page cap (20 tweets/page) to avoid runaway loops
            if page > 0 and config.TWITTERAPI_DELAY > 0:
                time.sleep(config.TWITTERAPI_DELAY)  # stay under free-tier QPS
            params = {"userName": handle}
            if cursor:
                params["cursor"] = cursor
            data = self._get_with_retry(url, headers, params)
            if data is None:
                break
            if data.get("status") == "error":
                log.warning("twitterapi error for %s: %s", handle, data.get("msg") or data.get("message"))
                break
            tweets = _extract_tweets(data)
            hit_known = False
            for t in tweets:
                turl = t.get("url") or f"https://x.com/{handle}/status/{t.get('id')}"
                if turl in known_urls:
                    hit_known = True  # newest-first: we've reached already-stored tweets
                    continue
                text = (t.get("text") or "").strip()
                if not text:
                    continue
                out.append(self._make_item(turl, text, _parse_date(t.get("createdAt"))))
                if limit and len(out) >= limit:
                    return out
            # incremental mode stops at the first known tweet; backfill (full) keeps
            # paginating past them to reach older, not-yet-stored tweets.
            if (hit_known and not full) or not data.get("has_next_page"):
                break
            cursor = data.get("next_cursor") or ""
            if not cursor:
                break
        return out

    def _get_with_retry(self, url: str, headers: dict, params: dict, retries: int = 4) -> dict | None:
        """GET with exponential backoff on 429 (free-tier rate limit). None on failure."""
        import httpx

        for attempt in range(retries):
            try:
                r = httpx.get(url, headers=headers, params=params, timeout=30)
                if r.status_code == 429:
                    time.sleep(config.TWITTERAPI_DELAY * (attempt + 2))
                    continue
                r.raise_for_status()
                return r.json()
            except Exception as e:  # noqa: BLE001 - network errors are non-fatal
                log.warning("twitterapi request failed (attempt %d): %s", attempt + 1, e)
                time.sleep(config.TWITTERAPI_DELAY * (attempt + 1))
        log.warning("twitterapi giving up after %d retries", retries)
        return None

    # ---- nitter (best-effort) ----
    def _fetch_nitter(self, limit: int) -> list[RawItem]:
        handle = self.cfg.handle
        if not handle:
            return []
        rss = f"{config.X_NITTER_BASE.rstrip('/')}/{handle}/rss"
        try:
            import httpx
            from xml.etree import ElementTree as ET

            resp = httpx.get(rss, timeout=20, follow_redirects=True)
            resp.raise_for_status()
            root = ET.fromstring(resp.text)
        except Exception as e:  # noqa: BLE001 - nitter is unreliable; degrade to manual
            log.warning("nitter fetch failed for %s: %s", handle, e)
            return []
        out: list[RawItem] = []
        for item in root.iter("item"):
            link = (item.findtext("link") or "").strip()
            text = (item.findtext("description") or item.findtext("title") or "").strip()
            if not text:
                continue
            out.append(self._make_item(link or f"nitter://{handle}", text,
                                       _parse_date(item.findtext("pubDate"))))
        return out

    def _make_item(self, url: str, text: str, published: datetime | None) -> RawItem:
        return RawItem(
            kol_id=self.cfg.kol_id,
            source=SourceEnum.X,
            url=url,
            published_at=published,
            text=text,
            fetched_at=datetime.now(timezone.utc),
        )


def _extract_tweets(payload: dict) -> list[dict]:
    """twitterapi.io nests tweets under data.tweets (pagination fields are top-level)."""
    block = payload.get("data")
    if isinstance(block, dict):
        return block.get("tweets") or []
    if isinstance(block, list):
        return block
    return payload.get("tweets") or []  # defensive: tolerate a flat shape


def _parse_date(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):  # epoch seconds
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%a, %d %b %Y %H:%M:%S %z",
                "%a %b %d %H:%M:%S %z %Y", "%Y/%m/%d"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
