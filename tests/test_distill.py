import json
from datetime import date, datetime, timezone

import pytest

from distillation_kol import config, pipeline
from distillation_kol.distill import extractor
from distillation_kol.distill.extractor import chunk_text, extract_beliefs
from distillation_kol.models import (
    BeliefType,
    BeliefUnit,
    RawItem,
    Source,
    Stance,
)
from distillation_kol.store import Store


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


def _item() -> RawItem:
    return RawItem(
        kol_id="yt_blogger", source=Source.YOUTUBE, url="https://youtube.com/watch?v=abc",
        published_at=datetime(2026, 3, 12, tzinfo=timezone.utc), text="t", id=1,
    )


def test_extract_beliefs_salvages_bad_stance_instead_of_dropping_chunk():
    # The model sometimes puts a `type` value ('watchlist') into `stance`. That one
    # belief must be repaired (stance -> na), and the good beliefs must survive.
    payload = json.dumps({"beliefs": [
        {"type": "position", "subject": "MU", "statement": "long MU", "stance": "bullish", "quote": "q1"},
        {"type": "watchlist", "subject": "AVGO", "statement": "watching AVGO",
         "stance": "watchlist", "quote": "q2"},
    ]})
    beliefs = extract_beliefs(_item(), call=lambda s, u, model=None: payload)
    assert len(beliefs) == 2  # neither is dropped
    avgo = next(b for b in beliefs if b.subject == "AVGO")
    assert avgo.stance.value == "na"  # invalid stance coerced


def test_extract_beliefs_skips_only_the_unfixable_belief():
    # A belief missing required fields is skipped; siblings still come through.
    payload = json.dumps({"beliefs": [
        {"type": "position", "subject": "TSLA", "statement": "long TSLA", "stance": "bullish", "quote": "q"},
        {"type": "not_a_real_type", "subject": "X"},  # unfixable -> dropped
    ]})
    beliefs = extract_beliefs(_item(), call=lambda s, u, model=None: payload)
    assert [b.subject for b in beliefs] == ["TSLA"]


def test_extract_beliefs_allows_valid_empty_list():
    beliefs = extract_beliefs(_item(), call=lambda s, u, model=None: "[]")
    assert beliefs == []


@pytest.mark.parametrize(
    "payload",
    [
        "sorry, no JSON here",
        json.dumps({"beliefs": {}}),
        json.dumps({"unexpected": []}),
    ],
)
def test_extract_beliefs_rejects_malformed_or_non_list_output(payload):
    with pytest.raises(extractor.ExtractionError, match="extraction"):
        extract_beliefs(_item(), call=lambda s, u, model=None: payload)


def test_extract_beliefs_rejects_non_empty_batch_with_no_valid_beliefs():
    payload = json.dumps({
        "beliefs": [
            {"type": "not_a_real_type", "subject": "X"},
            "not an object",
        ]
    })

    with pytest.raises(extractor.ExtractionError, match="no structurally valid beliefs"):
        extract_beliefs(_item(), call=lambda s, u, model=None: payload)


def test_pipeline_distill_keeps_integer_return(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "dkol.db")
    with Store(config.DB_PATH) as store:
        store.add_raw_item(_item())

    def fake_extract(item):
        return [
            BeliefUnit(
                kol_id=item.kol_id,
                type=BeliefType.POSITION,
                subject="NVDA",
                statement="I remain bullish on NVDA",
                stance=Stance.BULLISH,
                quote="看多 NVDA",
                effective_date=item.published_at.date(),
                source_item_id=item.id,
                source_url=item.url,
            )
        ]

    monkeypatch.setattr(extractor, "extract_beliefs", fake_extract)

    inserted = pipeline.distill("yt_blogger")

    assert type(inserted) is int
    assert inserted == 1


def test_pipeline_marks_valid_empty_extraction_distilled(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "dkol.db")
    with Store(config.DB_PATH) as store:
        item_id = store.add_raw_item(_item())

    from distillation_kol import llm

    monkeypatch.setattr(llm, "call_json", lambda *args, **kwargs: "[]")

    report = pipeline.distill_report("yt_blogger")

    assert report.inserted == 0
    assert report.errors == ()
    with Store(config.DB_PATH) as store:
        assert item_id not in {
            item.id for item in store.pending_raw_items("yt_blogger")
        }


def test_pipeline_keeps_malformed_extraction_pending(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "dkol.db")
    with Store(config.DB_PATH) as store:
        item_id = store.add_raw_item(_item())

    from distillation_kol import llm

    monkeypatch.setattr(llm, "call_json", lambda *args, **kwargs: "not JSON")

    report = pipeline.distill_report("yt_blogger")

    assert report.inserted == 0
    assert len(report.errors) == 1
    assert report.errors[0].item_id == item_id
    assert "extraction" in report.errors[0].message
    with Store(config.DB_PATH) as store:
        assert [item.id for item in store.pending_raw_items("yt_blogger")] == [item_id]


def test_pipeline_uses_explicit_database_without_touching_default(monkeypatch, tmp_path):
    selected_db = tmp_path / "selected.db"
    default_db = tmp_path / "default.db"
    transcript = tmp_path / "2026-08-18_selected.txt"
    transcript.write_text("今天是八月十八日。看多 NVDA。", encoding="utf-8")
    monkeypatch.setattr(config, "DB_PATH", default_db)
    monkeypatch.setattr(
        pipeline,
        "load_kols",
        lambda: {
            "yt_blogger": config.KOLConfig(
                "yt_blogger",
                "RhinoFinance",
                "youtube",
            ),
        },
    )
    monkeypatch.setattr(extractor, "extract_beliefs", lambda item: [])

    days = pipeline.ingest_days(
        "yt_blogger",
        files=[str(transcript)],
        db_path=selected_db,
    )
    report = pipeline.distill_report("yt_blogger", db_path=selected_db)

    assert days == [date(2026, 8, 18)]
    assert report.errors == ()
    with Store(selected_db) as store:
        assert store.existing_urls("yt_blogger") == {
            "manual://yt_blogger/2026-08-18_selected.txt"
        }
        assert store.pending_raw_items("yt_blogger") == []
    assert not default_db.exists()
