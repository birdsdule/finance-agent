"""The persona agent: retrieve a KOL's relevant beliefs, answer in their voice."""

from __future__ import annotations

from dataclasses import dataclass, field

from .. import config
from ..config import load_kols
from ..models import BeliefUnit
from ..store import Store
from .persona import build_system_prompt, build_user_message


@dataclass
class AnswerResult:
    """A persona answer plus the context it was grounded on (for reports)."""

    text: str
    kol_name: str
    beliefs: list[BeliefUnit] = field(default_factory=list)


def answer_detailed(kol_id: str, question: str, call=None, k: int = 8) -> AnswerResult:
    """Like `answer`, but also returns the KOL name and retrieved beliefs used."""
    if call is None:
        from ..llm import call_text as call

    cfg = load_kols()[kol_id]
    with Store(config.DB_PATH) as st:
        profile = st.latest_profile(kol_id)
        beliefs = st.search_beliefs(kol_id, question, limit=k)

    system = build_system_prompt(cfg.name, profile.summary_md if profile else None)
    user = build_user_message(question, beliefs)
    text = call(system, user, model=config.AGENT_MODEL)
    return AnswerResult(text=text, kol_name=cfg.name, beliefs=beliefs)


def answer(kol_id: str, question: str, call=None, k: int = 8) -> str:
    """Generate a persona answer for one KOL. `call` defaults to llm.call_text."""
    return answer_detailed(kol_id, question, call=call, k=k).text


def ask(kol_id: str, question: str) -> str:
    return answer(kol_id, question)
