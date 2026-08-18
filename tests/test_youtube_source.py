import os
import time

import pytest

from distillation_kol import config
from distillation_kol.config import KOLConfig
from distillation_kol.ingest.youtube_source import YouTubeSource, _date_from_name


def _src(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MANUAL_DIR", tmp_path)
    # no cookie file in tests
    monkeypatch.setattr(config, "YT_COOKIEFILE", str(tmp_path / "nope.txt"))
    cfg = KOLConfig(kol_id="yt_blogger", name="Rhino", source="youtube",
                    channel_url="https://youtube.com/@x")
    src = YouTubeSource(cfg)
    # force the online listing to fail so we exercise the manual-import fallback path
    monkeypatch.setattr(src, "_list_video_ids", lambda limit: (_ for _ in ()).throw(RuntimeError("bot-gate")))
    folder = tmp_path / "yt_blogger"
    folder.mkdir(parents=True)
    return src, folder


def test_manual_txt_and_vtt_used_directly(monkeypatch, tmp_path):
    src, folder = _src(monkeypatch, tmp_path)
    (folder / "2026-06-30_notes.txt").write_text("大盘今天反弹，我看多算力。", encoding="utf-8")
    (folder / "clip.vtt").write_text(
        "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n看多英伟达\n\n"
        "00:00:03.000 --> 00:00:05.000\n减仓黄金\n",
        encoding="utf-8",
    )

    items = src.fetch_new(set())
    by_url = {it.url: it for it in items}
    assert "manual://yt_blogger/2026-06-30_notes.txt" in by_url
    assert "manual://yt_blogger/clip.vtt" in by_url
    txt = by_url["manual://yt_blogger/2026-06-30_notes.txt"]
    assert txt.text == "大盘今天反弹，我看多算力。"
    assert txt.published_at.date().isoformat() == "2026-06-30"  # date parsed from filename
    vtt = by_url["manual://yt_blogger/clip.vtt"]
    assert "看多英伟达" in vtt.text and "减仓黄金" in vtt.text  # timestamps stripped


def test_manual_spoken_date_overrides_filename_date(monkeypatch, tmp_path):
    src, folder = _src(monkeypatch, tmp_path)
    # filename says 07-01, but he says "6月30号" -> spoken date wins (year anchored to filename)
    (folder / "2026-07-01_ep.txt").write_text(
        "大家好 欢迎回到视野环球财经 现在是美东时间26年6月30号 周二晚上", encoding="utf-8"
    )
    item = next(it for it in src.fetch_new(set()) if it.url.endswith("2026-07-01_ep.txt"))
    assert item.published_at.date().isoformat() == "2026-06-30"


def test_manual_no_date_filename_uses_mtime_year_plus_spoken(monkeypatch, tmp_path):
    src, folder = _src(monkeypatch, tmp_path)
    # filename has no date; year comes from file mtime, month/day from speech
    f = folder / "美股大盘点评.txt"
    f.write_text("大家好 现在是美东时间26年5月20号 周三晚上", encoding="utf-8")
    ts = time.mktime((2026, 8, 4, 12, 0, 0, 0, 0, -1))
    os.utime(f, (ts, ts))
    item = next(it for it in src.fetch_new(set()) if it.url.endswith("美股大盘点评.txt"))
    assert item.published_at.date().isoformat() == "2026-05-20"


def test_manual_audio_transcribed_via_backend(monkeypatch, tmp_path):
    src, folder = _src(monkeypatch, tmp_path)
    (folder / "ep1.m4a").write_bytes(b"fake audio")
    monkeypatch.setattr(config, "TRANSCRIBE_BACKEND", "azure")
    # inject the transcribe function used inside _read_manual_file
    monkeypatch.setattr("distillation_kol.transcribe.transcribe", lambda p: "转写出来的文本")

    items = src.fetch_new(set())
    audio = next(it for it in items if it.url.endswith("ep1.m4a"))
    assert audio.text == "转写出来的文本"


def test_manual_skips_known_url_before_transcribing(monkeypatch, tmp_path):
    src, folder = _src(monkeypatch, tmp_path)
    (folder / "ep1.m4a").write_bytes(b"fake audio")

    def boom(p):  # must NOT be called for an already-known file
        raise AssertionError("should not transcribe a known file")

    monkeypatch.setattr("distillation_kol.transcribe.transcribe", boom)
    items = src.fetch_new({"manual://yt_blogger/ep1.m4a"})
    assert items == []  # skipped, no transcription attempted


def test_manual_ignores_unrelated_files(monkeypatch, tmp_path):
    src, folder = _src(monkeypatch, tmp_path)
    (folder / "readme.md").write_text("not a transcript", encoding="utf-8")
    (folder / "cover.jpg").write_bytes(b"img")
    assert src.fetch_new(set()) == []


def test_date_from_name():
    assert _date_from_name("2026-06-30_title.m4a").date().isoformat() == "2026-06-30"
    assert _date_from_name("20260630-title.mp3").date().isoformat() == "2026-06-30"
    assert _date_from_name("no-date-here.txt") is None
    assert _date_from_name("2026-13-40_bad.txt") is None  # invalid month/day -> None


def test_import_files_by_path(monkeypatch, tmp_path):
    src, _folder = _src(monkeypatch, tmp_path)
    # a file living anywhere (e.g. the user's Downloads), not in data/manual/
    dl = tmp_path / "Downloads"
    dl.mkdir()
    f = dl / "2026-07-28_latest.txt"
    f.write_text("今天讲存储和光模块。", encoding="utf-8")

    items = list(src.import_files([str(f)], set()))
    assert len(items) == 1
    assert items[0].url == "manual://yt_blogger/2026-07-28_latest.txt"
    assert items[0].text == "今天讲存储和光模块。"
    assert items[0].published_at.date().isoformat() == "2026-07-28"


def test_import_files_skips_known(monkeypatch, tmp_path):
    src, _folder = _src(monkeypatch, tmp_path)
    f = tmp_path / "ep.txt"
    f.write_text("hi", encoding="utf-8")
    items = list(src.import_files([str(f)], {"manual://yt_blogger/ep.txt"}))
    assert items == []


def test_import_files_surfaces_processing_errors(monkeypatch, tmp_path):
    src, _folder = _src(monkeypatch, tmp_path)
    missing = tmp_path / "does_not_exist.m4a"
    with pytest.raises(FileNotFoundError, match="does_not_exist.m4a"):
        list(src.import_files([str(missing)], set()))

    audio = tmp_path / "broken.m4a"
    audio.write_bytes(b"fake audio")
    monkeypatch.setattr(config, "TRANSCRIBE_BACKEND", "azure")
    monkeypatch.setattr(
        "distillation_kol.transcribe.transcribe",
        lambda path: (_ for _ in ()).throw(RuntimeError("Whisper unavailable")),
    )
    with pytest.raises(RuntimeError, match="Whisper unavailable"):
        list(src.import_files([str(audio)], set()))


def test_import_dir_batches_folder(monkeypatch, tmp_path):
    src, _folder = _src(monkeypatch, tmp_path)
    d = tmp_path / "batch"
    d.mkdir()
    (d / "2026-07-01_a.txt").write_text("第一期", encoding="utf-8")
    (d / "2026-07-02_b.txt").write_text("第二期", encoding="utf-8")
    (d / "note.md").write_text("ignore me", encoding="utf-8")  # non-media ignored
    items = list(src.import_dir(str(d), set()))
    assert [it.url.split("/")[-1] for it in items] == ["2026-07-01_a.txt", "2026-07-02_b.txt"]
