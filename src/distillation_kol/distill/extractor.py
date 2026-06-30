"""LLM extraction: RawItem -> list[BeliefUnit] via Claude structured outputs."""

from __future__ import annotations

import logging

from .. import config
from ..models import BeliefUnit, RawItem
from .prompts import EXTRACT_SYSTEM, ExtractionResult, build_user_prompt

log = logging.getLogger(__name__)

CHUNK_CHARS = 8000
CHUNK_OVERLAP = 400


def _client():
    import anthropic

    return anthropic.Anthropic()


def chunk_text(text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    text = text.strip()
    if len(text) <= size:
        return [text] if text else []
    chunks: list[str] = []
    start = 0
    while start < len(text):
        chunks.append(text[start : start + size])
        start += size - overlap
    return chunks


def extract_beliefs(item: RawItem, client=None) -> list[BeliefUnit]:
    """Distill one RawItem into BeliefUnits. effective_date comes from the item."""
    client = client or _client()
    eff = item.published_at.date() if item.published_at else None
    out: list[BeliefUnit] = []
    for chunk in chunk_text(item.text):
        resp = client.messages.parse(
            model=config.EXTRACT_MODEL,
            max_tokens=8000,
            system=EXTRACT_SYSTEM,
            messages=[{"role": "user", "content": build_user_prompt(item, chunk)}],
            output_format=ExtractionResult,
        )
        result = resp.parsed_output
        if not result:
            continue
        for b in result.beliefs:
            out.append(
                BeliefUnit(
                    kol_id=item.kol_id,
                    type=b.type,
                    subject=b.subject,
                    statement=b.statement,
                    stance=b.stance,
                    quote=b.quote,
                    effective_date=eff,
                    confidence=b.confidence,
                    source_item_id=item.id,
                    source_url=item.url,
                )
            )
    return out
