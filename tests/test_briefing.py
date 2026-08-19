import json
from datetime import date, datetime, timezone

from distillation_kol import briefing, config
from distillation_kol.config import KOLConfig
from distillation_kol.models import RawItem, Source
from distillation_kol.store import Store


def _seed(db):
    with Store(db) as st:
        st.add_raw_item(RawItem(
            kol_id="yt_blogger", source=Source.YOUTUBE, url="manual://yt_blogger/a.mp4",
            published_at=datetime(2026, 8, 3, tzinfo=timezone.utc), text="大盘今天大涨，我看多英伟达。",
        ))
        st.add_raw_item(RawItem(
            kol_id="yt_blogger", source=Source.YOUTUBE, url="manual://yt_blogger/old.mp4",
            published_at=datetime(2026, 7, 1, tzinfo=timezone.utc), text="旧的一期。",
        ))


def test_build_briefing_latest_day(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    _seed(db)
    monkeypatch.setattr(config, "DB_PATH", db)
    monkeypatch.setattr(config, "BRIEF_CACHE_DIR", tmp_path / "briefings")
    monkeypatch.setattr(briefing, "load_kols",
                        lambda: {"yt_blogger": KOLConfig("yt_blogger", "RhinoFinance", "youtube")})

    seen = {}

    def fake_call(system, user, model=None, max_tokens=None):
        seen["system"] = system
        seen["user"] = user
        seen["max_tokens"] = max_tokens
        return "## 📌 一句话概述\n大涨看多英伟达。"

    res = briefing.build_briefing("yt_blogger", call=fake_call)
    assert res.day == date(2026, 8, 3)  # picked the latest imported day, not 7-1
    assert res.cached is False           # first call generates
    assert "英伟达" in res.text
    assert "看多英伟达" in seen["user"]      # that day's transcript fed to the model
    assert "旧的一期" not in seen["user"]     # older day excluded
    assert "1200–1800" in seen["system"]
    assert "## 📈 个股作战地图" in seen["system"]
    assert "确认与失效" in seen["system"]
    assert "年份、日期、百分比" in seen["system"]
    assert seen["max_tokens"] == 3500
    assert res.video_urls == ["manual://yt_blogger/a.mp4"]


def test_build_briefing_persistent_cache(tmp_path, monkeypatch):
    """Second call reads the on-disk cache and does NOT hit the LLM; force bypasses."""
    db = tmp_path / "t.db"
    day = date(2026, 8, 3)
    _seed(db)
    monkeypatch.setattr(config, "DB_PATH", db)
    monkeypatch.setattr(config, "BRIEF_CACHE_DIR", tmp_path / "briefings")
    monkeypatch.setattr(briefing, "load_kols",
                        lambda: {"yt_blogger": KOLConfig("yt_blogger", "RhinoFinance", "youtube")})

    calls = {"n": 0}

    def counting_call(system, user, model=None, max_tokens=None):
        calls["n"] += 1
        return f"## 概述\n生成第 {calls['n']} 次"

    first = briefing.build_briefing("yt_blogger", day=day, call=counting_call)
    assert first.cached is False and calls["n"] == 1
    assert (tmp_path / "briefings" / "yt_blogger_2026-08-03.md").exists()
    binding = json.loads(
        briefing._legacy_cache_binding_path("yt_blogger", day).read_text(encoding="utf-8")
    )
    identity = config.db_path_identity(db)
    assert binding["database_identity"] == identity
    assert binding["database_identity_sha256"] == config.db_path_hash(db, length=64)
    assert not (tmp_path / "briefings" / ".legacy-cache-binding.json").exists()

    second = briefing.build_briefing("yt_blogger", day=day, call=counting_call)
    assert second.cached is True and calls["n"] == 1     # no new LLM call
    assert second.text == first.text                      # served from cache

    forced = briefing.build_briefing(
        "yt_blogger",
        day=day,
        call=counting_call,
        force=True,
    )
    assert forced.cached is False and calls["n"] == 2     # force regenerates
    assert "第 2 次" in forced.text


def test_briefing_cache_is_scoped_by_database(tmp_path, monkeypatch):
    default_db = tmp_path / "default.db"
    other_db = tmp_path / "other.db"
    _seed(default_db)
    _seed(other_db)
    monkeypatch.setattr(config, "DB_PATH", default_db)
    monkeypatch.setattr(config, "BRIEF_CACHE_DIR", tmp_path / "briefings")
    monkeypatch.setattr(
        briefing,
        "load_kols",
        lambda: {
            "yt_blogger": KOLConfig("yt_blogger", "RhinoFinance", "youtube"),
        },
    )
    calls = []

    def database_text(system, user, model=None, max_tokens=None):
        calls.append(user)
        return f"briefing {len(calls)}"

    default_result = briefing.build_briefing(
        "yt_blogger",
        day=date(2026, 8, 3),
        call=database_text,
        db_path=default_db,
    )
    other_result = briefing.build_briefing(
        "yt_blogger",
        day=date(2026, 8, 3),
        call=database_text,
        db_path=other_db,
    )

    assert default_result.text == "briefing 1"
    assert other_result.text == "briefing 2"
    assert len(calls) == 2
    default_cache = briefing._cache_path("yt_blogger", date(2026, 8, 3), default_db)
    other_cache = briefing._cache_path("yt_blogger", date(2026, 8, 3), other_db)
    assert default_cache.name == "yt_blogger_2026-08-03.md"
    assert other_cache != default_cache
    assert briefing.load_cached_briefing(
        "yt_blogger",
        date(2026, 8, 3),
        db_path=default_db,
    ) == "briefing 1"
    assert briefing.load_cached_briefing(
        "yt_blogger",
        date(2026, 8, 3),
        db_path=other_db,
    ) == "briefing 2"


def test_regenerating_one_unbound_legacy_cache_does_not_bind_others(
    tmp_path,
    monkeypatch,
):
    cache_dir = tmp_path / "briefings"
    db_a = tmp_path / "a.db"
    db_b = tmp_path / "b.db"
    _seed(db_b)
    day = date(2026, 8, 3)
    other_day = date(2026, 7, 1)
    monkeypatch.setattr(config, "BRIEF_CACHE_DIR", cache_dir)
    monkeypatch.setattr(config, "DB_PATH", db_a)
    monkeypatch.setattr(
        briefing,
        "load_kols",
        lambda: {
            "yt_blogger": KOLConfig("yt_blogger", "RhinoFinance", "youtube"),
        },
    )
    legacy_cache = cache_dir / "yt_blogger_2026-08-03.md"
    other_legacy_cache = cache_dir / "yt_blogger_2026-07-01.md"
    legacy_cache.parent.mkdir(parents=True)
    legacy_cache.write_text("database A cached text", encoding="utf-8")
    other_legacy_cache.write_text("unrelated cached text", encoding="utf-8")
    obsolete_global_binding = cache_dir / ".legacy-cache-binding.json"
    obsolete_global_binding.write_text(
        json.dumps(
            {
                "version": 1,
                "database_identity": config.db_path_identity(db_b),
                "database_identity_sha256": config.db_path_hash(db_b, length=64),
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(config, "DB_PATH", db_b)

    assert briefing.load_cached_briefing("yt_blogger", day) is None
    assert briefing.load_cached_briefing("yt_blogger", other_day) is None
    assert legacy_cache.read_text(encoding="utf-8") == "database A cached text"
    assert other_legacy_cache.read_text(encoding="utf-8") == "unrelated cached text"

    result = briefing.build_briefing(
        "yt_blogger",
        day=day,
        force=True,
        call=lambda *args, **kwargs: "database B regenerated text",
    )

    assert result.text == "database B regenerated text"
    assert legacy_cache.read_text(encoding="utf-8") == result.text
    binding = json.loads(
        briefing._legacy_cache_binding_path("yt_blogger", day).read_text(
            encoding="utf-8"
        )
    )
    assert binding["database_identity"] == config.db_path_identity(db_b)
    assert briefing.load_cached_briefing("yt_blogger", day) == result.text
    assert briefing.load_cached_briefing("yt_blogger", other_day) is None
    assert other_legacy_cache.read_text(encoding="utf-8") == "unrelated cached text"
    assert not briefing._legacy_cache_binding_path("yt_blogger", other_day).exists()
    assert obsolete_global_binding.exists()


def test_load_cached_briefing_never_calls_llm(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BRIEF_CACHE_DIR", tmp_path / "briefings")
    day = date(2026, 8, 3)

    assert briefing.load_cached_briefing("yt_blogger", day) is None
    path = briefing._cache_path("yt_blogger", day)
    path.parent.mkdir(parents=True)
    path.write_text("  cached text\n", encoding="utf-8")
    assert briefing.load_cached_briefing("yt_blogger", day) == "cached text"


def test_build_briefing_specific_day_empty(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    _seed(db)
    monkeypatch.setattr(config, "DB_PATH", db)
    monkeypatch.setattr(config, "BRIEF_CACHE_DIR", tmp_path / "briefings")
    monkeypatch.setattr(briefing, "load_kols",
                        lambda: {"yt_blogger": KOLConfig("yt_blogger", "RhinoFinance", "youtube")})

    def boom(*a, **k):
        raise AssertionError("LLM should not be called when the day has no video")

    res = briefing.build_briefing("yt_blogger", day=date(2026, 1, 1), call=boom)
    assert res.day == date(2026, 1, 1) and res.video_urls == []
    assert "没有已导入的视频" in res.text


def test_briefing_uses_explicit_database_without_touching_default(tmp_path, monkeypatch):
    selected_db = tmp_path / "selected.db"
    default_db = tmp_path / "default.db"
    _seed(selected_db)
    monkeypatch.setattr(config, "DB_PATH", default_db)
    monkeypatch.setattr(config, "BRIEF_CACHE_DIR", tmp_path / "briefings")
    monkeypatch.setattr(
        briefing,
        "load_kols",
        lambda: {
            "yt_blogger": KOLConfig("yt_blogger", "RhinoFinance", "youtube"),
        },
    )

    result = briefing.build_briefing(
        "yt_blogger",
        call=lambda *args, **kwargs: "selected database briefing",
        db_path=selected_db,
    )

    assert briefing.available_days("yt_blogger", db_path=selected_db) == [
        date(2026, 8, 3),
        date(2026, 7, 1),
    ]
    assert result.day == date(2026, 8, 3)
    assert result.text == "selected database briefing"
    assert not default_db.exists()
