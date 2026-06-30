"""Two-agent debate: ask both KOLs the same question, then summarize divergence."""

from __future__ import annotations

from .. import config
from ..config import load_kols
from .kol_agent import answer


def debate(question: str, call=None) -> str:
    if call is None:
        from ..llm import call_text as call

    kols = load_kols()
    answers: dict[str, str] = {}
    for kol_id, cfg in kols.items():
        answers[cfg.name] = answer(kol_id, question, call=call)

    blocks = "\n\n".join(f"### {name}\n{text}" for name, text in answers.items())
    synth = call(
        "You compare two investing KOLs' answers objectively.",
        f"Question: {question}\n\n{blocks}\n\n"
        "Write a concise comparison: where they agree, where they diverge, and what "
        "drives the difference in their frameworks. Keep each side's quotes intact.",
        model=config.AGENT_MODEL,
    )
    return f"{blocks}\n\n### 对比 / Comparison\n{synth}"
