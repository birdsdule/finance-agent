import json

from distillation_kol import config
from distillation_kol.config import KOLConfig
from distillation_kol.ingest.x_source import XSource, _parse_date


def _src(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MANUAL_DIR", tmp_path)
    monkeypatch.setattr(config, "X_NITTER_BASE", "")
    cfg = KOLConfig(kol_id="x_blogger", name="X Guy", source="x", handle="xguy")
    folder = tmp_path / "x_blogger"
    folder.mkdir(parents=True)
    return XSource(cfg), folder


def test_jsonl_and_json_and_txt(monkeypatch, tmp_path):
    src, folder = _src(monkeypatch, tmp_path)
    (folder / "a.jsonl").write_text(
        json.dumps({"id": "111", "text": "看多比特币", "created_at": "2026-05-01"}) + "\n"
        + json.dumps({"url": "https://x.com/xguy/status/222", "full_text": "减仓黄金"}) + "\n",
        encoding="utf-8",
    )
    (folder / "b.json").write_text(
        json.dumps({"tweets": [{"id": 333, "text": "现金为王", "timestamp": 1740000000}]}),
        encoding="utf-8",
    )
    (folder / "c.txt").write_text("第一条推文\n\n第二条推文", encoding="utf-8")

    items = src.fetch_new(set())
    texts = {it.text for it in items}
    assert "看多比特币" in texts and "减仓黄金" in texts and "现金为王" in texts
    assert "第一条推文" in texts and "第二条推文" in texts
    # synthesized URL from id when no url present
    assert any(it.url == "https://x.com/xguy/status/111" for it in items)
    # explicit url honored
    assert any(it.url == "https://x.com/xguy/status/222" for it in items)
    # date parsed
    bitcoin = next(it for it in items if it.text == "看多比特币")
    assert bitcoin.published_at.date().isoformat() == "2026-05-01"


def test_dedup_against_known(monkeypatch, tmp_path):
    src, folder = _src(monkeypatch, tmp_path)
    (folder / "a.jsonl").write_text(
        json.dumps({"url": "https://x.com/xguy/status/1", "text": "hi"}) + "\n", encoding="utf-8"
    )
    items = src.fetch_new({"https://x.com/xguy/status/1"})
    assert items == []  # already known -> skipped


def test_parse_date_formats():
    assert _parse_date("2026-05-01").year == 2026
    assert _parse_date(1740000000).year == 2025
    assert _parse_date(None) is None
    assert _parse_date("garbage") is None
