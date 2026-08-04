from datetime import date

from distillation_kol.ingest.spoken_date import extract_spoken_date


def test_simplified_and_traditional():
    # 号 (simplified) and 號 (traditional) both accepted; year anchored, not trusted
    assert extract_spoken_date("现在是美东时间26年8月3号,周一晚上", date(2026, 8, 4)) == date(2026, 8, 3)
    assert extract_spoken_date("現在是美東時間26年6月30號 週二晚上", date(2026, 7, 1)) == date(2026, 6, 30)


def test_year_from_speech_is_ignored_in_favor_of_anchor():
    # Whisper mis-hears the year ("2020"/"20"); month/day are right. Anchor fixes the year.
    assert extract_spoken_date("现在是美东时间2020年6月22号 周一", date(2026, 6, 23)) == date(2026, 6, 22)
    assert extract_spoken_date("现在是美东时间20年6月18号 周四", date(2026, 6, 19)) == date(2026, 6, 18)


def test_no_date_returns_none():
    assert extract_spoken_date("大家好 欢迎收看视野环球财经 会员专享视频", date(2026, 6, 28)) is None
    assert extract_spoken_date("", date(2026, 1, 1)) is None


def test_year_boundary_correction():
    # December episode processed/named in January -> previous year (spoken year mis-heard)
    assert extract_spoken_date("现在是2020年12月31号 周三", date(2027, 1, 1)) == date(2026, 12, 31)
    # January episode with a December anchor -> next year
    assert extract_spoken_date("现在是26年1月2号 周五", date(2026, 12, 31)) == date(2027, 1, 2)


def test_invalid_day_rejected():
    assert extract_spoken_date("现在是2月30号", date(2026, 2, 28)) is None  # Feb 30 invalid
    assert extract_spoken_date("现在是13月1号", date(2026, 12, 1)) is None  # month 13 invalid


def test_no_anchor_falls_back_to_spoken_year():
    # Without an anchor we can only use the spoken 2-digit year (best effort)
    assert extract_spoken_date("现在是26年8月3号") == date(2026, 8, 3)


def test_only_looks_near_the_start():
    # a date far into the transcript body should not be picked up as the episode date
    text = "大家好 " + "x" * 300 + " 回顾一下 5年3月2号 的走势"
    assert extract_spoken_date(text, date(2026, 8, 4)) is None
