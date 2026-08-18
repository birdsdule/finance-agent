"""End-to-end orchestration: ingest -> distill (P1). Reconcile/profile/brief land in P3/P5."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from . import config
from .config import load_kols
from .ingest.base import build_source
from .store import Store

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class DistillItemError:
    item_id: int | None
    url: str
    message: str


@dataclass(frozen=True)
class DistillReport:
    inserted: int = 0
    errors: tuple[DistillItemError, ...] = ()


def ingest(
    kol_id: str,
    limit: int = 20,
    full: bool = False,
    files: list[str] | None = None,
    directory: str | None = None,
    db_path: str | Path | None = None,
) -> int:
    """Fetch new raw content for one KOL; returns count of new items stored."""
    return len(
        ingest_days(
            kol_id,
            limit=limit,
            full=full,
            files=files,
            directory=directory,
            db_path=db_path,
        )
    )


def ingest_days(
    kol_id: str,
    limit: int = 20,
    full: bool = False,
    files: list[str] | None = None,
    directory: str | None = None,
    db_path: str | Path | None = None,
) -> list[date]:
    """Like `ingest`, but returns the published dates of the newly-stored items
    (so callers can auto-generate a briefing for each affected day).

    full=True is backfill; files/directory import local audio/transcript files
    (the bot-gate-proof path for YouTube).
    """
    cfg = load_kols()[kol_id]
    source = build_source(cfg)
    days: list[date] = []
    with Store(db_path if db_path is not None else config.DB_PATH) as st:
        known = st.existing_urls(kol_id)
        if directory:
            importer = getattr(source, "import_dir", None)
            if importer is None:
                raise ValueError(f"--dir import is not supported for source '{cfg.source}'")
            items = importer(directory, known)
        elif files:
            importer = getattr(source, "import_files", None)
            if importer is None:
                raise ValueError(f"--file import is not supported for source '{cfg.source}'")
            items = importer(files, known)
        else:
            items = source.fetch_new(known, limit, full=full)
        for item in items:
            if st.add_raw_item(item) is not None and item.published_at is not None:
                days.append(item.published_at.date())
    return days


def distill_report(
    kol_id: str,
    db_path: str | Path | None = None,
) -> DistillReport:
    """Distill pending items and report extraction failures without stopping the batch."""
    from .distill.extractor import extract_beliefs
    from .update import reconcile

    inserted = 0
    errors: list[DistillItemError] = []
    with Store(db_path if db_path is not None else config.DB_PATH) as st:
        for item in st.pending_raw_items(kol_id):
            try:
                beliefs = extract_beliefs(item)
            except Exception as e:  # noqa: BLE001 - one bad item shouldn't kill the batch
                log.warning("extract failed for %s: %s", item.url, e)
                errors.append(
                    DistillItemError(
                        item_id=item.id,
                        url=item.url,
                        message=str(e),
                    )
                )
                continue
            stats = reconcile(st, kol_id, beliefs)
            if item.id is not None:
                st.mark_distilled(item.id)  # never re-charge for this transcript
            inserted += stats.inserted
            log.info(
                "distilled %s: +%d new, %d superseded, %d dup",
                item.url, stats.inserted, stats.superseded, stats.skipped,
            )
    return DistillReport(inserted=inserted, errors=tuple(errors))


def distill(kol_id: str, db_path: str | Path | None = None) -> int:
    """Extract and reconcile pending items, returning the inserted belief count."""
    return distill_report(kol_id, db_path=db_path).inserted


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
