"""Streamlit dashboard: one tab per stock + a market/大盘 tab.

Each tab shows the KOL's date-ordered stance, support/resistance levels, and key
points — purely from what he said (no external price feed). Rendering only; all
parsing lives in analytics/__init__.py (unit-tested).

Launched via `dkol dashboard` (which runs `streamlit run` on this file).
"""

from __future__ import annotations

import argparse
import html
import sys
from pathlib import Path

import altair as alt
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from distillation_kol import config
from datetime import timedelta
from distillation_kol.analytics import (
    StockNote,
    build_notes,
    daily_stance,
    is_index,
    ticker_ranking,
)
from distillation_kol.analytics import prices as _prices
from distillation_kol.analytics.prices import level_bounds, resolve_symbol
from distillation_kol.briefing import available_days, build_briefing
from distillation_kol.config import load_kols
from distillation_kol.store import Store

STANCE_SCORE = {"bullish": 1, "bearish": -1, "neutral": 0, "na": 0}
STANCE_TEXT = {"bullish": "看多", "bearish": "看空", "neutral": "中性", "na": "—"}
STANCE_CLASS = {"bullish": "bull", "bearish": "bear", "neutral": "flat", "na": "flat"}

# --- palette (financial dark) ---
BULL = "#16c784"
BEAR = "#ea3943"
FLAT = "#8a93a6"
BULL_FILL = "rgba(22,199,132,0.13)"   # translucent green band for support zones
BEAR_FILL = "rgba(234,57,67,0.13)"    # translucent red band for resistance zones


def _fmt_price(v: float) -> str:
    """Compact number for a level label: 665, 686.5, 7453 (drops trailing zeros)."""
    return f"{v:g}"

CSS = f"""
<style>
:root {{
  --bg:#0b0f17; --panel:#141a24; --panel2:#1b222e; --border:#232c3b;
  --text:#e7ecf3; --muted:#8b97a8; --bull:{BULL}; --bear:{BEAR}; --flat:{FLAT};
}}
.stApp {{ background: radial-gradient(1200px 600px at 20% -10%, #16202e 0%, var(--bg) 55%); }}
.block-container {{ padding-top: 2.2rem; max-width: 1300px; }}
#MainMenu, footer {{ visibility: hidden; }}
/* dark chrome: top header/toolbar + left sidebar (default theme leaves these light) */
[data-testid="stHeader"], [data-testid="stToolbar"] {{ background: transparent; }}
[data-testid="stSidebar"] {{ background: #0e131c; border-right:1px solid var(--border); }}
[data-testid="stSidebar"] * {{ color: var(--text); }}

.hero {{
  background: linear-gradient(135deg, #182234 0%, #10161f 100%);
  border:1px solid var(--border); border-radius:18px; padding:22px 26px; margin-bottom:18px;
  box-shadow: 0 8px 30px rgba(0,0,0,.35);
}}
.hero h1 {{ margin:0; font-size:1.7rem; color:var(--text); letter-spacing:.3px; font-weight:700; }}
.hero p  {{ margin:.35rem 0 0; color:var(--muted); font-size:.92rem; }}

.kpis {{ display:flex; gap:14px; flex-wrap:wrap; margin:6px 0 16px; }}
.kpi {{
  background:var(--panel); border:1px solid var(--border); border-radius:14px;
  padding:14px 18px; min-width:130px; flex:1;
}}
.kpi .label {{ color:var(--muted); font-size:.72rem; text-transform:uppercase; letter-spacing:.08em; }}
.kpi .value {{ color:var(--text); font-size:1.5rem; font-weight:700; margin-top:4px; }}

.badge {{ display:inline-block; padding:3px 11px; border-radius:999px; font-size:.8rem;
  font-weight:700; letter-spacing:.02em; }}
.badge.bull {{ color:var(--bull); background:rgba(22,199,132,.12); border:1px solid rgba(22,199,132,.35); }}
.badge.bear {{ color:var(--bear); background:rgba(234,57,67,.12); border:1px solid rgba(234,57,67,.35); }}
.badge.flat {{ color:var(--flat); background:rgba(138,147,166,.12); border:1px solid rgba(138,147,166,.30); }}

.tl {{ position:relative; margin:6px 0 4px; }}
.card {{
  background:var(--panel); border:1px solid var(--border); border-left:3px solid var(--border);
  border-radius:12px; padding:13px 16px; margin:10px 0;
}}
.card.bull {{ border-left-color:var(--bull); }}
.card.bear {{ border-left-color:var(--bear); }}
.card.flat {{ border-left-color:var(--flat); }}
.card .top {{ display:flex; align-items:center; gap:10px; margin-bottom:8px; }}
.card .date {{ color:var(--muted); font-size:.82rem; font-variant-numeric:tabular-nums; }}
.card .note {{ color:var(--text); font-size:.95rem; line-height:1.5; }}
.card .src {{ color:var(--muted); font-size:.78rem; text-decoration:none; }}
.card .src:hover {{ color:var(--text); }}

.chips {{ margin-top:9px; display:flex; gap:6px; flex-wrap:wrap; }}
.chip {{ font-size:.76rem; padding:2px 9px; border-radius:7px; font-variant-numeric:tabular-nums;
  border:1px solid var(--border); color:var(--muted); background:var(--panel2); }}
.chip.sup {{ color:var(--bull); border-color:rgba(22,199,132,.35); background:rgba(22,199,132,.08); }}
.chip.res {{ color:var(--bear); border-color:rgba(234,57,67,.35); background:rgba(234,57,67,.08); }}
.chip .k {{ color:var(--muted); margin-right:5px; font-size:.7rem; }}

.stTabs [data-baseweb="tab-list"] {{ gap:4px; flex-wrap:wrap; }}
.stTabs [data-baseweb="tab"] {{
  background:var(--panel); border:1px solid var(--border); border-radius:10px 10px 0 0;
  padding:7px 14px; color:var(--muted); font-weight:600;
}}
.stTabs [aria-selected="true"] {{ background:var(--panel2); color:var(--text); }}
</style>
"""


