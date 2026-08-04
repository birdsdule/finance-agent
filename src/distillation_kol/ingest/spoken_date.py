"""Extract the date a KOL speaks aloud at the start of a video.

RhinoFinance opens every episode with something like
    "现在是美东时间26年8月3号,周一晚上的8点10分"
That spoken date is the actual market day he discusses — more authoritative than a
filename or YouTube upload date (which is usually the next day).

Whisper transcribes the month/day reliably but the YEAR unreliably (it often hears
"26年" as "2020年" or "20年"). So we take the month/day from speech and anchor the
year to a known reference date (the filename/upload date), with a Dec/Jan boundary
correction. Traditional 號 and simplified 号 are both accepted.
"""

from __future__ import annotations

import logging
import re
from datetime import date

log = logging.getLogger(__name__)

# e.g. "26年8月3号" / "2020年 6月 22號" / "26年 12 月 31 日"
_DATE_RE = re.compile(r"(\d{2,4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[号號日]")

# Weekday words -> Python weekday() (Mon=0). Used only as an optional sanity log.
_WEEKDAY = {
    "一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6,
}
_WEEKDAY_RE = re.compile(r"周([一二三四五六日天])|週([一二三四五六日天])|星期([一二三四五六日天])")

# Only look near the start where the greeting lives.
_HEAD_CHARS = 200


def extract_spoken_date(text: str, anchor: date | None = None) -> date | None:
    """Parse the spoken month/day from the opening line and anchor the year.

    `anchor` is a known reference date (filename/upload date). The year is taken
    from it (Whisper's spoken year is unreliable), with a year-boundary fix so a
    December episode processed in January still lands in the right year.

    Returns the resolved date, or None if no spoken date is found or it's invalid.
    """
    if not text:
        return None
    m = _DATE_RE.search(text[:_HEAD_CHARS])
    if not m:
        return None
    month, day = int(m.group(2)), int(m.group(3))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None

    year = _resolve_year(m.group(1), month, anchor)
    try:
        resolved = date(year, month, day)
    except ValueError:
        return None

    if anchor is not None:
        wd = _spoken_weekday(text[:_HEAD_CHARS])
        if wd is not None and resolved.weekday() != wd:
            log.info("spoken weekday (%d) != resolved date weekday (%d) for %s",
                     wd, resolved.weekday(), resolved)
    return resolved


def _resolve_year(raw_year: str, month: int, anchor: date | None) -> int:
    """Pick the year: anchor's year (spoken year is unreliable) with Dec/Jan fix.

    Falls back to normalizing the spoken 2-digit year only when there's no anchor.
    """
    if anchor is None:
        y = int(raw_year)
        return 2000 + y if y < 100 else y  # best effort without an anchor
    year = anchor.year
    # Year-boundary: episode near a year edge processed on the other side.
    if month == 12 and anchor.month <= 2:
        year -= 1
    elif month <= 2 and anchor.month == 12:
        year += 1
    return year


def _spoken_weekday(head: str) -> int | None:
    m = _WEEKDAY_RE.search(head)
    if not m:
        return None
    ch = next((g for g in m.groups() if g), None)
    return _WEEKDAY.get(ch) if ch else None
