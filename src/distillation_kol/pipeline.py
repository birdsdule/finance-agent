"""End-to-end orchestration: ingest -> distill (P1). Reconcile/profile/brief land in P3/P5."""

from __future__ import annotations

import logging

from . import config
from .config import load_kols
from .ingest.base import build_source
from .store import Store

log = logging.getLogger(__name__)


def ingest(kol_id: str, limit: int = 20) -> int:
    """Fetch new raw content for one KOL; returns count of new items stored."""
    cfg = load_kols()[kol_id]
    source = build_source(cfg)
    with Store(config.DB_PATH) as st:
        known = st.existing_urls(kol_id)
        items = source.fetch_new(known, limit)
        n = 0
        for item in items:
            if st.add_raw_item(item) is not None:
                n += 1
    return n


def distill(kol_id: str) -> int:
    """Extract beliefs from raw items that haven't been distilled yet."""
    from .distill.extractor import extract_beliefs

    with Store(config.DB_PATH) as st:
        pending = st.raw_items_without_beliefs(kol_id)
        n = 0
        for item in pending:
            try:
                beliefs = extract_beliefs(item)
            except Exception as e:  # noqa: BLE001 - one bad item shouldn't kill the batch
                log.warning("extract failed for %s: %s", item.url, e)
                continue
            for b in beliefs:
                st.add_belief(b)
                n += 1
    return n