def _badge(stance: str) -> str:
    return f'<span class="badge {STANCE_CLASS.get(stance, "flat")}">{STANCE_TEXT.get(stance, stance)}</span>'


def _sentiment_chart(notes: list[StockNote]):
    daily = daily_stance(notes)  # one net point per episode
    if not daily:
        return None
    df = pd.DataFrame(
        [{"日期": d, "情绪": score, "态度": STANCE_TEXT[label]} for d, score, label in daily]
    )
    base = alt.Chart(df).encode(
        x=alt.X("日期:T", axis=alt.Axis(format="%m-%d", labelColor=FLAT, title=None, grid=False)),
    )
    zero = alt.Chart(pd.DataFrame({"y": [0]})).mark_rule(color="#33405455").encode(y="y:Q")
    line = base.mark_line(color="#5b7cff", strokeWidth=2, interpolate="monotone").encode(
        y=alt.Y("情绪:Q", scale=alt.Scale(domain=[-1.25, 1.25]),
                axis=alt.Axis(values=[-1, 0, 1], labelColor=FLAT, title=None, grid=False)),
    )
    pts = base.mark_circle(size=90, opacity=0.95).encode(
        y="情绪:Q",
        color=alt.Color("态度:N", scale=alt.Scale(
            domain=["看多", "看空", "中性"], range=[BULL, BEAR, FLAT]), legend=None),
        tooltip=["日期:T", "态度:N"],
    )
    return (zero + line + pts).properties(height=200, background="transparent").configure_view(
        stroke=None).configure_axis(domainColor="#2a3444")


def _timeline_html(notes: list[StockNote]) -> str:
    parts = ['<div class="tl">']
    for n in sorted(notes, key=lambda x: (x.date is None, x.date), reverse=True):
        cls = STANCE_CLASS.get(n.stance, "flat")
        d = n.date.isoformat() if n.date else "n.d."
        chips = "".join(f'<span class="chip sup"><span class="k">支撑</span>{html.escape(x)}</span>'
                        for x in n.support)
        chips += "".join(f'<span class="chip res"><span class="k">压力</span>{html.escape(x)}</span>'
                         for x in n.resistance)
        others = [x for x in n.levels if x not in n.support and x not in n.resistance]
        chips += "".join(f'<span class="chip">{html.escape(x)}</span>' for x in others)
        chips_html = f'<div class="chips">{chips}</div>' if chips else ""
        src = (f'<a class="src" href="{html.escape(n.source_url)}" target="_blank">来源 ↗</a>'
               if n.source_url else "")
        parts.append(
            f'<div class="card {cls}">'
            f'<div class="top">{_badge(n.stance)}<span class="date">{d}</span></div>'
            f'<div class="note">{html.escape(n.note)}</div>'
            f'{chips_html}'
            f'<div style="margin-top:8px">{src}</div>'
            f'</div>'
        )
    parts.append("</div>")
    return "".join(parts)


