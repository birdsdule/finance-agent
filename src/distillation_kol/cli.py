"""命令行入口：init / status / ingest / distill / update / ask / brief / debate。

P0 实现 init / status；其余子命令在后续阶段接入对应模块，
当前未实现的会给出友好提示而非崩溃。
"""

from __future__ import annotations

import argparse
import sys

from . import config
from .store import Store


def _store() -> Store:
    return Store(config.DB_PATH)


def cmd_init(args: argparse.Namespace) -> int:
    """初始化数据目录、数据库，并生成 kols.toml 占位（若不存在）。"""
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.MANUAL_DIR.mkdir(parents=True, exist_ok=True)
    with _store():
        pass  # 建表
    toml_path = config.DATA_DIR / "kols.toml"
    if not toml_path.exists():
        toml_path.write_text(_SAMPLE_KOLS_TOML, encoding="utf-8")
        print(f"Wrote placeholder config: {toml_path} (fill in real handle/channel)")
    print(f"Database ready: {config.DB_PATH}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """打印每个 KOL 的原始内容数 / 信念数 / profile 版本。"""
    kols = config.load_kols()
    with _store() as st:
        for kol_id, cfg in kols.items():
            raw = st.conn.execute(
                "SELECT COUNT(*) c FROM raw_items WHERE kol_id=?", (kol_id,)
            ).fetchone()["c"]
            beliefs = st.conn.execute(
                "SELECT COUNT(*) c FROM beliefs WHERE kol_id=? AND status='active'", (kol_id,)
            ).fetchone()["c"]
            prof = st.latest_profile(kol_id)
            pv = prof.version if prof else "-"
            print(
                f"[{kol_id}] {cfg.name} ({cfg.source}) | raw {raw} | "
                f"active beliefs {beliefs} | profile v{pv}"
            )
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    from .pipeline import ingest_days

    days = ingest_days(args.kol, limit=args.limit, full=args.backfill,
                       files=args.file, directory=args.dir)
    print(f"Ingested {len(days)} new raw item(s).")

    # Auto-generate a daily briefing for each newly imported day (video workflow).
    if days and not args.no_brief:
        from datetime import datetime

        from .briefing import build_briefing
        from .report import write_consult

        for day in sorted(set(days)):
            try:
                # A fresh import for this day -> regenerate so the briefing reflects
                # the newly added video (and refresh the persistent cache).
                res = build_briefing(args.kol, day, force=True)
            except Exception as e:  # noqa: BLE001 - briefing failure shouldn't fail ingest
                print(f"  briefing for {day} failed: {e}", file=sys.stderr)
                continue
            if not res.video_urls:
                continue
            when = datetime(day.year, day.month, day.day).astimezone()
            path = write_consult(
                "brief", f"{res.kol_name} {day.isoformat()} 视频简报", res.text,
                meta={"KOL": f"{res.kol_name} ({args.kol})", "日期 / Date": day.isoformat(),
                      "模型 / Model": config.RESEARCH_MODEL},
                sources=res.beliefs, when=when,
            )
            print(f"  📋 生成简报 {day}: {path}")
    return 0


def cmd_distill(args: argparse.Namespace) -> int:
    try:
        from .pipeline import distill
    except ImportError:
        print("distill not implemented yet (P1).", file=sys.stderr)
        return 2
    n = distill(args.kol)
    print(f"Distilled {n} new belief(s).")
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    from .pipeline import update

    result = update(args.kol)
    print(
        f"new raw: {result['new_raw']} | beliefs inserted: {result['beliefs_inserted']} "
        f"| profile v{result['profile_version']}"
    )
    return 0


def cmd_ask(args: argparse.Namespace) -> int:
    from datetime import datetime

    from .agent.kol_agent import answer_detailed
    from .report import write_consult

    res = answer_detailed(args.kol, args.question)
    print(res.text)
    if not args.no_save:
        now = datetime.now().astimezone()
        path = write_consult(
            "ask",
            args.question,
            res.text,
            meta={
                "KOL": f"{res.kol_name} ({args.kol})",
                "提问 / Question": args.question,
                "时间 / Time": now.strftime("%Y-%m-%d %H:%M:%S %z"),
                "模型 / Model": config.AGENT_MODEL,
                "引用信念 / Beliefs retrieved": str(len(res.beliefs)),
            },
            sources=res.beliefs,
            when=now,
        )
        print(f"\nSaved consult report: {path}")
    return 0


def cmd_brief(args: argparse.Namespace) -> int:
    from datetime import date, datetime

    from .briefing import build_briefing
    from .report import write_consult

    day = date.fromisoformat(args.date) if args.date else None
    res = build_briefing(args.kol, day, force=args.force)
    print(res.text)
    if res.cached:
        print("\n（读取本地缓存，未重新生成 · 加 --force 可用最新模型重算）", file=sys.stderr)
    # Only write a consult on a fresh generation, so re-running `brief` on a cached
    # day doesn't spam duplicate report files.
    if not args.no_save and not res.cached and res.day is not None and res.video_urls:
        when = datetime(res.day.year, res.day.month, res.day.day).astimezone()
        path = write_consult(
            "brief",
            f"{res.kol_name} {res.day.isoformat()} 视频简报",
            res.text,
            meta={
                "KOL": f"{res.kol_name} ({args.kol})",
                "日期 / Date": res.day.isoformat(),
                "视频数 / Videos": str(len(res.video_urls)),
                "模型 / Model": config.RESEARCH_MODEL,
            },
            sources=res.beliefs,
            when=when,
        )
        print(f"\nSaved briefing: {path}")
    return 0


def cmd_debate(args: argparse.Namespace) -> int:
    from datetime import datetime

    from .agent.debate import debate
    from .report import write_consult

    text = debate(args.question)
    print(text)
    if not args.no_save:
        now = datetime.now().astimezone()
        path = write_consult(
            "debate",
            args.question,
            text,
            meta={
                "提问 / Question": args.question,
                "时间 / Time": now.strftime("%Y-%m-%d %H:%M:%S %z"),
                "模型 / Model": config.AGENT_MODEL,
            },
            when=now,
        )
        print(f"\nSaved consult report: {path}")
    return 0


def cmd_playbook(args: argparse.Namespace) -> int:
    from .config import load_kols
    from .research.playbook import build_playbook, get_or_build_playbook
    from .store import Store

    cfg = load_kols()[args.kol]
    with Store(config.DB_PATH) as st:
        if args.rebuild:
            pb = build_playbook(st, args.kol, cfg.name)
        else:
            pb = get_or_build_playbook(st, args.kol, cfg.name)
    print(f"# {cfg.name} — research playbook (v{pb.version})\n")
    print(pb.playbook_md)
    return 0


def cmd_research(args: argparse.Namespace) -> int:
    from datetime import datetime

    from .report import write_consult
    from .research.agent import research

    res = research(args.kol, args.target, max_results=args.max_results)
    print(res.text)
    if not args.no_save:
        now = datetime.now().astimezone()
        title = f"{res.target} — {res.kol_name} 调研"
        path = write_consult(
            "research",
            title,
            res.text,
            meta={
                "KOL": f"{res.kol_name} ({args.kol})",
                "标的 / Target": res.target,
                "时间 / Time": now.strftime("%Y-%m-%d %H:%M:%S %z"),
                "模型 / Model": config.RESEARCH_MODEL,
                "联网来源 / Web sources": str(len(res.web_sources)),
                "自有信念引用 / Own beliefs": str(len(res.beliefs)),
            },
            sources=res.beliefs,
            web_sources=res.web_sources,
            when=now,
        )
        print(f"\nSaved consult report: {path}")
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    """Launch the Streamlit stock-view dashboard."""
    import subprocess
    from pathlib import Path

    try:
        import streamlit  # noqa: F401
    except ImportError:
        print("streamlit not installed. Run: pip install -e \".[viz]\"", file=sys.stderr)
        return 2
    script = Path(__file__).resolve().parent / "analytics" / "dashboard.py"
    cmd = [sys.executable, "-m", "streamlit", "run", str(script),
           "--theme.base", "dark",
           "--theme.backgroundColor", "#0b0f17",
           "--theme.secondaryBackgroundColor", "#141a24",
           "--theme.primaryColor", "#5b7cff",
           "--theme.textColor", "#e7ecf3",
           "--", "--kol", args.kol, "--top", str(args.top)]
    return subprocess.call(cmd)


def cmd_automate_youtube_daily(args: argparse.Namespace) -> int:
    """Run the approved daily YouTube coordinator once for Task Scheduler."""
    from .automation import RunOutcome, RunStatus, run_youtube_daily

    try:
        result = run_youtube_daily()
        print(f"youtube-daily: {result.outcome}")
        nonretryable_failure = (
            result.status == RunStatus.FAILURE and not result.retryable
        )
    except Exception:
        print("youtube-daily: unexpected failure", file=sys.stderr)
        return 1

    if result.outcome == RunOutcome.CONFIGURATION_ERROR or nonretryable_failure:
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dkol", description="distillation KOL")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="initialize data dir and database").set_defaults(func=cmd_init)
    sub.add_parser("status", help="show per-KOL data overview").set_defaults(func=cmd_status)

    sp = sub.add_parser("ingest", help="incrementally fetch raw content")
    sp.add_argument("--kol", required=True)
    sp.add_argument("--limit", type=int, default=50, help="max new items (raise for backfill)")
    sp.add_argument("--backfill", action="store_true",
                    help="paginate past already-stored items to fetch older history")
    sp.add_argument("--file", action="append", metavar="PATH",
                    help="import a specific local audio/transcript file (repeatable); "
                         "bot-gate-proof path for YouTube. Skips network fetch.")
    sp.add_argument("--dir", metavar="FOLDER",
                    help="batch-import every audio/transcript file in FOLDER "
                         "(transcribe + spoken-date correction + skip already-stored).")
    sp.add_argument("--no-brief", action="store_true",
                    help="skip auto-generating a daily briefing for newly imported day(s)")
    sp.set_defaults(func=cmd_ingest)

    sp = sub.add_parser("distill", help="extract beliefs from un-distilled raw content")
    sp.add_argument("--kol", required=True)
    sp.set_defaults(func=cmd_distill)

    sp = sub.add_parser("update", help="incremental pipeline: ingest -> distill -> reconcile -> profile")
    sp.add_argument("--kol", required=True)
    sp.set_defaults(func=cmd_update)

    sp = sub.add_parser("ask", help="ask a KOL's persona agent")
    sp.add_argument("--kol", required=True)
    sp.add_argument("question")
    sp.add_argument("--no-save", action="store_true",
                    help="don't write a consult report under consults/<date>/")
    sp.set_defaults(func=cmd_ask)

    sp = sub.add_parser("brief", help="daily briefing of a day's imported video(s)")
    sp.add_argument("--kol", required=True)
    sp.add_argument("--date", default=None, help="YYYY-MM-DD; default = latest imported day")
    sp.add_argument("--no-save", action="store_true",
                    help="don't write a briefing report under consults/<date>/")
    sp.add_argument("--force", action="store_true",
                    help="regenerate via the LLM even if a cached briefing exists")
    sp.set_defaults(func=cmd_brief)

    sp = sub.add_parser("debate", help="both agents answer the same question")
    sp.add_argument("question")
    sp.add_argument("--no-save", action="store_true",
                    help="don't write a consult report under consults/<date>/")
    sp.set_defaults(func=cmd_debate)

    sp = sub.add_parser("playbook", help="build/show a KOL's distilled research methodology")
    sp.add_argument("--kol", required=True)
    sp.add_argument("--rebuild", action="store_true", help="re-synthesize even if one exists")
    sp.set_defaults(func=cmd_playbook)

    sp = sub.add_parser("research",
                        help="apply a KOL's playbook + live web search to any target")
    sp.add_argument("--kol", required=True)
    sp.add_argument("--target", required=True, help="ticker or company name, e.g. INTU")
    sp.add_argument("--max-results", type=int, default=None,
                    help="max Tavily results per search query")
    sp.add_argument("--no-save", action="store_true",
                    help="don't write a consult report under consults/<date>/")
    sp.set_defaults(func=cmd_research)

    sp = sub.add_parser("dashboard", help="launch the Streamlit per-stock view dashboard")
    sp.add_argument("--kol", default="yt_blogger")
    sp.add_argument("--top", type=int, default=10, help="number of individual-stock tabs")
    sp.set_defaults(func=cmd_dashboard)

    sp = sub.add_parser("automate", help="run automation actions")
    automate = sp.add_subparsers(dest="automation_cmd", required=True)
    automate.add_parser(
        "youtube-daily",
        help="run one daily YouTube automation cycle",
    ).set_defaults(func=cmd_automate_youtube_daily)

    return p


def _force_utf8_stdout() -> None:
    """Belief quotes may be non-ASCII; avoid cp1252 crashes on Windows consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8")
            except (ValueError, OSError):
                pass


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdout()
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


_SAMPLE_KOLS_TOML = """\
# Real identities for the two KOLs; takes effect for status/ingest once filled.
[kol.x_blogger]
name = "<X blogger name>"
source = "x"
handle = "REPLACE_ME"      # without the leading @
poll_days = 1

[kol.yt_blogger]
name = "<YouTube blogger name>"
source = "youtube"
channel_url = "https://www.youtube.com/@REPLACE_ME"
poll_days = 1
"""


if __name__ == "__main__":
    raise SystemExit(main())
