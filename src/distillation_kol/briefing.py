"""Daily briefing: condense one day's imported video(s) into a readable Chinese digest.

Workflow: import the day's video (`dkol ingest --file ...`) then `dkol brief` to get
a briefing of that day, saved under consults/<date>/ like other reports.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
from pathlib import Path

from . import config
from .config import load_kols
from .models import BeliefUnit
from .store import Store

log = logging.getLogger(__name__)

BRIEF_SYSTEM = """\
你是专业财经编辑，为投资者把 {name} 在 {day} 这期视频浓缩成一份简报。忠实原意、\
不编造、不加入视频里没有的信息。用中文，Markdown 结构：

## 📌 一句话概述
## 🌐 大盘与板块（标普 / 纳指 / 半导体等的判断与关键点位）
## 📈 个股要点（逐个：**代码** — 看多/看空/中性 — 关键逻辑 + 他给的支撑/压力点位）
## ⚠️ 风险与需要关注的信号
## 🎯 操作倾向（若他明确表达，否则省略）

要求：简明扼要，全文控制在 ~600 字以内；保留具体点位/数字；不确定的不要写。"""


def build_brief_user(name: str, day: str, transcript: str) -> str:
    return (f"KOL：{name}\n日期：{day}\n\n视频转写：\n---\n{transcript}\n---\n"
            "请据此生成当期简报。")


@dataclass
class BriefingResult:
    text: str
    kol_name: str
    day: date | None
    beliefs: list[BeliefUnit] = field(default_factory=list)
    video_urls: list[str] = field(default_factory=list)
    cached: bool = False  # True when returned from the persistent cache (no LLM call)


def _cache_path(
    kol_id: str,
    day: date,
    db_path: str | Path | None = None,
) -> Path:
    identity = config.db_path_identity(db_path)
    default_identity = config.db_path_identity(config.DB_PATH)
    suffix = ""
    if identity != default_identity:
        suffix = f"_{sha256(identity.encode('utf-8')).hexdigest()[:12]}"
    return Path(config.BRIEF_CACHE_DIR) / f"{kol_id}_{day.isoformat()}{suffix}.md"


def load_cached_briefing(
    kol_id: str,
    day: date,
    db_path: str | Path | None = None,
) -> str | None:
    """Return a persisted briefing without invoking the LLM."""
    path = _cache_path(kol_id, day, db_path)
    if not path.exists():
        return None
    return path.read_text(encoding="utf-8").strip()


def _latest_day(conn, kol_id: str) -> date | None:
    row = conn.execute(
        "SELECT MAX(substr(published_at,1,10)) d FROM raw_items WHERE kol_id=?", (kol_id,)
    ).fetchone()
    return date.fromisoformat(row["d"]) if row and row["d"] else None


def available_days(
    kol_id: str,
    db_path: str | Path | None = None,
) -> list[date]:
    """Distinct dates that have imported video(s), newest first (for the UI picker)."""
    with Store(config.resolve_db_path(db_path)) as st:
        rows = st.conn.execute(
            "SELECT DISTINCT substr(published_at,1,10) d FROM raw_items "
            "WHERE kol_id=? AND published_at IS NOT NULL ORDER BY d DESC", (kol_id,),
        ).fetchall()
    return [date.fromisoformat(r["d"]) for r in rows if r["d"]]


def build_briefing(
    kol_id: str,
    day: date | None = None,
    call=None,
    force: bool = False,
    db_path: str | Path | None = None,
) -> BriefingResult:
    """Generate (or load) a briefing for one day's video(s).

    Read-through persistent cache: once generated, the raw text is stored under
    config.BRIEF_CACHE_DIR and reused only for the same normalized database path.
    The default database keeps the legacy <kol>_<day>.md filename. Pass force=True
    to regenerate (e.g. a fresh import for that day, or the dashboard's 🔄 button).
    `call` defaults to llm.call_text.
    """
    if call is None:
        from .llm import call_text as call

    cfg = load_kols()[kol_id]
    resolved_db_path = config.resolve_db_path(db_path)
    with Store(resolved_db_path) as st:
        conn = st.conn
        if day is None:
            day = _latest_day(conn, kol_id)
        if day is None:
            return BriefingResult("（该 KOL 暂无视频数据）", cfg.name, None)
        iso = day.isoformat()
        rows = conn.execute(
            "SELECT url, text FROM raw_items WHERE kol_id=? AND substr(published_at,1,10)=? "
            "ORDER BY url", (kol_id, iso),
        ).fetchall()
        brows = conn.execute(
            "SELECT * FROM beliefs WHERE kol_id=? AND substr(effective_date,1,10)=? "
            "ORDER BY subject", (kol_id, iso),
        ).fetchall()
        beliefs = [Store._row_to_belief(r) for r in brows]

    if not rows:
        return BriefingResult(f"（{iso} 当天没有已导入的视频）", cfg.name, day)

    urls = [r["url"] for r in rows]
    cache = _cache_path(kol_id, day, resolved_db_path)
    if not force and (
        text := load_cached_briefing(kol_id, day, resolved_db_path)
    ) is not None:
        return BriefingResult(text, cfg.name, day, beliefs, urls, cached=True)

    transcript = "\n\n".join(r["text"] for r in rows)
    text = call(
        BRIEF_SYSTEM.format(name=cfg.name, day=iso),
        build_brief_user(cfg.name, iso, transcript),
        model=config.RESEARCH_MODEL,
        max_tokens=2000,
    ).strip()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(text, encoding="utf-8")
    return BriefingResult(text, cfg.name, day, beliefs, urls, cached=False)
