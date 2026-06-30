"""X (Twitter) ingest — placeholder until P2 (nitter + manual-import fallback)."""

from __future__ import annotations

import logging

from ..config import KOLConfig
from ..models import RawItem

log = logging.getLogger(__name__)


class XSource:
    def __init__(self, cfg: KOLConfig):
        self.cfg = cfg

    def fetch_new(self, known_urls: set[str], limit: int = 20) -> list[RawItem]:
        log.warning("XSource not implemented yet (P2); returning no items for %s", self.cfg.kol_id)
        return []
