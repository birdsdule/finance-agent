"""LLM extraction: RawItem -> list[BeliefUnit] via an OpenAI-compatible endpoint.

Uses llm.call_json (json_object where supported) and validates with the
ExtractionResult pydantic schema.
"""

from __future__ import annotations

import json
import logging

from pydantic import ValidationError

from .. import config
from ..models import BeliefUnit, RawItem, Stance
from .prompts import ExtractedBelief, EXTRACT_SYSTEM, build_user_prompt

log = logging.getLogger(__name__)

CHUNK_CHARS = 8000
CHUNK_OVERLAP = 400

_VALID_STANCES = {s.value for s in Stance}


class ExtractionError(RuntimeError):
    """The model response could not produce a trustworthy extraction result."""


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


def _coerce_belief(raw: object) -> ExtractedBelief | None:
    """Validate one belief dict, salvaging common LLM slips before giving up."""
    try:
        return ExtractedBelief.model_validate(raw)
    except ValidationError:
        pass
    if not isinstance(raw, dict):
        return None
    fixed = dict(raw)
    # Common slip: the model puts a `type` value (e.g. 'watchlist') into `stance`.
    # Rather than dropping the belief, fall back to the neutral 'na' stance.
    if fixed.get("stance") not in _VALID_STANCES:
        fixed["stance"] = Stance.NA.value
    try:
        return ExtractedBelief.model_validate(fixed)
    except ValidationError as e:
        log.warning("dropping unparseable belief: %s", e)
        return None


def _parse(raw: str) -> list[ExtractedBelief]:
    """Parse the model's JSON into beliefs, tolerating individual bad entries.

    One malformed belief (e.g. an invalid enum value) must not discard the whole
    chunk's output, so we validate belief-by-belief instead of all-or-nothing.
    """
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as e:
        raise ExtractionError(f"could not parse extraction JSON: {e}") from e

    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        if "beliefs" not in data:
            raise ExtractionError(
                "invalid extraction response: expected a 'beliefs' list"
            )
        items = data["beliefs"]
    else:
        raise ExtractionError(
            "invalid extraction response: expected a JSON list or object"
        )
    if not isinstance(items, list):
        raise ExtractionError(
            "invalid extraction response: 'beliefs' must be a list"
        )

    out: list[ExtractedBelief] = []
    for it in items:
        belief = _coerce_belief(it)
        if belief is not None:
            out.append(belief)
    if items and not out:
        raise ExtractionError(
            "invalid extraction response: no structurally valid beliefs"
        )
    return out


def extract_beliefs(item: RawItem, call=None) -> list[BeliefUnit]:
    """Distill one RawItem into BeliefUnits. `call` defaults to llm.call_json."""
    if call is None:
        from ..llm import call_json as call

    eff = item.published_at.date() if item.published_at else None
    out: list[BeliefUnit] = []
    for chunk in chunk_text(item.text):
        raw = call(EXTRACT_SYSTEM, build_user_prompt(item, chunk), model=config.EXTRACT_MODEL)
        for b in _parse(raw):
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
