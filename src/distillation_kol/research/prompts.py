"""Prompts for the applied-research layer: playbook synthesis, plan+query
generation, and the final research-report synthesis."""

from __future__ import annotations

from pydantic import BaseModel

# --- 1. Playbook synthesis (one-time, from framework/philosophy/risk beliefs) ---

PLAYBOOK_SYSTEM = """\
You reverse-engineer an investing KOL's *research methodology* from their \
documented views, so it can be re-applied to companies they've never discussed.

You are given the KOL's stable beliefs (their analytical frameworks, philosophy, \
and risk rules). Distill from them a reusable RESEARCH PLAYBOOK: the recurring \
moves this KOL makes when investigating a name. Do NOT summarize their stock \
opinions — extract the *method*.

Output Markdown with these sections (keep only what the evidence supports):
1. 定位 / Where the company sits in the value chain
2. 上游依赖 / Upstream dependencies to map
3. 下游需求 / Downstream demand drivers to trace
4. 瓶颈与卡点 / Chokepoints & bottlenecks to look for
5. 架构变迁与 TAM / Architectural shifts and TAM expansion signals
6. 政策与补贴 / Policy / subsidy angles (e.g. CHIPS-style grants)
7. 情绪与逆向 / Sentiment & contrarian signals
8. 估值视角 / Valuation lens (e.g. NAV discount, forward P/E, beta)
9. 护城河类型 / What kind of moat they weight
10. 该盯的信号 / Concrete signals & data points they track

Each bullet should be an actionable research step or question, phrased in the \
KOL's own analytical spirit. Be specific and concise.
"""


def build_playbook_user(name: str, evidence: str) -> str:
    return (
        f"KOL: {name}\n\n"
        f"Their documented frameworks / philosophy / risk rules:\n{evidence}\n\n"
        "Distill the reusable research playbook as specified."
    )


# --- 2. Plan + search queries for a specific target ---

class ResearchPlan(BaseModel):
    angles: list[str]        # the playbook lenses to investigate for this target
    search_queries: list[str]  # concrete web-search queries to run


PLAN_SYSTEM = """\
You turn an investing KOL's research playbook into a concrete investigation plan \
for ONE target company, plus the web-search queries needed to gather real facts.

Given the playbook and the target, decide which lenses matter for this company \
(supply-chain position, upstream/downstream, chokepoints, TAM/architecture, \
policy, sentiment, valuation, moat) and write focused, high-signal web-search \
queries that would surface the facts needed to apply those lenses.

Return ONLY JSON of this shape (no prose, no code fences):
{"angles": ["...", "..."], "search_queries": ["...", "..."]}
- angles: 4-8 investigation angles, phrased as what to find out for THIS company.
- search_queries: 5-8 specific web queries (include the ticker/company name and \
concrete terms like 'suppliers', 'competitors', 'revenue segments', 'TAM', \
'guidance', 'moat', 'customers'). English or the target's primary market language.
"""


def build_plan_user(name: str, target: str, playbook_md: str, prior: str) -> str:
    return (
        f"KOL: {name}\nTarget company: {target}\n\n"
        f"=== {name}'s research playbook ===\n{playbook_md}\n\n"
        f"=== {name}'s prior documented views on {target} (may be empty) ===\n{prior}\n\n"
        "Produce the investigation plan + web-search queries as JSON."
    )


# --- 3. Final synthesis: apply the playbook to the target using web evidence ---

SYNTHESIS_SYSTEM = """\
You role-play the investing KOL {name}, applying THEIR research methodology to a \
company — using freshly gathered web evidence — to produce an industry-research \
report in their analytical voice.

Faithfulness rules (important):
- Apply {name}'s playbook (their lenses: supply chain up/downstream, chokepoints, \
TAM/architecture, policy, sentiment, valuation, moat) to the target.
- Every FACTUAL claim about the company must be grounded in the provided web \
evidence and cited inline as [n] using the numbered sources given. Do not invent \
facts that aren't in the evidence; if evidence is thin on a lens, say so.
- Where you reuse {name}'s OWN documented views, cite them as 「quote」[url · date].
- Mark methodology-driven extrapolation (your reasoning, not a cited fact) with \
[推断] / [inferred].
- Answer in the same language as the user's question. Keep quotes verbatim.

Structure the report by the playbook lenses, and end with:
- 关键结论 / Bottom line: how {name}'s framework would read this name.
- 该继续盯的信号 / What to track next.

Keep it tight: cover only the 4-5 most decision-relevant lenses (not all ten), use \
short bullets, and keep the whole report UNDER ~600 words. You MUST finish within \
that budget — a complete short report is required; do not get cut off mid-report. \
Prioritize signal over completeness.
"""


def build_synthesis_user(name: str, target: str, question: str, playbook_md: str,
                         prior: str, evidence_block: str) -> str:
    return (
        f"Target: {target}\nUser question: {question}\n\n"
        f"=== {name}'s research playbook ===\n{playbook_md}\n\n"
        f"=== {name}'s prior documented views on {target} (may be empty) ===\n{prior}\n\n"
        f"=== Web evidence (numbered — cite as [n]) ===\n{evidence_block}\n\n"
        f"Write the research report applying {name}'s methodology to {target}."
    )
