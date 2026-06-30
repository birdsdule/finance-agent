"""End-to-end orchestration: ingest -> distill (P1). Reconcile/profile/brief land in P3/P5."""

from __future__ import annotations

import logging

from . import config
from .config import load_kols
from .ingest.base import build_source
from .store import Store

log = logging.getLogger(__name__)


def ingest(kol_id: str, limit: int = 20, full: bool = False) -> int:
    """Fetch new raw content for one KOL; returns count of new items stored.

    full=True is backfill: paginate past already-stored items to reach older ones.
    """
    cfg = load_kols()[kol_id]
    source = build_source(cfg)
    with Store(config.DB_PATH) as st:
        known = st.existing_urls(kol_id)
        items = source.fetch_new(known, limit, full=full)
        n = 0
        for item in items:
            if st.add_raw_item(item) is not None:
                n += 1
    return n


def distill(kol_id: str) -> int:
    """Extract beliefs from undistilled raw items, then reconcile them into the store.

    Returns the number of beliefs inserted (after dedup/supersede).
    """
    from .distill.extractor import extract_beliefs
    from .update import reconcile

    inserted = 0
    with Store(config.DB_PATH) as st:
        for item in st.pending_raw_items(kol_id):
            try:
                beliefs = extract_beliefs(item)
            except Exception as e:  # noqa: BLE001 - one bad item shouldn't kill the batch
                log.warning("extract failed for %s: %s", item.url, e)
                continue
            stats = reconcile(st, kol_id, beliefs)
            if item.id is not None:
                st.mark_distilled(item.id)  # never re-charge for this transcript
            inserted += stats.inserted
            log.info(
                "distilled %s: +%d new, %d superseded, %d dup",
                item.url, stats.inserted, stats.superseded, stats.skipped,
            )
    return inserted


def refresh_profile(kol_id: str):
    """Rebuild and store the KOL's persona profile from active beliefs."""
    from .profile import refresh_profile as _refresh

    cfg = load_kols()[kol_id]
    with Store(config.DB_PATH) as st:
        return _refresh(st, kol_id, cfg.name)


def update(kol_id: str, limit: int = 20) -> dict:
    """Full incremental pipeline: ingest -> distill -> refresh profile."""
    new_raw = ingest(kol_id, limit=limit)
    inserted = distill(kol_id)
    profile = refresh_profile(kol_id)
    result = {"new_raw": new_raw, "beliefs_inserted": inserted, "profile_version": profile.version}
    log.info("update %s: %s", kol_id, result)
    return result
