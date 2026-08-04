"""Research orchestration: playbook -> plan+queries -> Tavily search -> synthesis.

Applies a KOL's research methodology to any target company, grounding factual
claims in freshly fetched web evidence. Produces a report in the KOL's voice.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

from .. import config
from ..config import load_kols
from ..models import BeliefUnit
from ..store import Store
from ..agent.persona import format_evidence
from .playbook import get_or_build_playbook
from .prompts import (
    PLAN_SYSTEM,
    SYNTHESIS_SYSTEM,
    ResearchPlan,
    build_plan_user,
    build_synthesis_user,
)
from .search import SearchResult, search_many

log = logging.getLogger(__name__)


@dataclass
class ResearchResult:
    text: str
    kol_name: str
    target: str
    web_sources: list[tuple[str, str]] = field(default_factory=list)  # (title, url)
    beliefs: list[BeliefUnit] = field(default_factory=list)           # his prior coverage
    angles: list[str] = field(default_factory=list)


def _parse_plan(raw: str, target: str) -> ResearchPlan:
    """Parse the plan JSON; fall back to a minimal query set on failure."""
    try:
        data = json.loads(raw)
        plan = ResearchPlan.model_validate(data)
        if plan.search_queries:
            return plan
    except Exception as e:  # noqa: BLE001 - tolerate stray wrapping / bad JSON
        log.warning("could not parse research plan JSON: %s", e)
    return ResearchPlan(
        angles=[f"{target} 供应链上下游", f"{target} 竞争格局", f"{target} 催化剂"],
        search_queries=[
            f"{target} suppliers and customers supply chain",
            f"{target} competitors and market share",
            f"{target} revenue segments and growth drivers",
            f"{target} recent news catalysts guidance",
        ],
    )


def _evidence_block(results: list[SearchResult]) -> str:
    if not results:
        return "(no web evidence gathered — say so and rely on methodology only)"
    lines: list[str] = []
    for i, r in enumerate(results, 1):
        snippet = r.content[:500]
        lines.append(f"[{i}] {r.title}\n{r.url}\n{snippet}")
    return "\n\n".join(lines)


def research(
    kol_id: str,
    target: str,
    question: str | None = None,
    *,
    call_text=None,
    call_json=None,
    search=None,
    max_results: int | None = None,
) -> ResearchResult:
    """Run the full applied-research pipeline for one KOL against one target.

    All I/O boundaries (LLM + web) are injectable for testing.
    """
    if call_text is None:
        from ..llm import call_text
    if call_json is None:
        from ..llm import call_json

    cfg = load_kols()[kol_id]
    question = question or f"用你的调研方法论分析一下 {target}，它值得研究吗？"

    with Store(config.DB_PATH) as st:
        playbook = get_or_build_playbook(st, kol_id, cfg.name, call=call_text)
        prior_beliefs = st.search_beliefs(kol_id, target, limit=6)

    prior = format_evidence(prior_beliefs)

    # 1. Plan: turn the playbook into target-specific angles + search queries.
    plan_raw = call_json(
        PLAN_SYSTEM,
        build_plan_user(cfg.name, target, playbook.playbook_md, prior),
        model=config.RESEARCH_MODEL,
    )
    plan = _parse_plan(plan_raw, target)

    # 2. Search: gather real web evidence (bounded so the synthesis prompt stays sane).
    results = search_many(plan.search_queries[:config.RESEARCH_MAX_QUERIES], max_results, search=search)
    results = results[:config.RESEARCH_MAX_SOURCES]

    # 3. Synthesize: apply the methodology to the target, grounded in evidence.
    text = call_text(
        SYNTHESIS_SYSTEM.format(name=cfg.name),
        build_synthesis_user(cfg.name, target, question, playbook.playbook_md,
                             prior, _evidence_block(results)),
        model=config.RESEARCH_MODEL,
        max_tokens=2500,
    )

    return ResearchResult(
        text=text.strip(),
        kol_name=cfg.name,
        target=target,
        web_sources=[(r.title, r.url) for r in results],
        beliefs=prior_beliefs,
        angles=plan.angles,
    )
