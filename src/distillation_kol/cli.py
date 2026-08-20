"""命令行入口：内容管线、仪表板与每日 YouTube 自动化控制。

P0 实现 init / status；其余子命令在后续阶段接入对应模块，
当前未实现的会给出友好提示而非崩溃。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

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
    from .verification import VerificationStatus, verify_briefing

    day = date.fromisoformat(args.date) if args.date else None
    res = build_briefing(args.kol, day, force=args.force, db_path=args.db)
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

    if args.no_verify or res.cached or res.day is None or not res.video_urls:
        return 0
    try:
        verification = verify_briefing(
            args.kol,
            res.day,
            db_path=args.db,
            force=True,
        )
    except Exception as exc:  # noqa: BLE001 - the saved base briefing remains valid
        print(f"\n交叉验证失败（基础简报已保存）：{exc}", file=sys.stderr)
        return 1
    print(f"\n{verification.text}")
    if verification.status is not VerificationStatus.COMPLETED:
        print(
            f"\n交叉验证状态：{verification.status.value}（基础简报已保存，可稍后重试）",
            file=sys.stderr,
        )
        return 1
    return 0


def cmd_verify_brief(args: argparse.Namespace) -> int:
    from datetime import date

    from .verification import (
        VerificationStatus,
        verification_cache_paths,
        verify_briefing,
    )

    day = date.fromisoformat(args.date)
    try:
        result = verify_briefing(
            args.kol,
            day,
            db_path=args.db,
            force=args.force,
        )
    except Exception as exc:  # noqa: BLE001 - present a safe actionable CLI error
        print(f"交叉验证失败：{exc}", file=sys.stderr)
        return 2
    print(result.text)
    json_path, markdown_path = verification_cache_paths(
        args.kol,
        day,
        args.db,
    )
    print(
        f"\nSaved verification: {markdown_path} (data: {json_path})",
        file=sys.stderr,
    )
    return 0 if result.status is VerificationStatus.COMPLETED else 1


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
    from .automation import RunOutcome, run_youtube_daily, safe_error_message

    try:
        result = run_youtube_daily(
            dry_run=args.dry_run,
            db_path=args.db,
        )
    except Exception:
        print("youtube-daily: unexpected failure", file=sys.stderr)
        return 1

    selected = ",".join(result.selected_video_ids) or "-"
    downloaded = ",".join(result.downloaded_video_ids) or "-"
    print(
        f"youtube-daily: outcome={result.outcome.value} status={result.status.value} "
        f"retryable={str(result.retryable).lower()}"
    )
    print(
        f"selected={selected} downloaded={downloaded} "
        f"import_job={result.import_job_id or '-'} errors={len(result.errors)}"
    )
    for error in result.errors:
        print(f"error={safe_error_message(error)}")

    if result.outcome == RunOutcome.CONFIGURATION_ERROR:
        return 2
    if result.status.value == "failure" and not result.retryable:
        return 1
    if result.status.value == "failure" and result.retryable:
        return 75
    return 0


def cmd_automate_setup_browser(args: argparse.Namespace) -> int:
    """Open the dedicated profile for a one-time interactive YouTube sign-in."""
    from .automation import (
        AutomationBrowserSetupError,
        AutomationBrowserSetupStatus,
        DownloaderError,
        safe_error_message,
        setup_automation_browser,
    )

    try:
        settings = config.load_automation_settings()
        result = setup_automation_browser(
            settings,
            timeout_seconds=args.timeout_minutes * 60,
            verify_only=args.verify,
        )
    except config.AutomationConfigError as exc:
        print(
            f"setup-browser: configuration error: {safe_error_message(exc)}",
            file=sys.stderr,
        )
        return 2
    except (AutomationBrowserSetupError, DownloaderError) as exc:
        print(
            f"setup-browser: {exc.code}: {safe_error_message(exc)}",
            file=sys.stderr,
        )
        return 1
    except Exception:
        print("setup-browser: unexpected failure", file=sys.stderr)
        return 1

    if result.status == AutomationBrowserSetupStatus.READY:
        print(
            "setup-browser: ready "
            f"video={result.video_id} title={_inline(result.title)} "
            f"extension={result.extension_version or 'unknown'}"
        )
        return 0
    if result.status == AutomationBrowserSetupStatus.PROFILE_LOCKED:
        print(
            "setup-browser: setup window active; close the dedicated Edge window "
            "before verification."
        )
        _print_browser_setup_instructions(result.profile_dir)
        return 1 if args.verify else 0

    print(
        "setup-browser: launched normal Microsoft Edge "
        f"pid={result.process_id or '-'} reason={result.reason_code or 'setup_required'}"
    )
    _print_browser_setup_instructions(result.profile_dir)
    return 0


def cmd_automate_recover_download(args: argparse.Namespace) -> int:
    """Adopt one explicitly identified complete anonymous Edge MP4."""
    from .automation import DownloaderError, recover_anonymous_download, safe_error_message

    try:
        result = recover_anonymous_download(args.path, args.video_id, args.title)
    except DownloaderError as exc:
        print(
            f"recover-download: {exc.code}: {safe_error_message(exc)}",
            file=sys.stderr,
        )
        return 1
    except Exception:
        print("recover-download: unexpected failure", file=sys.stderr)
        return 1
    print(
        f"recover-download: finalized video={args.video_id} path={result}"
    )
    return 0


def _print_browser_setup_instructions(profile_dir: Path | None) -> None:
    print(f"profile={profile_dir or '-'}")
    print("1. Install the Video downloader extension from the opened Edge Add-ons page.")
    print("2. Sign in to YouTube in this dedicated Edge profile.")
    print("3. Open the video and confirm DOWNLOAD AS and at least one format link appear.")
    print("4. Close every window using this dedicated Edge profile.")
    print(
        "5. Run `dkol automate setup-browser` again, or add `--verify`, "
        "to confirm readiness."
    )


def cmd_automate_install_task(args: argparse.Namespace) -> int:
    """Install or replace the current user's daily Task Scheduler task."""
    from .automation import install_scheduled_task, safe_error_message

    try:
        settings = config.load_automation_settings()
        install_scheduled_task(settings, db_path=args.db)
    except config.AutomationConfigError as exc:
        print(f"install-task: configuration error: {safe_error_message(exc)}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"install-task: failed: {safe_error_message(exc)}", file=sys.stderr)
        return 1
    print(
        "install-task: installed "
        f"name={_inline(settings.scheduler_task_name)} "
        f"start={settings.daily_start.strftime('%H:%M')} "
        f"end={settings.daily_end.strftime('%H:%M')} "
        f"repeat={settings.repeat_minutes}m"
    )
    return 0


def cmd_automate_uninstall_task(args: argparse.Namespace) -> int:
    """Idempotently remove the current user's daily Task Scheduler task."""
    from .automation import safe_error_message, uninstall_scheduled_task

    try:
        settings = config.load_automation_settings()
        removed = uninstall_scheduled_task(settings)
    except config.AutomationConfigError as exc:
        print(
            f"uninstall-task: configuration error: {safe_error_message(exc)}",
            file=sys.stderr,
        )
        return 2
    except Exception as exc:
        print(f"uninstall-task: failed: {safe_error_message(exc)}", file=sys.stderr)
        return 1
    outcome = "removed" if removed else "already absent"
    print(f"uninstall-task: {outcome} name={_inline(settings.scheduler_task_name)}")
    return 0


def cmd_automate_status(args: argparse.Namespace) -> int:
    """Print scheduler, run, video, import, and active process status."""
    from .automation import get_automation_status, safe_error_message

    try:
        settings = config.load_automation_settings()
        status = get_automation_status(settings, db_path=args.db)
    except config.AutomationConfigError as exc:
        print(f"automation-status: configuration error: {safe_error_message(exc)}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"automation-status: failed: {safe_error_message(exc)}", file=sys.stderr)
        return 1

    scheduler = status.scheduler
    if scheduler is None:
        print("scheduler: unavailable")
    else:
        print(
            "scheduler: "
            f"installed={str(scheduler.installed).lower()} "
            f"enabled={_optional_bool(scheduler.enabled)} "
            f"state={_inline(scheduler.state or '-')} "
            f"next={_format_datetime(scheduler.next_run_time)} "
            f"last={_format_datetime(scheduler.last_run_time)} "
            f"result={scheduler.last_result if scheduler.last_result is not None else '-'}"
        )

    latest_run = status.latest_run
    if latest_run is None:
        print("latest-run: none")
    else:
        print(
            "latest-run: "
            f"started={_inline(latest_run.started_at)} "
            f"outcome={latest_run.outcome.value} status={latest_run.status.value} "
            f"retryable={str(latest_run.retryable).lower()} "
            f"errors={len(latest_run.errors)}"
        )

    video = status.latest_video
    if video is None:
        print("latest-video: none")
    else:
        print(
            "latest-video: "
            f"id={video.video_id} title={_inline(video.title)} "
            f"download={video.download_status.value} "
            f"import_job={video.import_job_id or '-'} final={video.final_status.value}"
        )

    import_job = status.latest_import_job
    if import_job is None:
        print("latest-import: none")
    else:
        print(
            "latest-import: "
            f"id={_inline(str(import_job.get('id') or '-'))} "
            f"status={_inline(str(import_job.get('status') or '-'))} "
            f"stage={_inline(str(import_job.get('stage') or '-'))}"
        )

    active = status.active_run
    if active is None:
        print("active-run: none")
    else:
        print(
            "active-run: "
            f"id={active.run_id} pid={active.pid or '-'} "
            f"running={_optional_bool(status.active_pid_running)} "
            f"started={_inline(active.started_at)}"
        )
    for error in status.errors:
        print(
            f"status-error[{_inline(error.component)}]={safe_error_message(error.message)}",
            file=sys.stderr,
        )
    return 1 if status.errors else 0


def _inline(value: object) -> str:
    text = "".join(
        character if character.isprintable() or character.isspace() else "?"
        for character in str(value)
    )
    return " ".join(text.split())


def _optional_bool(value: bool | None) -> str:
    return "-" if value is None else str(value).lower()


def _format_datetime(value: object) -> str:
    isoformat = getattr(value, "isoformat", None)
    return isoformat(timespec="seconds") if isoformat is not None else "-"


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
    sp.add_argument("--db", default=None, help="database path (default: configured DKOL_DB_PATH)")
    sp.add_argument("--no-save", action="store_true",
                    help="don't write a briefing report under consults/<date>/")
    sp.add_argument("--no-verify", action="store_true",
                    help="skip network fact verification after a freshly generated briefing")
    sp.add_argument("--force", action="store_true",
                    help="regenerate via the LLM even if a cached briefing exists")
    sp.set_defaults(func=cmd_brief)

    sp = sub.add_parser("verify-brief", help="fact-check an existing cached daily briefing")
    sp.add_argument("--kol", required=True)
    sp.add_argument("--date", required=True, help="YYYY-MM-DD")
    sp.add_argument("--db", default=None, help="database path (default: configured DKOL_DB_PATH)")
    sp.add_argument("--force", action="store_true",
                    help="replace only the verification cache, preserving the base briefing")
    sp.set_defaults(func=cmd_verify_brief)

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
    youtube_daily = automate.add_parser(
        "youtube-daily",
        help="run one cycle (retryable failure exits 75; scheduled repeats continue)",
    )
    youtube_daily.add_argument(
        "--dry-run",
        action="store_true",
        help="discover and report selection without downloading or importing",
    )
    youtube_daily.add_argument(
        "--db",
        default=None,
        help="import database path (default: DKOL_DB_PATH/data/dkol.db)",
    )
    youtube_daily.set_defaults(func=cmd_automate_youtube_daily)

    setup_browser = automate.add_parser(
        "setup-browser",
        help="set up or verify the dedicated store-installed Edge profile",
    )
    setup_browser.add_argument(
        "--verify",
        action="store_true",
        help="verify the closed dedicated Edge profile without opening a setup window",
    )
    setup_browser.add_argument(
        "--timeout-minutes",
        type=_positive_cli_int,
        default=2,
        metavar="N",
        help="maximum Playwright verification wait (default: 2)",
    )
    setup_browser.set_defaults(func=cmd_automate_setup_browser)

    recover_download = automate.add_parser(
        "recover-download",
        help="finalize one explicit complete anonymous Edge MP4",
    )
    recover_download.add_argument(
        "--path",
        type=Path,
        required=True,
        help="exact bare-UUID file path in the configured import directory",
    )
    recover_download.add_argument(
        "--video-id",
        required=True,
        help="exact 11-character YouTube video ID verified in automation state",
    )
    recover_download.add_argument(
        "--title",
        required=True,
        help="exact video title verified in automation state",
    )
    recover_download.set_defaults(func=cmd_automate_recover_download)

    install_task = automate.add_parser(
        "install-task",
        help="install or update the Windows daily scheduled task",
    )
    install_task.add_argument(
        "--db",
        default=None,
        help="database path embedded in the scheduled command",
    )
    install_task.set_defaults(func=cmd_automate_install_task)

    automate.add_parser(
        "uninstall-task",
        help="remove the Windows daily scheduled task (idempotent)",
    ).set_defaults(func=cmd_automate_uninstall_task)

    automation_status = automate.add_parser(
        "status",
        help="show scheduler, latest run/video/import, and active process status",
    )
    automation_status.add_argument(
        "--db",
        default=None,
        help="import database path used for import-job status",
    )
    automation_status.set_defaults(func=cmd_automate_status)

    return p


def _positive_cli_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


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
