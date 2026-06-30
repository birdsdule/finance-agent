"""Two-agent debate: ask both KOLs the same question, then summarize divergence."""

from __future__ import annotations

from .. import config
from ..config import load_kols
from .kol_agent import answer


def _client():
    import anthropic

    return anthropic.Anthropic()


def debate(question: str, client=None) -> str:
    client = client or _client()
    kols = load_kols()
    answers: dict[str, str] = {}
    for kol_id, cfg in kols.items():
        answers[cfg.name] = answer(kol_id, question, client=client)

    blocks = "\n\n".join(f"### {name}\n{text}" for name, text in answers.items())
    synth_prompt = (
        f"Two investing KOLs answered the same question:\n\nQuestion: {question}\n\n"
        f"{blocks}\n\n"
        "Write a concise comparison: where do they agree, where do they diverge, and "
        "what drives the difference in their frameworks? Keep each side's quotes intact."
    )
    resp = client.messages.create(
        model=config.AGENT_MODEL,
        max_tokens=1500,
        messages=[{"role": "user", "content": synth_prompt}],
    )
    synthesis = "".join(b.text for b in resp.content if getattr(b, "type", None) == "text")
    return f"{blocks}\n\n### 对比 / Comparison\n{synthesis}"
