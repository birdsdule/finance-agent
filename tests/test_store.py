from datetime import date, datetime, timezone

from distillation_kol.models import BeliefType, BeliefUnit, RawItem, Source, Stance
from distillation_kol.store import Store


def _store(tmp_path):
    return Store(tmp_path / "t.db")


def test_raw_item_dedup(tmp_path):
    st = _store(tmp_path)
    item = RawItem(kol_id="k", source=Source.YOUTUBE, url="u", text="hello world")
    first = st.add_raw_item(item)
    dup = st.add_raw_item(item)  # same content_hash
    assert first is not None
    assert dup is None  # 去重生效


def test_belief_search_and_supersede(tmp_path):
    st = _store(tmp_path)
    rid = st.add_raw_item(RawItem(kol_id="k", source=Source.X, url="u", text="nvda is great"))
    old = st.add_belief(
        BeliefUnit(
            kol_id="k", type=BeliefType.POSITION, subject="NVDA",
            statement="看多英伟达", stance=Stance.BULLISH, quote="算力需求没拐点",
            effective_date=date(2026, 3, 12), source_item_id=rid,
        )
    )
    hits = st.search_beliefs("k", "NVDA 英伟达")
    assert any(b.id == old for b in hits)

    new = st.add_belief(
        BeliefUnit(
            kol_id="k", type=BeliefType.POSITION, subject="NVDA",
            statement="转为中性", stance=Stance.NEUTRAL, quote="估值过高",
        )
    )
    st.mark_superseded(old, new)
    active = st.active_beliefs("k")
    assert all(b.id != old for b in active)  # 旧的已被标记 superseded


def test_recent_beliefs_since(tmp_path):
    st = _store(tmp_path)
    st.add_belief(
        BeliefUnit(kol_id="k", type=BeliefType.RISK, subject="仓位", statement="不满仓", quote="留现金")
    )
    rows = st.recent_beliefs_since("k", datetime(2000, 1, 1, tzinfo=timezone.utc))
    assert len(rows) == 1
