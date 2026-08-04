"""核心数据模型：原始内容、蒸馏出的信念单元、KOL 人格档案。"""

from __future__ import annotations

from datetime import date, datetime
from enum import Enum

from pydantic import BaseModel, Field


class Source(str, Enum):
    X = "x"
    YOUTUBE = "youtube"
    MANUAL = "manual"


class BeliefType(str, Enum):
    """信念类型：前两类偏稳定，后四类偏时效。"""

    PHILOSOPHY = "philosophy"  # 投资哲学 / 价值观（很少变）
    FRAMEWORK = "framework"  # 分析框架 / 方法论（很少变）
    POSITION = "position"  # 具体仓位 / 标的态度（会变）
    PREDICTION = "prediction"  # 预测 / 判断（会过期）
    RISK = "risk"  # 风控规则
    WATCHLIST = "watchlist"  # 关注清单


STABLE_TYPES = {BeliefType.PHILOSOPHY, BeliefType.FRAMEWORK}


class Stance(str, Enum):
    BULLISH = "bullish"
    BEARISH = "bearish"
    NEUTRAL = "neutral"
    NA = "na"  # 不适用（如哲学/框架类）


class BeliefStatus(str, Enum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"


class RawItem(BaseModel):
    """一条原始内容（一条推文 / 一个视频的转写）。"""

    kol_id: str
    source: Source
    url: str
    published_at: datetime | None = None
    text: str
    fetched_at: datetime | None = None
    content_hash: str = ""  # 由 store 层按 text 计算填充

    id: int | None = None


class BeliefUnit(BaseModel):
    """从 RawItem 蒸馏出的一条结构化信念，带原话证据与时间戳。"""

    kol_id: str
    type: BeliefType
    subject: str = Field(description="该信念围绕的对象/主题，如 'NVDA'、'美债'、'仓位管理'")
    statement: str = Field(description="信念本身，用第一人称概括")
    stance: Stance = Stance.NA
    quote: str = Field(description="支撑该信念的原话片段（证据）")
    effective_date: date | None = Field(default=None, description="内容发布日期")
    confidence: float = Field(default=0.6, ge=0.0, le=1.0)

    source_item_id: int | None = None
    source_url: str = ""
    status: BeliefStatus = BeliefStatus.ACTIVE
    superseded_by: int | None = None
    id: int | None = None


class ExtractionResult(BaseModel):
    """LLM 抽取的输出容器（供 distill 层校验 LLM 返回）。"""

    beliefs: list[BeliefUnit]


class KOLProfile(BaseModel):
    """KOL 人格档案：稳定信念浓缩出的 persona 文档。"""

    kol_id: str
    version: int = 1
    summary_md: str = ""
    updated_at: datetime | None = None


class KOLPlaybook(BaseModel):
    """KOL 的行业调研方法论：从 framework/philosophy/risk 信念蒸馏出的可复用 playbook。"""

    kol_id: str
    version: int = 1
    playbook_md: str = ""
    updated_at: datetime | None = None
