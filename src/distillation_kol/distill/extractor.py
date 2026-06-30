"""LLM extraction: RawItem -> list[BeliefUnit] via an OpenAI-compatible endpoint.

Uses llm.call_json (json_object where supported) and validates with the
ExtractionResult pydantic schema.
"""

from __future__ import annotations

import json
import logging

from .. import config
from ..models import BeliefUnit, RawItem
from .prompts import EXTRACT_SYSTEM, ExtractionResult, build_user_prompt

log = logging.getLogger(__name__)

CHUNK_CHARS = 8000
CHUNK_OVERLAP = 400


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


def _parse(raw: str) -> ExtractionResult | None:
    try:
        return ExtractionResult.model_validate_json(raw)
    except Exception:  # noqa: BLE001 - tolerate stray wrapping
        try:
            data = json.loads(raw)
            return ExtractionResult.model_validate(data)
        except Exception as e:  # noqa: BLE001
            log.warning("could not parse extraction JSON: %s", e)
            return None


def extract_beliefs(item: RawItem, call=None) -> list[BeliefUnit]:
    """Distill one RawItem into BeliefUnits. `call` defaults to llm.call_json."""
    if call is None:
        from ..llm import call_json as call

    eff = item.published_at.date() if item.published_at else None
    out: list[BeliefUnit] = []
    for chunk in chunk_text(item.text):
        raw = call(EXTRACT_SYSTEM, build_user_prompt(item, chunk), model=config.EXTRACT_MODEL)
        result = _parse(raw)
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