def _kpis(notes: list[StockNote]) -> str:
    daily = daily_stance(notes)  # per-episode net stance
    episodes = len(daily)
    bulls = sum(1 for _, _, lab in daily if lab == "bullish")
    bears = sum(1 for _, _, lab in daily if lab == "bearish")
    latest_label = daily[-1][2] if daily else "na"
    dates = [d for d, _, _ in daily]
    span = f"{min(dates).isoformat()} → {max(dates).isoformat()}" if dates else "—"
    return (
        '<div class="kpis">'
        f'<div class="kpi"><div class="label">讨论期数</div><div class="value">{episodes}</div></div>'
        f'<div class="kpi"><div class="label">最新态度</div><div class="value">{_badge(latest_label)}</div></div>'
        f'<div class="kpi"><div class="label">看多 / 看空（按期）</div>'
        f'<div class="value"><span style="color:{BULL}">{bulls}</span> / '
        f'<span style="color:{BEAR}">{bears}</span></div></div>'
        f'<div class="kpi"><div class="label">时间跨度</div>'
        f'<div class="value" style="font-size:.95rem">{span}</div></div>'
        '</div>'
    )


@st.cache_data(ttl=3600, show_spinner=False)
def _cached_prices(symbol: str, start, end):
    return _prices.fetch_prices(symbol, start, end)


def _level_zones(notes: list[StockNote], attr: str) -> list[tuple[float, float, StockNote]]:
    """Collapse a ticker's level tokens into (low, high, latest-note) zones.

    A single spoken value gives low==high (drawn as a line); a spoken range like
    '665-686' keeps both bounds so it renders as one shaded support/resistance band
    rather than two disconnected lines. Deduped per (low, high), keeping the latest
    note so the band can show his original words and date."""
    best: dict[tuple[float, float], StockNote] = {}
    for n in notes:
        for tok in getattr(n, attr):
            b = level_bounds(tok)
            if not b:
                continue
            cur = best.get(b)
            if cur is None or (n.date and (cur.date is None or n.date >= cur.date)):
                best[b] = n
    return [(lo, hi, note) for (lo, hi), note in sorted(best.items())]


