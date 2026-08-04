"""Distill a KOL's reusable research methodology (playbook) from their stable beliefs.

Uses framework + philosophy + risk beliefs — the ones that encode *how* they
research, not *what* they currently hold — and asks the LLM to reverse-engineer a
reusable playbook. Built once and stored; re-run with --rebuild.
"""

from __future__ import annotations

import logging

from .. import config
from ..models import BeliefType, BeliefUnit, KOLPlaybook
from ..store import Store
from .prompts import PLAYBOOK_SYSTEM, build_playbook_user

log = logging.getLogger(__name__)

# The belief types that encode methodology rather than a current opinion.
_METHOD_TYPES = [BeliefType.FRAMEWORK, BeliefType.PHILOSOPHY, BeliefType.RISK]
# Cap evidence so the prompt stays bounded on prolific KOLs.
_MAX_EVIDENCE = 120


def _format_method_evidence(beliefs: list[BeliefUnit]) -> str:
    lines: list[str] = []
    for b in beliefs[:_MAX_EVIDENCE]:
        lines.append(f"- [{b.type.value}] {b.subject}: {b.statement}")
    return "\n".join(lines) if lines else "(no framework/philosophy/risk beliefs found)"


def build_playbook(store: Store, kol_id: str, name: str, call=None) -> KOLPlaybook:
    """Synthesize and store the KOL's research playbook. `call` defaults to llm.call_text."""
    if call is None:
        from ..llm import call_text as call

    beliefs = store.active_beliefs(kol_id, types=_METHOD_TYPES)
    evidence = _format_method_evidence(beliefs)
    md = call(
        PLAYBOOK_SYSTEM,
        build_playbook_user(name, evidence),
        model=config.RESEARCH_MODEL,
        max_tokens=3000,
    )
    playbook = KOLPlaybook(kol_id=kol_id, playbook_md=md.strip())
    return store.save_playbook(playbook)


def get_or_build_playbook(store: Store, kol_id: str, name: str, call=None) -> KOLPlaybook:
    """Return the latest stored playbook, building one if none exists yet."""
    existing = store.latest_playbook(kol_id)
    if existing is not None:
        return existing
    log.info("no playbook for %s yet; building one", kol_id)
    return build_playbook(store, kol_id, name, call=call)
