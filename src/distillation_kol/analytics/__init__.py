"""Read model for the stock dashboard.

Turns the KOL's beliefs (all statuses, so the full history shows on a timeline)
into per-ticker, date-ordered notes with support/resistance price levels parsed
out of the free text. No external market data — purely what the KOL said.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date

# Tickers/labels that represent the broad market or sector indices, grouped into
# a single "大盘 / Market" tab rather than getting their own per-stock tab.
# The broad-market groups shown in the 大盘 tab (sector ETFs like 半导体/IGV get
# their own stock-style tabs instead).
INDEX_TICKERS = {"标普500", "纳斯达克"}

# Merge tickers that refer to the same thing so they share one tab.
_TICKER_ALIASES = {
    "GOOG": "GOOGL", "BRK.B": "BRK", "BRK.A": "BRK",
    "谷歌": "GOOGL", "英伟达": "NVDA", "特斯拉": "TSLA", "微软": "MSFT",
    "SpaceX": "SPCX",
    # broad-market index / ETF consolidation -> 标普500 & 纳斯达克
    "SPX": "标普500", "SPY": "标普500", "标普": "标普500", "S&P": "标普500", "S&P500": "标普500",
    "大盘": "标普500", "Market": "标普500", "market": "标普500",
    "纳指": "纳斯达克", "NDX": "纳斯达克", "IXIC": "纳斯达克", "QQQ": "纳斯达克",
    # semiconductor index/ETF -> 半导体 (its own tab)
    "SOX": "半导体", "SOXX": "半导体", "SMH": "半导体",
}

# Baskets that should be attributed to each of several individual stocks.
_BASKET_PREFIXES = ("四大科技", "Big Tech")
_BASKET_TARGETS = ["MSFT", "GOOGL", "AMZN", "META"]


def normalize_ticker(ticker: str) -> str:
    """Canonicalize a ticker so aliases (e.g. GOOG/GOOGL, SPY/SPX→标普500) collapse."""
    t = (ticker or "").strip()
    return _TICKER_ALIASES.get(t, t)


def expand_subject(subject: str) -> list[str]:
    """Map a belief subject to the ticker(s) it belongs under.

    A basket like '四大科技资本支出' is attributed to each of the four big-tech names
    so its point shows on every relevant timeline; everything else maps to one
    canonical ticker.
    """
    s = (subject or "").strip()
    if any(s.startswith(p) for p in _BASKET_PREFIXES):
        return list(_BASKET_TARGETS)
    return [normalize_ticker(s)]

# A price level: a 2-5 digit number (optional decimal, optional $), possibly a
# range joined by -, –, ~ or 到. We drop numbers that are clearly dates/years,
# times, percentages or large monetary figures rather than chart levels.
_NUM = r"\$?\d{2,5}(?:\.\d+)?"
_RANGE_RE = re.compile(rf"{_NUM}\s*[-–~到]\s*{_NUM}")
_SINGLE_RE = re.compile(_NUM)
# A unit immediately AFTER a number that means it's not a price level:
# 年/月/日/号 (date), 分/秒 (time), 期/季/周 (period/count), %/亿/万 (pct/large money).
_NOISE_AFTER = re.compile(
    r"^\s*(?:%|％|年|月|日|号|號|分|秒|期|季|周|週|天|亿|万亿|万|倍|billion|trillion|bn)"
)
# 2-digit numbers in this range read as a two-digit year (e.g. 27年 = 2027).
_YEAR_LIKE = re.compile(r"^\d{2}$")
_BARE_2DIGIT = re.compile(r"^\d{2}$")

_SUPPORT_KW = ("支撑", "撑", "support", "下方", "低点")
_RESIST_KW = ("压力", "阻力", "resistance", "上方", "高点", "新高")
# Max char distance between a level and a support/resistance keyword to tag it.
_MAX_KW_DIST = 25


def _clean(tok: str) -> str:
    return tok.replace("$", "").strip()


def _is_noise(text: str, end: int, token: str = "") -> bool:
    if _NOISE_AFTER.match(text[end : end + 6]):
        return True
    # Year lists like "27、28年" / "27和28年": every part is a 2-digit year (20-40)
    # and a 年 follows shortly after -> treat the whole token as years, not levels.
    parts = re.findall(r"\d+", token)
    if parts and all(_YEAR_LIKE.match(p) and 20 <= int(p) <= 40 for p in parts):
        if "年" in text[end : end + 6]:
            return True
    return False


def extract_levels(text: str) -> tuple[list[str], list[str], list[str]]:
    """Return (all_levels, support_levels, resistance_levels) found in text.

    Ranges are captured whole (e.g. '311-325'); standalone numbers that are part
    of a range are not double-counted. Support/resistance are tagged by the
    NEAREST keyword on either side (proximity), so adjacent support and resistance
    clauses don't cross-contaminate.
    """
    text = text or ""
    spans: list[tuple[int, int, str]] = []
    for m in _RANGE_RE.finditer(text):
        if not _is_noise(text, m.end(), m.group()):
            spans.append((m.start(), m.end(), _clean(m.group())))
    covered = [(s, e) for s, e, _ in spans]
    for m in _SINGLE_RE.finditer(text):
        if any(s <= m.start() < e for s, e in covered):
            continue
        if _is_noise(text, m.end(), m.group()):
            continue
        spans.append((m.start(), m.end(), _clean(m.group())))
    spans.sort()

    sup_pos = [m.start() for kw in _SUPPORT_KW for m in re.finditer(re.escape(kw), text)]
    res_pos = [m.start() for kw in _RESIST_KW for m in re.finditer(re.escape(kw), text)]

    def _nearest(positions: list[int], start: int, end: int) -> float:
        if not positions:
            return float("inf")
        return min(min(abs(p - start), abs(p - end)) for p in positions)

    all_levels: list[str] = []
    support: list[str] = []
    resist: list[str] = []
    for start, end, tok in spans:
        all_levels.append(tok)
        ds, dr = _nearest(sup_pos, start, end), _nearest(res_pos, start, end)
        if min(ds, dr) <= _MAX_KW_DIST:
            (support if ds <= dr else resist).append(tok)
    # A bare 2-digit integer is only a credible price level when it sits next to a
    # support/resistance keyword; otherwise it's almost always a year/count/percent.
    tagged = set(support) | set(resist)
    all_levels = [x for x in all_levels if not (_BARE_2DIGIT.match(x) and x not in tagged)]
    return _dedup(all_levels), _dedup(support), _dedup(resist)


def _dedup(xs: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for x in xs:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


@dataclass
class StockNote:
    ticker: str
    date: date | None
    stance: str
    note: str
    quote: str
    source_url: str
    levels: list[str] = field(default_factory=list)
    support: list[str] = field(default_factory=list)
    resistance: list[str] = field(default_factory=list)


def is_index(ticker: str) -> bool:
    return ticker in INDEX_TICKERS


def build_notes(conn: sqlite3.Connection, kol_id: str) -> dict[str, list[StockNote]]:
    """Per-ticker, date-ascending notes across ALL belief statuses (full history)."""
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """SELECT subject, stance, statement, quote, effective_date, source_url
           FROM beliefs WHERE kol_id=?
           ORDER BY subject, effective_date""",
        (kol_id,),
    ).fetchall()
    notes: dict[str, list[StockNote]] = {}
    for r in rows:
        text = f"{r['statement']} {r['quote']}"
        levels, sup, res = extract_levels(text)
        d = date.fromisoformat(r["effective_date"]) if r["effective_date"] else None
        for ticker in expand_subject(r["subject"]):
            notes.setdefault(ticker, []).append(
                StockNote(
                    ticker=ticker,
                    date=d,
                    stance=r["stance"],
                    note=r["statement"] or "",
                    quote=r["quote"] or "",
                    source_url=r["source_url"] or "",
                    levels=levels,
                    support=sup,
                    resistance=res,
                )
            )
    # aliases/baskets merged out of subject order, so re-sort each ticker by date
    for lst in notes.values():
        lst.sort(key=lambda n: (n.date is None, n.date))
    return notes


def ticker_ranking(notes: dict[str, list[StockNote]]) -> list[tuple[str, int]]:
    """Tickers by number of distinct episodes discussed, most-discussed first."""
    return sorted(((t, len({n.date for n in v if n.date}) or len(v)) for t, v in notes.items()),
                  key=lambda kv: kv[1], reverse=True)


_STANCE_SCORE = {"bullish": 1, "bearish": -1, "neutral": 0, "na": 0}


def daily_stance(notes: list[StockNote]) -> list[tuple[date, int, str]]:
    """Collapse per-belief notes into one net stance per episode (date).

    A KOL often makes several remarks about the same ticker in one video; counting
    each as a separate bull/bear vote overstates things. We net the scores per date
    and return (date, net_sign, label) with label in bullish/bearish/neutral.
    """
    by_date: dict[date, int] = {}
    for n in notes:
        if n.date is None:
            continue
        by_date[n.date] = by_date.get(n.date, 0) + _STANCE_SCORE.get(n.stance, 0)
    out: list[tuple[date, int, str]] = []
    for d in sorted(by_date):
        s = by_date[d]
        label = "bullish" if s > 0 else "bearish" if s < 0 else "neutral"
        out.append((d, 1 if s > 0 else -1 if s < 0 else 0, label))
    return out
