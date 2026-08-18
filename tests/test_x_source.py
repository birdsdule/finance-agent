import json

from distillation_kol import config
from distillation_kol.config import KOLConfig
from distillation_kol.ingest.x_source import XSource, _parse_date


def _src(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MANUAL_DIR", tmp_path)
    monkeypatch.setattr(config, "X_NITTER_BASE", "")
    monkeypatch.setattr(config, "TWITTERAPI_KEY", "")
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
    # twitterapi.io createdAt format
    assert _parse_date("Tue Dec 10 07:00:30 +0000 2024").year == 2024


class _FakeResp:
    def __init__(self, payload):
        self._p = payload
        self.status_code = 200
    def raise_for_status(self):
        pass
    def json(self):
        return self._p


def test_twitterapi_paginates_and_stops_on_known(monkeypatch, tmp_path):
    import httpx
    src, _ = _src(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "TWITTERAPI_KEY", "k")
    monkeypatch.setattr(config, "TWITTERAPI_DELAY", 0)  # no real sleeps in tests

    # real shape: tweets nested under data.tweets, pagination at top level
    pages = {
        "": {"status": "success", "has_next_page": True, "next_cursor": "c1",
             "data": {"tweets": [{"id": "9", "text": "新推文A", "url": "https://x.com/xguy/status/9",
                                  "createdAt": "Tue Dec 10 07:00:30 +0000 2024"}]}},
        "c1": {"status": "success", "has_next_page": True, "next_cursor": "c2",
               "data": {"tweets": [{"id": "8", "text": "新推文B", "url": "https://x.com/xguy/status/8"},
                                   {"id": "7", "text": "旧推文", "url": "https://x.com/xguy/status/7"}]}},
    }

    def fake_get(url, headers=None, params=None, timeout=None):
        return _FakeResp(pages[params.get("cursor", "")])

    monkeypatch.setattr(httpx, "get", fake_get)
    # status/7 already stored -> should stop after page c1 and not request c2
    items = src.fetch_new({"https://x.com/xguy/status/7"})
    texts = [it.text for it in items]
    assert texts == ["新推文A", "新推文B"]  # known one skipped, c2 never fetched
    assert items[0].published_at.year == 2024


def test_twitterapi_backfill_paginates_past_known(monkeypatch, tmp_path):
    import httpx
    src, _ = _src(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "TWITTERAPI_KEY", "k")
    monkeypatch.setattr(config, "TWITTERAPI_DELAY", 0)

    pages = {
        "": {"status": "success", "has_next_page": True, "next_cursor": "c1",
             "data": {"tweets": [{"id": "9", "text": "已存", "url": "https://x.com/xguy/status/9"}]}},
        "c1": {"status": "success", "has_next_page": False, "next_cursor": "",
               "data": {"tweets": [{"id": "1", "text": "更老的新推文", "url": "https://x.com/xguy/status/1"}]}},
    }
    monkeypatch.setattr(httpx, "get", lambda url, headers=None, params=None, timeout=None: _FakeResp(pages[params.get("cursor", "")]))

    # page 1 is entirely known; backfill must NOT stop — it continues to the older page.
    items = src.fetch_new({"https://x.com/xguy/status/9"}, full=True)
    assert [it.text for it in items] == ["更老的新推文"]
