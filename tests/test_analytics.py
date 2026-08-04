import sqlite3

from distillation_kol.analytics import (
    build_notes,
    extract_levels,
    is_index,
    normalize_ticker,
    ticker_ranking,
)


def test_extract_levels_ranges_and_singles():
    # from a real GOOGL belief: two support zones (nearest one gets tagged support)
    allv, sup, res = extract_levels(
        "I'm watching Google's downside with two strong support zones at 311-325 and 298-308"
    )
    assert "311-325" in allv and "298-308" in allv
    assert "311-325" in sup  # nearest to 'support'
    assert res == []


def test_extract_levels_support_vs_resistance_tagging():
    allv, sup, res = extract_levels("244 257 这是一个强支撑 上方的强压力在268到300")
    assert "268到300" in res  # 压力 -> resistance
    assert any(x in sup for x in ("244", "257"))  # 支撑 -> support


def test_extract_levels_dollar_and_decimal():
    allv, sup, res = extract_levels("it needs to reclaim $47.50 to signal stabilization")
    assert "47.50" in allv  # $ stripped, decimal kept


def test_extract_levels_ignores_percentages_and_billions():
    allv, _, _ = extract_levels("up 7.25% in June, net sold 60亿美元 of the group")
    assert "7.25" not in allv  # percentage excluded
    assert "60" not in allv    # 亿 (hundred-million) excluded


def test_extract_levels_drops_untagged_two_digit_noise():
    # bare 2-digit numbers with no support/resistance context are noise (years/counts)
    allv, _, _ = extract_levels("FY27 增长强劲，过去10 20 天资金流出")
    assert allv == []
    # but a 2-digit number explicitly called a support level is kept
    allv2, sup2, _ = extract_levels("46 是强支撑")
    assert "46" in allv2 and "46" in sup2
    # "27年资本支出" = 2027 capex; "28年" = 2028 — these are years, not price levels
    allv, sup, _ = extract_levels("27年资本支出守口如瓶，28年继续增长，关注27、28年的指引")
    assert allv == []  # no year mistaken for a level
    # date/time tokens are also excluded
    assert extract_levels("现在是6月26号 周五晚上8点35分")[0] == []
    # a real level next to a year is still kept
    allv2, sup2, _ = extract_levels("守住175支撑，展望27年")
    assert "175" in allv2 and "175" in sup2 and "27" not in allv2


def test_is_index():
    assert is_index("标普500") and is_index("纳斯达克")
    assert not is_index("NVDA")


def test_normalize_ticker():
    assert normalize_ticker("GOOG") == "GOOGL"
    assert normalize_ticker("NVDA") == "NVDA"  # unchanged
    assert normalize_ticker("SpaceX") == "SPCX"
    assert normalize_ticker("SPY") == "标普500" and normalize_ticker("SPX") == "标普500"
    assert normalize_ticker("QQQ") == "纳斯达克" and normalize_ticker("纳指") == "纳斯达克"
    assert normalize_ticker("SOXX") == "半导体"


def test_is_index_only_broad_market():
    assert is_index("标普500") and is_index("纳斯达克")
    assert not is_index("半导体") and not is_index("NVDA")  # sectors/stocks get own tabs


def test_expand_subject_baskets():
    from distillation_kol.analytics import expand_subject
    assert expand_subject("四大科技资本支出") == ["MSFT", "GOOGL", "AMZN", "META"]
    assert expand_subject("Big Tech (Amazon, Google, Nvidia, Meta)") == ["MSFT", "GOOGL", "AMZN", "META"]
    assert expand_subject("NVDA") == ["NVDA"]
    assert expand_subject("SpaceX") == ["SPCX"]


def _seed(conn):
    conn.execute("""CREATE TABLE beliefs (kol_id TEXT, subject TEXT, stance TEXT,
        statement TEXT, quote TEXT, effective_date TEXT, source_url TEXT, status TEXT)""")
    rows = [
        ("k", "GOOGL", "bullish", "support at 311-325", "q", "2026-06-20", "u1", "active"),
        ("k", "GOOGL", "bearish", "broke 298 support", "q", "2026-07-01", "u2", "superseded"),
        ("k", "SPY", "bullish", "665-686 entry zone", "q", "2026-06-25", "u3", "active"),
    ]
    conn.executemany("INSERT INTO beliefs VALUES (?,?,?,?,?,?,?,?)", rows)


def test_build_notes_groups_and_orders_by_date_all_statuses():
    conn = sqlite3.connect(":memory:")
    _seed(conn)
    notes = build_notes(conn, "k")
    assert set(notes) == {"GOOGL", "标普500"}  # SPY consolidated into 标普500
    # both GOOGL entries kept (active + superseded) and ordered by date for the timeline
    assert [n.date.isoformat() for n in notes["GOOGL"]] == ["2026-06-20", "2026-07-01"]
    assert notes["GOOGL"][0].support == ["311-325"]


def test_build_notes_merges_ticker_aliases():
    conn = sqlite3.connect(":memory:")
    conn.execute("""CREATE TABLE beliefs (kol_id TEXT, subject TEXT, stance TEXT,
        statement TEXT, quote TEXT, effective_date TEXT, source_url TEXT, status TEXT)""")
    conn.executemany("INSERT INTO beliefs VALUES (?,?,?,?,?,?,?,?)", [
        ("k", "GOOG", "bullish", "a", "q", "2026-07-05", "u1", "active"),
        ("k", "GOOGL", "bearish", "b", "q", "2026-06-20", "u2", "active"),
    ])
    notes = build_notes(conn, "k")
    assert "GOOG" not in notes and "GOOGL" in notes  # merged under canonical GOOGL
    # merged list re-sorted by date ascending
    assert [n.date.isoformat() for n in notes["GOOGL"]] == ["2026-06-20", "2026-07-05"]


def test_daily_stance_nets_per_episode():
    from datetime import date

    from distillation_kol.analytics import StockNote, daily_stance

    def mk(d, stance):
        return StockNote("NVDA", date.fromisoformat(d), stance, "n", "q", "u")

    notes = [
        mk("2026-07-27", "bearish"), mk("2026-07-27", "na"),
        mk("2026-07-27", "neutral"), mk("2026-07-27", "bearish"),  # net negative same day
        mk("2026-07-30", "bullish"),
    ]
    out = daily_stance(notes)
    assert [(d.isoformat(), lab) for d, _, lab in out] == [
        ("2026-07-27", "bearish"), ("2026-07-30", "bullish"),
    ]  # 4 remarks on 7-27 collapse to ONE bearish episode


def test_ticker_ranking():
    conn = sqlite3.connect(":memory:")
    _seed(conn)
    ranking = ticker_ranking(build_notes(conn, "k"))
    assert ranking[0] == ("GOOGL", 2)  # most-mentioned first
