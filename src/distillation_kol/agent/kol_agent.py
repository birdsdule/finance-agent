"""The persona agent: retrieve a KOL's relevant beliefs, answer in their voice."""

from __future__ import annotations

from .. import config
from ..config import load_kols
from ..store import Store
from .persona import build_system_prompt, build_user_message


def _client():
    import anthropic

    return anthropic.Anthropic()


def answer(kol_id: str, question: str, client=None, k: int = 8) -> str:
    """Generate a persona answer for one KOL. Returns the response text."""
    client = client or _client()
    cfg = load_kols()[kol_id]
    with Store(config.DB_PATH) as st:
        profile = st.latest_profile(kol_id)
        beliefs = st.search_beliefs(kol_id, question, limit=k)

    system = build_system_prompt(cfg.name, profile.summary_md if profile else None)
    user = build_user_message(question, beliefs)
    resp = client.messages.create(
        model=config.AGENT_MODEL,
        max_tokens=2000,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    return "".join(b.text for b in resp.content if getattr(b, "type", None) == "text")


def ask(kol_id: str, question: str) -> str:
    return answer(kol_id, question)
