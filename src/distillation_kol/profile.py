"""Build a KOL persona profile (markdown) from active beliefs.

Deterministic template for v1 — groups active beliefs by type. The stable types
(philosophy/framework) form the persona core; time-sensitive types give current
positioning. An optional LLM-summarized profile can layer on later.
"""

from __future__ import annotations

from .models import BeliefType, KOLProfile
from .store import Store

# Section order + Chinese-friendly headings.
_SECTIONS: list[tuple[BeliefType, str]] = [
    (BeliefType.PHILOSOPHY, "投资哲学 / Philosophy"),
    (BeliefType.FRAMEWORK, "分析框架 / Framework"),
    (BeliefType.RISK, "风控规则 / Risk"),
    (BeliefType.POSITION, "当前仓位/态度 / Positions"),
    (BeliefType.PREDICTION, "预测判断 / Predictions"),
    (BeliefType.WATCHLIST, "关注清单 / Watchlist"),
]


def build_profile_md(store: Store, kol_id: str, name: str) -> str:
    beliefs = store.active_beliefs(kol_id)
    by_type: dict[BeliefType, list] = {}
    for b in beliefs:
        by_type.setdefault(b.type, []).append(b)

    lines = [f"# {name} — persona profile", "", f"_{len(beliefs)} active beliefs._", ""]
    for btype, heading in _SECTIONS:
        items = by_type.get(btype, [])
        if not items:
            continue
        lines.append(f"## {heading}")
        # newest first for time-sensitive, stable order otherwise
        items.sort(key=lambda b: (b.effective_date is None, b.effective_date), reverse=True)
        for b in items:
            subj = f"**{b.subject}** — " if b.subject else ""
            date = f" _({b.effective_date})_" if b.effective_date else ""
            lines.append(f"- {subj}{b.statement}{date}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def refresh_profile(store: Store, kol_id: str, name: str) -> KOLProfile:
    md = build_profile_md(store, kol_id, name)
    profile = KOLProfile(kol_id=kol_id, summary_md=md)
    store.save_profile(profile)
    return profile
