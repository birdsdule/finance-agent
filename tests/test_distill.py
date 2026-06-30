from datetime import datetime, timezone

from distillation_kol.distill.extractor import chunk_text, extract_beliefs
from distillation_kol.distill.prompts import ExtractedBelief, ExtractionResult
from distillation_kol.models import BeliefType, RawItem, Source, Stance


def test_chunk_text_splits_with_overlap():
    text = "x" * 20000
    chunks = chunk_text(text, size=8000, overlap=400)
    assert len(chunks) == 3
    assert all(len(c) <= 8000 for c in chunks)


def test_chunk_text_empty():
    assert chunk_text("   ") == []


class _FakeResp:
    def __init__(self, result):
        self.parsed_output = result


class _FakeMessages:
    def __init__(self, result):
        self._result = result
        self.calls = 0

    def parse(self, **kwargs):
        self.calls += 1
        return _FakeResp(self._result)


class _FakeClient:
    def __init__(self, result):
        self.messages = _FakeMessages(result)


def test_extract_beliefs_maps_fields_and_date():
    result = ExtractionResult(
        beliefs=[
            ExtractedBelief(
                type=BeliefType.POSITION,
                subject="NVDA",
                statement="I stay long NVDA",
                stance=Stance.BULLISH,
                quote="算力需求曲线还没看到拐点",
                confidence=0.8,
            )
        ]
    )
    client = _FakeClient(result)
    item = RawItem(
        kol_id="yt_blogger",
        source=Source.YOUTUBE,
        url="https://youtube.com/watch?v=abc",
        published_at=datetime(2026, 3, 12, tzinfo=timezone.utc),
        text="some transcript",
        id=7,
    )
    beliefs = extract_beliefs(item, client=client)
    assert len(beliefs) == 1
    b = beliefs[0]
    assert b.kol_id == "yt_blogger"
    assert b.subject == "NVDA"
    assert b.quote == "算力需求曲线还没看到拐点"  # original language preserved
    assert b.effective_date.isoformat() == "2026-03-12"  # from item, not the model
    assert b.source_item_id == 7
    assert client.messages.calls == 1
