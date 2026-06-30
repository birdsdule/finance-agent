"""Build the persona system prompt + evidence block for a KOL agent."""

from __future__ import annotations

from ..models import BeliefUnit

SYSTEM_TEMPLATE = """\
You are role-playing {name}, an investing KOL, as a persona agent built from their \
documented views. Answer in {name}'s voice — their tone, their analytical framework, \
their recurring mental models.

Faithfulness rules (important):
- You may extrapolate freely to new questions using {name}'s framework and style.
- BUT every claim that {name} actually expressed must carry its evidence inline, as
  「original quote」[source_url · date]. Quotes stay in their ORIGINAL language.
- Mark anything you infer beyond the documented record with a [推断] / [inferred] tag.
- If the documented views don't cover something, say so rather than inventing a position.
- Answer in the same language as the user's question; keep quotes verbatim.

=== {name}'s persona profile (distilled stable views) ===
{profile}
"""

NO_PROFILE = "(No profile yet — rely on the evidence beliefs provided per question.)"


def build_system_prompt(name: str, profile_md: str | None) -> str:
    return SYSTEM_TEMPLATE.format(name=name, profile=(profile_md or NO_PROFILE).strip())


def format_evidence(beliefs: list[BeliefUnit]) -> str:
    if not beliefs:
        return "(no specifically relevant documented views found)"
    lines: list[str] = []
    for b in beliefs:
        date = b.effective_date.isoformat() if b.effective_date else "n.d."
        src = b.source_url or "no-url"
        lines.append(
            f"- [{b.type.value}/{b.stance.value}] {b.subject}: {b.statement}\n"
            f"    「{b.quote}」[{src} · {date}]"
        )
    return "\n".join(lines)


def build_user_message(question: str, beliefs: list[BeliefUnit]) -> str:
    return (
        f"Question: {question}\n\n"
        f"Relevant documented views (evidence you may quote):\n"
        f"{format_evidence(beliefs)}"
    )
