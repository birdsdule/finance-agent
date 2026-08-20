"""Headless smoke test of the Streamlit dashboard via streamlit's AppTest.

Verifies the app script runs end-to-end without raising and produces tabs from a
seeded database — no browser, no manual clicking.
"""
import sqlite3
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

from distillation_kol import automation, briefing, config, verification  # noqa: E402
from distillation_kol.automation import (  # noqa: E402
    AutomationLaunch,
    AutomationStatus,
    ScheduledTaskStatus,
)
from distillation_kol.models import RawItem, Source  # noqa: E402
from distillation_kol.store import Store  # noqa: E402

DASHBOARD = Path(config.__file__).resolve().parent / "analytics" / "dashboard.py"


def _seed_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE beliefs (kol_id TEXT, subject TEXT, stance TEXT,
        statement TEXT, quote TEXT, effective_date TEXT, source_url TEXT, status TEXT)""")
    conn.executemany("INSERT INTO beliefs VALUES (?,?,?,?,?,?,?,?)", [
        ("yt_blogger", "SPY", "bullish", "665-686 entry zone", "支撑665", "2026-06-25", "u1", "active"),
        ("yt_blogger", "NVDA", "bullish", "reclaim 175 support", "支撑175", "2026-06-27", "u2", "active"),
        ("yt_blogger", "NVDA", "bearish", "resistance at 200", "压力200", "2026-07-10", "u3", "superseded"),
    ])
    conn.commit()
    conn.close()


def _patch_dashboard_runtime(monkeypatch, tmp_path, db):
    monkeypatch.setattr(config, "DB_PATH", db)
    import_dir = tmp_path / "rhino"
    import_dir.mkdir()
    monkeypatch.setattr(config, "IMPORT_DIR", import_dir)
    monkeypatch.setattr(config, "IMPORT_SETTINGS_FILE", tmp_path / "import-settings.json")
    monkeypatch.setattr(config, "IMPORT_JOB_DIR", tmp_path / "import-jobs")
    monkeypatch.setattr(config, "BRIEF_CACHE_DIR", tmp_path / "briefings")
    monkeypatch.setattr(config, "VERIFICATION_CACHE_DIR", tmp_path / "verifications")
    settings = config.load_automation_settings(
        {"DKOL_AUTOMATION_ROOT": str(tmp_path / "automation")},
        project_root=tmp_path,
    )
    typed_status = AutomationStatus(
        settings=settings,
        scheduler=ScheduledTaskStatus(installed=False),
        latest_run=None,
        latest_video=None,
        latest_import_job=None,
        active_run=None,
        active_pid_running=None,
    )
    action_calls = {"launch": [], "install": [], "uninstall": []}
    monkeypatch.setattr(
        automation,
        "get_automation_status",
        lambda *args, **kwargs: typed_status,
    )
    monkeypatch.setattr(
        automation,
        "launch_youtube_daily_process",
        lambda *args, **kwargs: (
            action_calls["launch"].append((args, kwargs))
            or AutomationLaunch(
                launched=True,
                pid=4321,
                argv=("python",),
                cwd=tmp_path.resolve(),
                log_path=tmp_path / "automation" / "logs" / "manual.log",
            )
        ),
    )
    monkeypatch.setattr(
        automation,
        "install_scheduled_task",
        lambda *args, **kwargs: action_calls["install"].append((args, kwargs)),
    )
    monkeypatch.setattr(
        automation,
        "uninstall_scheduled_task",
        lambda *args, **kwargs: action_calls["uninstall"].append((args, kwargs)) or True,
    )
    # keep the smoke test offline: stub the price fetch so it falls back to sentiment
    import pandas as pd
    from distillation_kol.analytics import prices
    monkeypatch.setattr(prices, "fetch_prices",
                        lambda *a, **k: pd.DataFrame(columns=["Date", "Close"]))
    return settings, typed_status, action_calls


def test_dashboard_renders_tabs(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    _seed_db(db)
    _patch_dashboard_runtime(monkeypatch, tmp_path, db)

    at = AppTest.from_file(str(DASHBOARD), default_timeout=30)
    at.run()
    assert not at.exception
    # import center, market and at least one stock tab (NVDA / SPY) should be present
    assert len(at.tabs) >= 3
    assert at.tabs[0].label == "📥 导入中心"
    body = " ".join(str(m.value) for m in at.markdown)
    assert "观点面板" in body  # hero header rendered
    assert "每日自动抓取" in body
    assert "youtube.com/playlist" in body
    assert any("installed=否" in item.value for item in at.caption)
    labels = {button.label for button in at.button}
    assert {
        "立即检查",
        "安装/更新定时任务",
        "停用定时任务",
        "刷新状态",
    }.issubset(labels)


def test_automation_controls_have_no_render_side_effects_and_pass_selected_db(
    tmp_path,
    monkeypatch,
):
    db = tmp_path / "selected.db"
    _seed_db(db)
    settings, _status, action_calls = _patch_dashboard_runtime(
        monkeypatch,
        tmp_path,
        db,
    )

    at = AppTest.from_file(str(DASHBOARD), default_timeout=30)
    at.run()

    assert not at.exception
    assert action_calls == {"launch": [], "install": [], "uninstall": []}

    next(button for button in at.button if button.label == "立即检查").click().run()
    assert not at.exception
    assert action_calls["launch"][0][1]["db_path"] == db
    assert any("已在后台启动 PID 4321" in item.value for item in at.success)

    next(
        button for button in at.button if button.label == "安装/更新定时任务"
    ).click().run()
    assert not at.exception
    assert action_calls["install"][-1] == ((settings,), {"db_path": db})

    next(button for button in at.button if button.label == "停用定时任务").click().run()
    assert not at.exception
    assert action_calls["uninstall"][-1] == ((settings,), {})


def test_automation_action_error_is_contained_and_actionable(tmp_path, monkeypatch):
    db = tmp_path / "selected.db"
    _seed_db(db)
    _patch_dashboard_runtime(monkeypatch, tmp_path, db)

    def fail(*args, **kwargs):
        raise RuntimeError("Edge profile not ready")

    monkeypatch.setattr(automation, "launch_youtube_daily_process", fail)
    at = AppTest.from_file(str(DASHBOARD), default_timeout=30)
    at.run()

    next(button for button in at.button if button.label == "立即检查").click().run()

    assert not at.exception
    errors = " ".join(item.value for item in at.error)
    assert "Edge profile not ready" in errors
    assert "setup-browser --verify" in errors


def test_scheduler_action_errors_are_contained(tmp_path, monkeypatch):
    db = tmp_path / "selected.db"
    _seed_db(db)
    _patch_dashboard_runtime(monkeypatch, tmp_path, db)

    def fail(*args, **kwargs):
        raise RuntimeError("Task Scheduler unavailable")

    monkeypatch.setattr(automation, "install_scheduled_task", fail)
    monkeypatch.setattr(automation, "uninstall_scheduled_task", fail)
    at = AppTest.from_file(str(DASHBOARD), default_timeout=30)
    at.run()

    next(
        button for button in at.button if button.label == "安装/更新定时任务"
    ).click().run()
    assert not at.exception
    assert any("无法安装定时任务：Task Scheduler unavailable" in item.value for item in at.error)

    next(button for button in at.button if button.label == "停用定时任务").click().run()
    assert not at.exception
    assert any("无法停用定时任务：Task Scheduler unavailable" in item.value for item in at.error)


def test_automation_status_failure_does_not_crash_or_hide_controls(
    tmp_path,
    monkeypatch,
):
    db = tmp_path / "selected.db"
    _seed_db(db)
    settings, _status, action_calls = _patch_dashboard_runtime(
        monkeypatch,
        tmp_path,
        db,
    )
    monkeypatch.setattr(
        automation,
        "get_automation_status",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("scheduler unavailable")),
    )
    monkeypatch.setattr(config, "load_automation_settings", lambda: settings)

    at = AppTest.from_file(str(DASHBOARD), default_timeout=30)
    at.run()

    assert not at.exception
    assert any("无法读取自动化状态：scheduler unavailable" in item.value for item in at.error)
    assert action_calls == {"launch": [], "install": [], "uninstall": []}
    assert any(button.label == "立即检查" for button in at.button)


def test_import_tab_lists_new_and_imported_files_but_selects_only_new(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    _seed_db(db)
    _patch_dashboard_runtime(monkeypatch, tmp_path, db)
    import_dir = config.IMPORT_DIR
    new_file = import_dir / "new.txt"
    imported_file = import_dir / "already.mp4"
    new_file.write_text("new transcript", encoding="utf-8")
    imported_file.write_bytes(b"already imported")
    with Store(db) as store:
        store.add_raw_item(
            RawItem(
                kol_id="yt_blogger",
                source=Source.YOUTUBE,
                url="manual://yt_blogger/already.mp4",
                published_at=datetime(2026, 8, 17, tzinfo=timezone.utc),
                text="already imported",
            )
        )

    at = AppTest.from_file(str(DASHBOARD), default_timeout=30)
    at.run()

    assert not at.exception
    candidates = next(
        table.value for table in at.dataframe if "导入状态" in table.value.columns
    )
    assert dict(zip(candidates["文件"], candidates["导入状态"])) == {
        "new.txt": "待导入",
        "already.mp4": "已导入",
    }
    selector = next(
        item for item in at.multiselect if item.label == "选择要导入的视频"
    )
    assert selector.options == ["new.txt"]
    assert selector.value == [str(new_file.resolve())]


def test_briefing_requires_explicit_generation_and_shows_failure(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    _seed_db(db)
    with Store(db) as store:
        store.add_raw_item(
            RawItem(
                kol_id="yt_blogger",
                source=Source.YOUTUBE,
                url="manual://yt_blogger/2026-08-18.txt",
                published_at=datetime(2026, 8, 18, tzinfo=timezone.utc),
                text="今天看多 NVDA。",
            )
        )
    _patch_dashboard_runtime(monkeypatch, tmp_path, db)

    def fail_if_called(*args, **kwargs):
        raise RuntimeError("LLM unavailable")

    monkeypatch.setattr(briefing, "build_briefing", fail_if_called)
    at = AppTest.from_file(str(DASHBOARD), default_timeout=30)
    at.run()
    assert not at.exception
    assert any("尚未生成" in item.value for item in at.info)

    generate = next(button for button in at.button if button.label == "✨ 生成简报")
    generate.click().run()
    assert not at.exception
    assert any("简报生成失败：LLM unavailable" in item.value for item in at.error)


def test_briefing_verification_has_no_render_side_effect_and_contains_errors(
    tmp_path,
    monkeypatch,
):
    db = tmp_path / "t.db"
    _seed_db(db)
    with Store(db) as store:
        store.add_raw_item(
            RawItem(
                kol_id="yt_blogger",
                source=Source.YOUTUBE,
                url="manual://yt_blogger/2026-08-18.txt",
                published_at=datetime(2026, 8, 18, tzinfo=timezone.utc),
                text="ACME 发布财报。",
            )
        )
    _patch_dashboard_runtime(monkeypatch, tmp_path, db)
    briefing._write_cached_briefing("yt_blogger", datetime(2026, 8, 18).date(), db, "base")
    calls = []

    def fail(*args, **kwargs):
        calls.append((args, kwargs))
        raise RuntimeError("Tavily offline")

    monkeypatch.setattr(verification, "verify_briefing", fail)
    at = AppTest.from_file(str(DASHBOARD), default_timeout=30)
    at.run()

    assert not at.exception
    assert calls == []
    assert any(button.label == "生成交叉验证" for button in at.button)

    next(button for button in at.button if button.label == "生成交叉验证").click().run()

    assert not at.exception
    assert len(calls) == 1
    assert any("交叉验证暂不可用：Tavily offline" in item.value for item in at.error)
    assert any("基础简报未受影响" in item.value for item in at.info)


def test_import_tab_passes_selected_database_to_scan_and_job(
    tmp_path,
    monkeypatch,
):
    from distillation_kol.analytics import dashboard

    selected_db = tmp_path / "selected.db"
    selected_file = tmp_path / "selected.txt"
    selected_file.write_text("selected", encoding="utf-8")
    seen = {}

    class Column:
        def button(self, *args, **kwargs):
            return kwargs.get("key", "").startswith("start-import-job")

    fake_st = SimpleNamespace(
        markdown=lambda *args, **kwargs: None,
        caption=lambda *args, **kwargs: None,
        text_input=lambda *args, **kwargs: str(tmp_path),
        columns=lambda *args, **kwargs: (Column(), Column()),
        rerun=lambda: None,
        error=lambda *args, **kwargs: None,
        warning=lambda *args, **kwargs: None,
        success=lambda *args, **kwargs: None,
        dataframe=lambda *args, **kwargs: None,
        multiselect=lambda *args, **kwargs: [str(selected_file.resolve())],
        button=lambda *args, **kwargs: True,
    )
    monkeypatch.setattr(dashboard, "st", fake_st)
    monkeypatch.setattr(dashboard, "_render_daily_automation", lambda db_path: None)
    monkeypatch.setattr(dashboard, "load_import_directory", lambda: tmp_path)
    monkeypatch.setattr(dashboard, "save_import_directory", lambda directory: None)
    def fake_latest(kol_id, db_path=None):
        seen["latest_db"] = db_path
        return None

    monkeypatch.setattr(dashboard, "latest_job", fake_latest)
    def fake_scan(kol_id, directory, db_path=None):
        seen["scan_db"] = db_path
        return [
            SimpleNamespace(
                path=str(selected_file.resolve()),
                name=selected_file.name,
                size=selected_file.stat().st_size,
                modified_at=datetime.now(timezone.utc).isoformat(),
                imported=False,
            )
        ]

    monkeypatch.setattr(dashboard, "scan_import_folder", fake_scan)

    def fake_start(kol_id, paths, db_path=None):
        seen["job_db"] = db_path
        return {}

    monkeypatch.setattr(dashboard, "start_import_job", fake_start)

    dashboard._render_import_tab("yt_blogger", selected_db)

    assert seen == {
        "latest_db": selected_db,
        "scan_db": selected_db,
        "job_db": selected_db,
    }


def test_briefing_tab_passes_selected_database(tmp_path, monkeypatch):
    from distillation_kol.analytics import dashboard

    selected_db = tmp_path / "selected.db"
    chosen_day = datetime(2026, 8, 18, tzinfo=timezone.utc).date()
    seen = {}

    class DayColumn:
        def selectbox(self, *args, **kwargs):
            return chosen_day

    fake_st = SimpleNamespace(
        info=lambda *args, **kwargs: None,
        columns=lambda *args, **kwargs: (DayColumn(), nullcontext()),
        write=lambda *args, **kwargs: None,
        button=lambda *args, **kwargs: True,
        spinner=lambda *args, **kwargs: nullcontext(),
        error=lambda *args, **kwargs: None,
        caption=lambda *args, **kwargs: None,
        markdown=lambda *args, **kwargs: None,
        download_button=lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(dashboard, "st", fake_st)

    def fake_days(kol_id, db_path=None):
        seen["days_db"] = db_path
        return [chosen_day]

    def fake_briefing(kol_id, day, force=False, db_path=None):
        seen["brief_db"] = db_path
        return SimpleNamespace(text="briefing")

    monkeypatch.setattr(dashboard, "available_days", fake_days)
    def fake_cached(kol_id, day, db_path=None):
        seen["cache_db"] = db_path
        return None

    monkeypatch.setattr(dashboard, "load_cached_briefing", fake_cached)
    monkeypatch.setattr(dashboard, "build_briefing", fake_briefing)

    dashboard._render_briefing_tab("yt_blogger", selected_db)

    assert seen == {
        "days_db": selected_db,
        "cache_db": selected_db,
        "brief_db": selected_db,
    }


def test_price_chart_builds_candlestick(monkeypatch):
    """Offline: with a seeded OHLC frame, _price_chart returns a Plotly candlestick
    figure carrying his support/resistance lines, price labels and stance markers."""
    import pandas as pd
    import plotly.graph_objects as go
    from datetime import date

    from distillation_kol.analytics import StockNote, dashboard

    ohlc = pd.DataFrame({
        "Date": pd.to_datetime(["2026-06-20", "2026-06-21", "2026-06-22",
                                "2026-06-23", "2026-06-24"]),
        "Open": [170, 172, 174, 176, 178],
        "High": [175, 177, 179, 181, 183],
        "Low": [168, 170, 172, 174, 176],
        "Close": [173, 175, 177, 179, 181],
    })
    monkeypatch.setattr(dashboard, "_cached_prices", lambda sym, s, e: ohlc)

    notes = [
        StockNote(ticker="NVDA", date=date(2026, 6, 21), stance="bullish",
                  note="reclaim 175 support", quote="支撑175", source_url="u1",
                  levels=["175"], support=["175"], resistance=[]),
        StockNote(ticker="NVDA", date=date(2026, 6, 23), stance="bearish",
                  note="resistance at 180", quote="压力180", source_url="u2",
                  levels=["180"], support=[], resistance=["180"]),
    ]
    fig = dashboard._price_chart("NVDA", notes)
    assert isinstance(fig, go.Figure)
    kinds = [type(t).__name__ for t in fig.data]
    assert "Candlestick" in kinds
    assert kinds.count("Scatter") >= 2  # two level lines + stance markers
    assert any(a.text for a in fig.layout.annotations)  # price value labels


def test_price_chart_range_renders_band(monkeypatch):
    """A spoken range (e.g. '170-178') renders as one shaded band, not two lines."""
    import pandas as pd
    import plotly.graph_objects as go
    from datetime import date

    from distillation_kol.analytics import StockNote, dashboard

    ohlc = pd.DataFrame({
        "Date": pd.to_datetime(["2026-06-20", "2026-06-21", "2026-06-22"]),
        "Open": [170, 172, 174], "High": [180, 182, 184],
        "Low": [166, 168, 170], "Close": [175, 177, 179],
    })
    monkeypatch.setattr(dashboard, "_cached_prices", lambda sym, s, e: ohlc)
    notes = [StockNote(ticker="NVDA", date=date(2026, 6, 21), stance="bullish",
                       note="支撑区间 170到178", quote="支撑170-178", source_url="u1",
                       levels=["170-178"], support=["170-178"], resistance=[])]
    fig = dashboard._price_chart("NVDA", notes)
    assert isinstance(fig, go.Figure)
    fills = [getattr(t, "fill", None) for t in fig.data]
    assert "toself" in fills  # the range became a filled band
    # the band's label shows the full range, not a single endpoint
    assert any(a.text and "–" in a.text for a in fig.layout.annotations)


def test_price_chart_empty_returns_none(monkeypatch):
    """An empty price frame degrades to None so the dashboard shows the sentiment view."""
    import pandas as pd
    from datetime import date

    from distillation_kol.analytics import StockNote, dashboard

    monkeypatch.setattr(dashboard, "_cached_prices",
                        lambda sym, s, e: pd.DataFrame(columns=["Date", "Close"]))
    notes = [StockNote(ticker="NVDA", date=date(2026, 6, 21), stance="bullish",
                       note="x", quote="", source_url="", levels=[], support=[], resistance=[])]
    assert dashboard._price_chart("NVDA", notes) is None
