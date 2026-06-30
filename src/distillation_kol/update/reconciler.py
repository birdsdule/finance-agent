"""Temporal reconciliation: insert new beliefs, supersede changed opinions, skip dupes.

Deterministic (no LLM) so it's free and unit-testable. Matching is by normalized
(subject, type); opinion change = same subject+type, time-sensitive, stance flipped.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from difflib import SequenceMatcher

from ..models import STABLE_TYPES, BeliefStatus, BeliefUnit, Stance
from ..store import Store

log = logging.getLogger(__name__)

DUP_THRESHOLD = 0.85  # statement similarity above which we treat beliefs as duplicates


@dataclass
class ReconcileStats:
    inserted: int = 0
    superseded: int = 0
    skipped: int = 0


def _norm(s: str) -> str:
    return s.strip().lower()


def _similar(a: str, b: str) -> float:
    return SequenceMatcher(None, _norm(a), _norm(b)).ratio()


def _supersedes(new: BeliefUnit, old: BeliefUnit) -> bool:
    """True if `new` should replace `old` (newer or undated)."""
    if new.effective_date and old.effective_date:
        return new.effective_date >= old.effective_date
    return True  # if we can't order them, assume the incoming one is current


def reconcile(store: Store, kol_id: str, new_beliefs: list[BeliefUnit]) -> ReconcileStats:
    """Reconcile a batch of freshly-extracted beliefs against the active set.

    Process oldest-first so later opinions supersede earlier ones within the batch.
    """
    stats = ReconcileStats()
    active = store.active_beliefs(kol_id)
    ordered = sorted(new_beliefs, key=lambda b: (b.effective_date is None, b.effective_date))

    for b in ordered:
        peers = [e for e in active if _norm(e.subject) == _norm(b.subject) and e.type == b.type]

        # 1. Duplicate: same subject+type+stance and near-identical statement -> skip.
        if any(e.stance == b.stance and _similar(e.statement, b.statement) >= DUP_THRESHOLD for e in peers):
            stats.skipped += 1
            continue

        # 2. Insert the new belief.
        new_id = store.add_belief(b)
        b.id = new_id
        stats.inserted += 1
        active.append(b)

        # 3. Opinion change: for time-sensitive beliefs with a real stance, supersede
        #    any older peer whose stance differs.
        if b.type not in STABLE_TYPES and b.stance != Stance.NA:
            for e in peers:
                if e.status != BeliefStatus.ACTIVE:
                    continue
                if e.stance != Stance.NA and e.stance != b.stance and _supersedes(b, e):
                    store.mark_superseded(e.id, new_id)
                    e.status = BeliefStatus.SUPERSEDED
                    stats.superseded += 1
        active = [e for e in active if e.status == BeliefStatus.ACTIVE]

    return stats
