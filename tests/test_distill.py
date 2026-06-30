import json
from datetime import datetime, timezone

from distillation_kol.distill.extractor import chunk_text, extract_beliefs
from distillation_kol.models import RawItem, Source


def test_chunk_text_splits_with_overlap():
    chunks = chunk_text("x" * 20000, size=8000, overlap=400)
    assert len(chunks) == 3
    assert all(len(c) <= 8000 for c in chunks)


def test_chunk_text_empty():
    assert chunk_text("   ") == []


def test_extract_beliefs_maps_fields_and_date():
    payload = json.dumps({"beliefs": [{
        "type": "position", "subject": "NVDA", "statement": "I stay long NVDA",
        "stance": "bullish", "quote": "算力需求曲线还没看到拐点", "confidence": 0.8,
    }]})

    seen = {}

    def fake_call(system, user, model=None):
        seen["system"] = system
        seen["user"] = user
        return payload

    item = RawItem(
        kol_id="yt_blogger", source=Source.YOUTUBE, url="https://youtube.com/watch?v=abc",
        published_at=datetime(2026, 3, 12, tzinfo=timezone.utc), text="some transcript", id=7,
    )
    beliefs = extract_beliefs(item, call=fake_call)
    assert len(beliefs) == 1
    b = beliefs[0]
    assert b.subject == "NVDA"
    assert b.quote == "算力需求曲线还没看到拐点"  # original language preserved
    assert b.effective_date.isoformat() == "2026-03-12"  # from item, not the model
    assert b.source_item_id == 7
    assert "JSON" in seen["user"]  # json instruction included
