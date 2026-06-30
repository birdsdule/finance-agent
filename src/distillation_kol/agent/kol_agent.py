"""The persona agent: retrieve a KOL's relevant beliefs, answer in their voice."""

from __future__ import annotations

from .. import config
from ..config import load_kols
from ..store import Store
from .persona import build_system_prompt, build_user_message


def answer(kol_id: str, question: str, call=None, k: int = 8) -> str:
    """Generate a persona answer for one KOL. `call` defaults to llm.call_text."""
    if call is None:
        from ..llm import call_text as call

    cfg = load_kols()[kol_id]
    with Store(config.DB_PATH) as st:
        profile = st.latest_profile(kol_id)
        beliefs = st.search_beliefs(kol_id, question, limit=k)

    system = build_system_prompt(cfg.name, profile.summary_md if profile else None)
    user = build_user_message(question, beliefs)
    return call(system, user, model=config.AGENT_MODEL)


def ask(kol_id: str, question: str) -> str:
    return answer(kol_id, question)
