"""Market price data (yfinance) for overlaying the KOL's called levels on a chart.

Only used by the dashboard. Network failures degrade gracefully to an empty frame
so the dashboard falls back to the sentiment view rather than erroring.
"""

from __future__ import annotations

import logging
import re
from datetime import date

import pandas as pd

log = logging.getLogger(__name__)

# Map internal subjects to yfinance symbols. ETFs/tickers that are already valid
# map to themselves implicitly; here we only special-case indices and CN labels.
_SYMBOL_MAP = {
    # canonical market groups -> their ETF proxies
    "标普500": "SPY", "纳斯达克": "QQQ", "半导体": "SOXX",
    # remaining CN labels / index aliases (in case they reach here un-normalized)
    "标普": "SPY", "纳指": "QQQ", "SPX": "^GSPC",
    "道指": "^DJI", "DJI": "^DJI", "SOX": "^SOX", "VIX": "^VIX",
    "谷歌": "GOOGL", "英伟达": "NVDA", "特斯拉": "TSLA", "微软": "MSFT",
}

# Subjects that have no tradable price series (pure baskets / concepts).
_UNRESOLVABLE = {"四大科技", "Big Tech", "Market", "大盘"}

_TICKER_RE = re.compile(r"^[A-Z][A-Z.\-]{0,5}$")  # looks like a US ticker


def resolve_symbol(ticker: str) -> str | None:
    """Return a yfinance symbol for a subject, or None if it isn't a tradable name."""
    t = (ticker or "").strip()
    if t in _UNRESOLVABLE:
        return None
    if t in _SYMBOL_MAP:
        return _SYMBOL_MAP[t]
    return t if _TICKER_RE.match(t) else None


_OHLC = ["Date", "Open", "High", "Low", "Close"]


def fetch_prices(symbol: str, start: date, end: date) -> pd.DataFrame:
    """Daily OHLC candles as a DataFrame[Date, Open, High, Low, Close]; empty on failure."""
    try:
        import yfinance as yf

        raw = yf.download(symbol, start=start.isoformat(), end=end.isoformat(),
                          progress=False, auto_adjust=True)
    except Exception as e:  # noqa: BLE001 - network/parse errors are non-fatal
        log.warning("price fetch failed for %s: %s", symbol, e)
        return pd.DataFrame(columns=_OHLC)
    if raw is None or raw.empty:
        return pd.DataFrame(columns=_OHLC)
    # yfinance returns a (Price, Ticker) MultiIndex for single-symbol calls; flatten it.
    if isinstance(raw.columns, pd.MultiIndex):
        raw.columns = raw.columns.get_level_values(0)
    df = raw.reset_index()
    date_col = "Date" if "Date" in df.columns else df.columns[0]
    missing = [c for c in ("Open", "High", "Low", "Close") if c not in df.columns]
    if missing:
        log.warning("price frame for %s missing columns %s", symbol, missing)
        return pd.DataFrame(columns=_OHLC)
    out = df[[date_col, "Open", "High", "Low", "Close"]].copy()
    out.columns = _OHLC
    return out.dropna(subset=["Close"])


def level_bounds(token: str) -> tuple[float, float] | None:
    """Parse a level token into numeric (low, high). Single number -> low==high."""
    nums = re.findall(r"\d+(?:\.\d+)?", token or "")
    if not nums:
        return None
    vals = [float(x) for x in nums]
    return (min(vals), max(vals))
