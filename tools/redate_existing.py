"""One-off: re-derive published_at for already-stored yt_blogger transcripts from the
spoken date in their text. Only updates published_at (never touches beliefs).

Run:  python tools/redate_existing.py [--apply]
Without --apply it's a dry run (prints proposed changes only).
"""
from __future__ import annotations

import sqlite3
import sys
from datetime import date, datetime

from distillation_kol import config
from distillation_kol.ingest.spoken_date import extract_spoken_date

KOL = "yt_blogger"


def main(apply: bool) -> int:
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, url, published_at, text FROM raw_items WHERE kol_id=? ORDER BY id", (KOL,)
    ).fetchall()
    changed = 0
    for r in rows:
        cur = r["published_at"]
        anchor: date | None = None
        if cur:
            try:
                anchor = datetime.fromisoformat(cur).date()
            except ValueError:
                anchor = None
        spoken = extract_spoken_date(r["text"], anchor=anchor)
        if spoken is None:
            print(f"  id={r['id']} keep {str(cur)[:10]} (no spoken date) | {r['url'][-40:]}")
            continue
        new_iso = datetime(spoken.year, spoken.month, spoken.day).isoformat() + "+00:00"
        if str(cur)[:10] == spoken.isoformat():
            print(f"  id={r['id']} keep {spoken} (already correct)")
            continue
        print(f"  id={r['id']} {str(cur)[:10]} -> {spoken}  | {r['url'][-40:]}")
        changed += 1
        if apply:
            conn.execute("UPDATE raw_items SET published_at=? WHERE id=?", (new_iso, r["id"]))
    if apply:
        conn.commit()
        print(f"\nAPPLIED: updated {changed} row(s).")
    else:
        print(f"\nDRY RUN: {changed} row(s) would change. Re-run with --apply to write.")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(apply="--apply" in sys.argv))
