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
    try:
        from .pipeline import ingest
    except ImportError:
        print("ingest not implemented yet (P1/P2).", file=sys.stderr)
        return 2
    n = ingest(args.kol, limit=args.limit, full=args.backfill)
    print(f"Ingested {n} new raw item(s).")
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
    try:
        from .agent.kol_agent import ask
    except ImportError:
        print("ask not implemented yet (P4).", file=sys.stderr)
        return 2
    print(ask(args.kol, args.question))
    return 0


def cmd_brief(args: argparse.Namespace) -> int:
    try:
        from .pipeline import brief
    except ImportError:
        print("brief not implemented yet (P5).", file=sys.stderr)
        return 2
    print(brief(args.kol, args.since))
    return 0


def cmd_debate(args: argparse.Namespace) -> int:
    try:
        from .agent.debate import debate
    except ImportError:
        print("debate not implemented yet (P4).", file=sys.stderr)
        return 2
    print(debate(args.question))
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
    sp.set_defaults(func=cmd_ask)

    sp = sub.add_parser("brief", help="recent new/changed views for a KOL")
    sp.add_argument("--kol", required=True)
    sp.add_argument("--since", default="7d", help="time window, e.g. 7d / 30d")
    sp.set_defaults(func=cmd_brief)

    sp = sub.add_parser("debate", help="both agents answer the same question")
    sp.add_argument("question")
    sp.set_defaults(func=cmd_debate)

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
