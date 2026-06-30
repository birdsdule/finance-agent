"""Ingest source abstraction + shared helpers (VTT subtitle parsing)."""

from __future__ import annotations

import re
from typing import Protocol

from ..config import KOLConfig
from ..models import RawItem


class Source(Protocol):
    """A content source for one KOL. Returns only items not already stored."""

    def fetch_new(self, known_urls: set[str], limit: int, full: bool = False) -> list[RawItem]: ...


def build_source(cfg: KOLConfig) -> Source:
    """Dispatch to the concrete source for this KOL's platform."""
    if cfg.source == "youtube":
        from .youtube_source import YouTubeSource

        return YouTubeSource(cfg)
    if cfg.source == "x":
        from .x_source import XSource

        return XSource(cfg)
    raise ValueError(f"unknown source: {cfg.source}")


# --- VTT subtitle parsing (pure, unit-tested) ---

_TS_LINE = re.compile(r"\d\d:\d\d:\d\d[.,]\d\d\d\s*-->")
_INLINE_TAG = re.compile(r"<[^>]+>")  # <00:00:01.000>, <c>, </c>
_HEADER = re.compile(r"^(WEBVTT|Kind:|Language:|NOTE\b|STYLE\b|Region:)", re.IGNORECASE)


def vtt_to_text(vtt: str) -> str:
    """Strip a VTT/auto-caption file down to clean, de-duplicated plain text.

    Handles YouTube auto-caption quirks: rolling/repeated lines, inline
    <timestamp> tags, cue numbers, and header/NOTE blocks.
    """
    out: list[str] = []
    prev = ""
    for raw in vtt.splitlines():
        line = raw.strip()
        if not line or line.isdigit() or _TS_LINE.search(line) or _HEADER.match(line):
            continue
        line = _INLINE_TAG.sub("", line).strip()
        line = line.replace("&nbsp;", " ").replace("&amp;", "&")
        if not line or line == prev:
            continue
        # auto-captions often repeat the tail of the previous line; skip pure prefixes
        if prev and (prev.endswith(line) or line in prev):
            continue
        out.append(line)
        prev = line
    return "\n".join(out).strip()