def _price_chart(ticker: str, notes: list[StockNote]):
    """A professional candlestick (K线) figure with his called levels + stance markers.

    Returns a Plotly Figure, or None when the subject has no tradable price series
    or the fetch came back empty (dashboard then falls back to the sentiment view).
    """
    symbol = resolve_symbol(ticker)
    if not symbol:
        return None
    dates = [n.date for n in notes if n.date]
    if not dates:
        return None
    px = _cached_prices(symbol, min(dates) - timedelta(days=7), max(dates) + timedelta(days=7))
    if px is None or px.empty or not {"Open", "High", "Low", "Close"}.issubset(px.columns):
        return None

    pmin, pmax = float(px["Low"].min()), float(px["High"].max())
    lo, hi = pmin * 0.6, pmax * 1.4  # only draw levels near real price (auto-drops noise)
    xmin, xmax = px["Date"].min(), px["Date"].max()

    fig = go.Figure()
    fig.add_trace(go.Candlestick(
        x=px["Date"], open=px["Open"], high=px["High"], low=px["Low"], close=px["Close"],
        increasing_line_color=BULL, increasing_fillcolor=BULL,
        decreasing_line_color=BEAR, decreasing_fillcolor=BEAR,
        line_width=1, whiskerwidth=0.35, name="K线", showlegend=False,
    ))

    def _add_levels(zones: list[tuple[float, float, StockNote]], color: str,
                    kind: str, fill: str) -> None:
        for lv, hv, n in zones:
            if hv < lo or lv > hi:  # zone entirely outside the near-price band -> noise
                continue
            note = (n.note[:90] + "…") if len(n.note) > 90 else n.note
            d = n.date.isoformat() if n.date else "n.d."
            rng = _fmt_price(lv) if lv == hv else f"{_fmt_price(lv)}–{_fmt_price(hv)}"
            label = f"{kind} {rng}<br>{d}<br>{note}"
            if lv == hv:  # single value -> dashed line
                fig.add_trace(go.Scatter(
                    x=[xmin, xmax], y=[lv, lv], mode="lines",
                    line=dict(color=color, width=1.2, dash="dash"), opacity=0.6,
                    showlegend=False, hoverinfo="text", hovertext=[label, label],
                ))
            else:  # range -> shaded band (hover anywhere inside shows his words)
                fig.add_trace(go.Scatter(
                    x=[xmin, xmax, xmax, xmin, xmin], y=[lv, lv, hv, hv, lv],
                    fill="toself", fillcolor=fill, mode="lines",
                    line=dict(color=color, width=1, dash="dot"), opacity=0.85,
                    hoveron="fills", hoverinfo="text", text=label, showlegend=False,
                ))
            fig.add_annotation(
                x=xmax, y=hv, text=rng, showarrow=False, xanchor="left", xshift=4,
                font=dict(color=color, size=11), bgcolor="rgba(11,15,23,0.65)",
            )

    _add_levels(_level_zones(notes, "support"), BULL, "支撑", BULL_FILL)
    _add_levels(_level_zones(notes, "resistance"), BEAR, "压力", BEAR_FILL)

    ds = daily_stance(notes)
    mk = pd.DataFrame([{"episode": pd.Timestamp(d), "态度": STANCE_TEXT[lab]} for d, _, lab in ds])
    if not mk.empty:
        mk["episode"] = pd.to_datetime(mk["episode"]).astype("datetime64[ns]")
        pxd = px[["Date", "Close"]].copy()
        pxd["Date"] = pd.to_datetime(pxd["Date"]).astype("datetime64[ns]")
        pxd = pxd.sort_values("Date")
        merged = pd.merge_asof(mk.sort_values("episode"), pxd,
                               left_on="episode", right_on="Date",
                               direction="nearest", tolerance=pd.Timedelta("5D"))
        merged = merged.dropna(subset=["Close"])  # drop episodes with no nearby trading day
        for label, color, sym in (("看多", BULL, "triangle-up"),
                                  ("看空", BEAR, "triangle-down"),
                                  ("中性", FLAT, "circle")):
            sub = merged[merged["态度"] == label]
            if sub.empty:
                continue
            fig.add_trace(go.Scatter(
                x=sub["Date"], y=sub["Close"], mode="markers", name=label,
                marker=dict(color=color, size=11, symbol=sym,
                            line=dict(color="#0b0f17", width=1)),
                hoverinfo="text",
                hovertext=[f"{label}｜{ts.date().isoformat()}｜{c:.2f}"
                           for ts, c in zip(sub["Date"], sub["Close"])],
            ))

    fig.update_layout(
        height=440, margin=dict(l=8, r=58, t=8, b=8),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=FLAT, size=11),
        hovermode="closest",
        hoverlabel=dict(bgcolor="#141a24", bordercolor="#232c3b",
                        font=dict(color="#e7ecf3", size=12)),
        dragmode="pan",
        legend=dict(orientation="h", yanchor="bottom", y=1.0, xanchor="left", x=0,
                    bgcolor="rgba(0,0,0,0)", font=dict(color=FLAT)),
        xaxis=dict(showgrid=False, color=FLAT,
                   rangeslider=dict(visible=True, thickness=0.07, bgcolor="#0e131c")),
        yaxis=dict(showgrid=True, gridcolor="#1c2534", zeroline=False,
                   side="right", tickformat=".2f", color=FLAT),
    )
    return fig


def _render_ticker(ticker: str, notes: list[StockNote]) -> None:
    st.markdown(_kpis(notes), unsafe_allow_html=True)
    price = _price_chart(ticker, notes)
    if price is not None:
        st.caption("K线走势 · 🟢支撑 / 🔴压力 为他所说点位（单值为线、**区间为色带**，悬停看原话/日期）· 三角/圆点为他当期态度 · 可拖动缩放")
        st.plotly_chart(price, width="stretch",
                        config={"displaylogo": False, "scrollZoom": True,
                                "modeBarButtonsToRemove": ["select2d", "lasso2d"]})
    else:
        chart = _sentiment_chart(notes)
        if chart is not None:
            st.caption("情绪随时间（+1 看多 / −1 看空）· 该标的无实盘行情")
            st.altair_chart(chart, width="stretch")
    st.markdown(_timeline_html(notes), unsafe_allow_html=True)


