"""Daily briefing: condense one day's imported video(s) into a readable Chinese digest.

Workflow: import the day's video (`dkol ingest --file ...`) then `dkol brief` to get
a briefing of that day, saved under consults/<date>/ like other reports.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from . import config
from .config import load_kols
from .file_lock import advisory_file_lock
from .models import BeliefUnit
from .store import Store

log = logging.getLogger(__name__)

BRIEF_SYSTEM = """\
你是专业买方投研助理，为投资者把 {name} 在 {day} 这期视频整理成一份信息密度高、\
可直接用于盘前/盘后复盘的专业日报。必须忠实原意，不编造，不使用视频之外的行情或事实。
用中文 Markdown，按视频实际内容组织以下结构；没有有效信息的章节可以省略：

## 📌 一句话概述
用 1–2 句话概括当期最重要的市场判断、主线和风险。

## 🧭 核心结论
列出 3–6 条最高优先级结论，说明他看多/看空/中性的对象以及主要原因。

## 🌐 大盘与宏观
分别整理标普、纳指、半导体及他实际提到的宏观因素。每项尽量包括：
- 当前方向与所处阶段；
- 判断依据和逻辑链；
- 支撑、压力、目标区间；
- 转强/转弱的确认信号及判断失效条件。

## 🧩 板块与交易主线
整理资金轮动、行业强弱、业绩/政策/流动性等催化剂，以及可能持续的时间窗口。

## 📈 个股作战地图
逐个标的使用以下格式（只写视频提到的信息）：
### **代码/名称** — 看多 / 看空 / 中性
- **核心逻辑**：基本面、估值、资金面或技术面的完整因果链。
- **关键点位**：支撑区间、压力区间、目标位；区间必须完整保留，不拆成孤立价格。
- **催化剂/时间节点**：财报、解禁、产品、政策等明确事件。
- **确认与失效**：什么信号确认判断，什么条件意味着原判断失效。
- **操作倾向**：仅在他明确给出建仓、加减仓、等待或止损意见时填写。

## 📅 事件与观察清单
按时间或优先级列出下一步要跟踪的事件、价格信号和可能影响。

## ⚠️ 风险与反方情景
说明他明确提到的风险、观点成立的前提，以及市场可能走向相反方向的条件。

## 🎯 今日操作清单
把明确表达的行动压缩为可执行清单；没有明确操作建议则省略。

要求：
1. 全文以 1200–1800 个中文字符为目标，信息较多时最多 2200 字；避免重复和空话。
2. 保留所有重要数字、价格和区间，并注明对应的指数/板块/个股，不能把 SOX 等板块点位\
错误归到某只个股。
3. 年份、日期、百分比、财报数字不能误写成支撑/压力位。
4. 只有视频明确提到与过去观点不同或发生变化时，才写“观点变化”；不得自行推断。
5. 无法确定、转写含糊或视频未提及的内容不要补全；不提供视频之外的投资建议。"""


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


def _legacy_cache_path(kol_id: str, day: date) -> Path:
    return Path(config.BRIEF_CACHE_DIR) / f"{kol_id}_{day.isoformat()}.md"


def _legacy_cache_binding_path(kol_id: str, day: date) -> Path:
    path = _legacy_cache_path(kol_id, day)
    return path.with_suffix(f"{path.suffix}.binding.json")


def _legacy_cache_binding_lock_path(kol_id: str, day: date) -> Path:
    path = _legacy_cache_path(kol_id, day)
    return path.with_suffix(f"{path.suffix}.binding.lock")


def _read_legacy_cache_binding(path: Path) -> str | None:
    try:
        binding = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(binding, dict) or binding.get("version") != 1:
        return None
    identity = binding.get("database_identity")
    digest = binding.get("database_identity_sha256")
    if (
        not isinstance(identity, str)
        or digest != config.db_path_hash(identity, length=64)
    ):
        return None
    return identity


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _hashed_cache_path(
    kol_id: str,
    day: date,
    db_path: str | Path | None = None,
) -> Path:
    return (
        Path(config.BRIEF_CACHE_DIR)
        / f"{kol_id}_{day.isoformat()}_{config.db_path_hash(db_path)}.md"
    )


def _cache_path(
    kol_id: str,
    day: date,
    db_path: str | Path | None = None,
) -> Path:
    identity = config.db_path_identity(db_path)
    binding_identity = _read_legacy_cache_binding(
        _legacy_cache_binding_path(kol_id, day)
    )
    if identity == binding_identity:
        return _legacy_cache_path(kol_id, day)
    return _hashed_cache_path(kol_id, day, db_path)


def _write_cached_briefing(
    kol_id: str,
    day: date,
    db_path: str | Path | None,
    text: str,
) -> Path:
    identity = config.db_path_identity(db_path)
    legacy_path = _legacy_cache_path(kol_id, day)
    binding_path = _legacy_cache_binding_path(kol_id, day)
    binding_identity = _read_legacy_cache_binding(binding_path)
    if binding_identity is not None and identity != binding_identity:
        path = _hashed_cache_path(kol_id, day, db_path)
        _atomic_write_text(path, text)
        return path

    default_identity = config.db_path_identity(config.DB_PATH)
    if binding_identity is None and identity != default_identity and not legacy_path.exists():
        path = _hashed_cache_path(kol_id, day, db_path)
        _atomic_write_text(path, text)
        return path

    with advisory_file_lock(
        _legacy_cache_binding_lock_path(kol_id, day),
        "等待日报缓存绑定锁超时",
    ):
        binding_identity = _read_legacy_cache_binding(binding_path)
        if binding_identity is not None and identity != binding_identity:
            path = _hashed_cache_path(kol_id, day, db_path)
            _atomic_write_text(path, text)
            return path

        if binding_identity is None and identity != default_identity and not legacy_path.exists():
            path = _hashed_cache_path(kol_id, day, db_path)
            _atomic_write_text(path, text)
            return path

        _atomic_write_text(legacy_path, text)
        _atomic_write_json(
            binding_path,
            {
                "version": 1,
                "database_identity": identity,
                "database_identity_sha256": config.db_path_hash(
                    db_path,
                    length=64,
                ),
            },
        )
        return legacy_path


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
    Unbound legacy <kol>_<day>.md files are ignored until a generated write safely
    creates that file's binding. With no legacy file, the first default-database
    write creates the legacy filename and its per-file binding. Pass force=True to
    regenerate (e.g. a fresh import for that day, or the dashboard's 🔄 button).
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
    if not force and (
        text := load_cached_briefing(kol_id, day, resolved_db_path)
    ) is not None:
        return BriefingResult(text, cfg.name, day, beliefs, urls, cached=True)

    transcript = "\n\n".join(r["text"] for r in rows)
    text = call(
        BRIEF_SYSTEM.format(name=cfg.name, day=iso),
        build_brief_user(cfg.name, iso, transcript),
        model=config.RESEARCH_MODEL,
        max_tokens=3500,
    ).strip()
    _write_cached_briefing(kol_id, day, resolved_db_path, text)
    return BriefingResult(text, cfg.name, day, beliefs, urls, cached=False)
