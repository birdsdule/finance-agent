"""Extraction schema + prompts for distilling raw content into BeliefUnits.

The schema here is a slim, LLM-facing model (no DB fields) so structured
outputs stay clean. effective_date / source_url are filled by the caller from
the RawItem, not by the model.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from ..models import BeliefType, RawItem, Stance


class ExtractedBelief(BaseModel):
    type: BeliefType
    subject: str = Field(description="Object/topic the belief is about, e.g. 'NVDA', '美债', 'position sizing'")
    statement: str = Field(description="The belief, paraphrased in first person ('I ...')")
    stance: Stance = Field(default=Stance.NA, description="bullish/bearish/neutral for views on a name; na for philosophy/framework")
    quote: str = Field(description="A verbatim snippet from the source that supports this belief. Keep the ORIGINAL language (Chinese stays Chinese).")
    confidence: float = Field(default=0.6, description="0-1, how strongly the source expresses this")


class ExtractionResult(BaseModel):
    beliefs: list[ExtractedBelief]


EXTRACT_SYSTEM = """\
You distill an investing KOL's content into structured "belief units" for a \
persona knowledge base. The transcript may be in Chinese; keep every `quote` \
in its ORIGINAL language verbatim — do not translate or paraphrase quotes.

For each distinct, substantive belief expressed, emit one belief unit:
- type: philosophy or framework (stable, rarely changes) vs position / \
prediction / risk / watchlist (time-sensitive, can be superseded later).
- subject: the ticker, asset, or concept it concerns.
- statement: the belief in first person, concise.
- stance: bullish / bearish / neutral for a view on a name; na for \
philosophy/framework/risk-rule.
- quote: a short verbatim supporting snippet (original language).
- confidence: how strongly it's expressed (0-1).

Rules:
- Only extract real, substantive investing views — skip chit-chat, greetings, \
sponsor reads, and pure restatements of price.
- Prefer specific over vague. One belief per unit.
- If nothing substantive is present, return an empty list.
"""


JSON_INSTRUCTION = """\
Return ONLY a JSON object of this exact shape (no prose, no code fences):
{"beliefs": [{"type": "...", "subject": "...", "statement": "...", "stance": "...",
  "quote": "...", "confidence": 0.0}]}
- type ∈ philosophy | framework | position | prediction | risk | watchlist
- stance ∈ bullish | bearish | neutral | na   (na for philosophy/framework/risk)
- quote: verbatim snippet in the ORIGINAL language
- confidence ∈ 0.0–1.0
If nothing substantive, return {"beliefs": []}.
"""


def build_user_prompt(item: RawItem, chunk: str) -> str:
    when = item.published_at.date().isoformat() if item.published_at else "unknown date"
    return (
        f"Source: {item.source.value} | {item.url} | published {when}\n"
        f"Extract belief units from the content below.\n\n"
        f"{JSON_INSTRUCTION}\n"
        f"---\n{chunk}\n---"
    )
