"""Write a readable markdown 'consult' report for each ask/debate call.

Files land under a gitignored, per-day folder so they double as a daily digest:

    consults/2026-07-01/112233_ask_你对-NVDA-怎么看.md

The terminal dump is hard to read; the file is the durable, shareable artifact.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from . import config
from .models import BeliefUnit

_SLUG_MAX = 48


def _slug(text: str) -> str:
    """Filesystem-safe, human-readable slug. Keeps CJK/word chars, drops the rest."""
    text = (text or "").strip()
    # \w keeps unicode letters (incl. CJK), digits, underscore; everything else -> '-'
    slug = re.sub(r"[^\w]+", "-", text, flags=re.UNICODE).strip("-_")
    if len(slug) > _SLUG_MAX:
        slug = slug[:_SLUG_MAX].rstrip("-_")
    return slug or "consult"


def _format_sources(beliefs: list[BeliefUnit]) -> str:
    lines = ["## 引用来源 / Sources", ""]
    for i, b in enumerate(beliefs, 1):
        date = b.effective_date.isoformat() if b.effective_date else "n.d."
        src = b.source_url or "no-url"
        lines.append(
            f"{i}. **[{b.type.value}/{b.stance.value}] {b.subject}** — {b.statement}\n"
            f"   > 「{b.quote}」\n"
            f"   > [{src} · {date}]"
        )
    return "\n".join(lines) + "\n"


def _format_web_sources(sources: list[tuple[str, str]]) -> str:
    lines = ["## 联网来源 / Web sources", ""]
    for i, (title, url) in enumerate(sources, 1):
        label = (title or url).strip()
        lines.append(f"{i}. [{label}]({url})")
    return "\n".join(lines) + "\n"


def render(
    title: str,
    body: str,
    *,
    meta: dict[str, str] | None = None,
    sources: list[BeliefUnit] | None = None,
    web_sources: list[tuple[str, str]] | None = None,
) -> str:
    """Build the markdown text of a consult report (no I/O — easy to unit-test)."""
    parts = [f"# {title}", ""]
    if meta:
        parts += [f"- **{k}**: {v}" for k, v in meta.items()]
        parts.append("")
    parts += ["---", "", body.strip(), ""]
    if web_sources:
        parts += ["---", "", _format_web_sources(web_sources)]
    if sources:
        parts += ["---", "", _format_sources(sources)]
    return "\n".join(parts).rstrip() + "\n"


def write_consult(
    kind: str,
    title: str,
    body: str,
    *,
    meta: dict[str, str] | None = None,
    sources: list[BeliefUnit] | None = None,
    web_sources: list[tuple[str, str]] | None = None,
    when: datetime | None = None,
) -> Path:
    """Render a report and write it under consults/<local-date>/. Returns the path."""
    when = when or datetime.now().astimezone()
    day_dir = config.CONSULT_DIR / when.strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    fname = f"{when.strftime('%H%M%S')}_{kind}_{_slug(title)}.md"
    path = day_dir / fname
    path.write_text(
        render(title, body, meta=meta, sources=sources, web_sources=web_sources),
        encoding="utf-8",
    )
    return path