def _render_briefing_tab(kol_id: str) -> None:
    days = available_days(kol_id)
    if not days:
        st.info("暂无已导入的视频。用 `dkol ingest --kol %s --file <音频/视频>` 导入后即可生成简报。" % kol_id)
        return
    c1, c2 = st.columns([3, 1])
    day = c1.selectbox("选择日期", options=days, format_func=lambda d: d.isoformat(), index=0)
    with c2:
        st.write("")
        st.write("")
        regen = st.button("🔄 重新生成")
    # Persistent cache lives on disk (build_briefing). A normal view reads it back
    # instantly; only 🔄 forces a fresh LLM generation and overwrites the cache.
    with st.spinner("正在生成简报…" if regen else "正在载入简报…"):
        res = build_briefing(kol_id, day, force=regen)
    if res.cached and not regen:
        st.caption("✅ 已读取本地缓存（未重新生成）·点「🔄 重新生成」可用最新模型重算")
    st.markdown(res.text)
    st.download_button("⬇️ 下载简报 Markdown", res.text,
                       file_name=f"{kol_id}_{day.isoformat()}_brief.md", mime="text/markdown")


def render(db_path: Path, kol_id: str, top_n: int) -> None:
    st.set_page_config(page_title="KOL 股票观点面板", page_icon="📈", layout="wide")
    st.markdown(CSS, unsafe_allow_html=True)
    kols = load_kols()
    name = kols[kol_id].name if kol_id in kols else kol_id

    with Store(db_path) as store:
        notes = build_notes(store.conn, kol_id)
    if not notes:
        st.warning("暂无数据。先运行 `dkol distill --kol <id>` 生成信念。")
        return

    ranking = ticker_ranking(notes)
    rank_map = dict(ranking)
    total_notes = sum(rank_map.values())
    st.markdown(
        f'<div class="hero"><h1>📈 {html.escape(name)} · 股票观点面板</h1>'
        f'<p>{len(ranking)} 个标的 · {total_notes} 条观点 · 按日期的态度、支撑/压力点位与关键判断 '
        f'（仅来自其本人表述，未接入真实行情）</p></div>',
        unsafe_allow_html=True,
    )

    index_tickers = [t for t, _ in ranking if is_index(t)]
    stock_tickers = [t for t, _ in ranking if not is_index(t)][:top_n]

    tab_labels = ["📋 每日简报", "📊 大盘"] + [f"{t} · {rank_map[t]}" for t in stock_tickers]
    tabs = st.tabs(tab_labels)

    with tabs[0]:
        _render_briefing_tab(kol_id)

    with tabs[1]:
        if not index_tickers:
            st.info("未识别到大盘/指数类标的。")
        for t in index_tickers:
            st.markdown(f"#### {t}")
            _render_ticker(t, notes[t])
            st.divider()

    for tab, ticker in zip(tabs[2:], stock_tickers):
        with tab:
            _render_ticker(ticker, notes[ticker])


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--db", default=str(config.DB_PATH))
    p.add_argument("--kol", default="yt_blogger")
    p.add_argument("--top", type=int, default=10)
    args, _unknown = p.parse_known_args(argv)
    return args


def main() -> None:
    # Streamlit passes our args after a literal "--". If it's absent (e.g. under
    # AppTest), fall back to defaults rather than parsing Streamlit's own argv.
    argv = sys.argv[1:]
    argv = argv[argv.index("--") + 1:] if "--" in argv else []
    args = _parse_args(argv)

    kol_keys = list(load_kols().keys())
    default_kol = args.kol if args.kol in kol_keys else (kol_keys[0] if kol_keys else args.kol)
    with st.sidebar:
        st.markdown("### ⚙️ 设置")
        kol_choice = st.selectbox("KOL", options=kol_keys or [args.kol],
                                  index=(kol_keys.index(default_kol) if kol_keys else 0))
        top_n = st.slider("显示前 N 支个股", 3, 25, args.top)
    render(Path(args.db), kol_choice, top_n)


if __name__ == "__main__":
    main()
