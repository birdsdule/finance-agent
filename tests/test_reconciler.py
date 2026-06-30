from datetime import date

from distillation_kol.models import BeliefType, BeliefUnit, Stance
from distillation_kol.profile import build_profile_md
from distillation_kol.store import Store
from distillation_kol.update import reconcile


def _belief(subject, statement, stance=Stance.NA, type=BeliefType.POSITION, d=None, quote="q"):
    return BeliefUnit(
        kol_id="k", type=type, subject=subject, statement=statement,
        stance=stance, quote=quote, effective_date=d,
    )


def _store(tmp_path):
    return Store(tmp_path / "t.db")


def test_new_subjects_all_inserted(tmp_path):
    st = _store(tmp_path)
    stats = reconcile(st, "k", [
        _belief("NVDA", "看多英伟达", Stance.BULLISH, d=date(2026, 1, 1)),
        _belief("黄金", "看多黄金", Stance.BULLISH, d=date(2026, 1, 1)),
    ])
    assert stats.inserted == 2 and stats.superseded == 0
    assert len(st.active_beliefs("k")) == 2


def test_duplicate_is_skipped(tmp_path):
    st = _store(tmp_path)
    reconcile(st, "k", [_belief("NVDA", "我看多英伟达", Stance.BULLISH, d=date(2026, 1, 1))])
    stats = reconcile(st, "k", [_belief("NVDA", "我看多英伟达", Stance.BULLISH, d=date(2026, 1, 2))])
    assert stats.inserted == 0 and stats.skipped == 1
    assert len(st.active_beliefs("k")) == 1


def test_opinion_change_supersedes_older(tmp_path):
    st = _store(tmp_path)
    reconcile(st, "k", [_belief("美债", "看空美债", Stance.BEARISH, d=date(2026, 1, 1))])
    stats = reconcile(st, "k", [_belief("美债", "转为看多美债", Stance.BULLISH, d=date(2026, 6, 1))])
    assert stats.inserted == 1 and stats.superseded == 1
    active = st.active_beliefs("k")
    assert len(active) == 1 and active[0].stance == Stance.BULLISH


def test_stable_beliefs_not_superseded(tmp_path):
    st = _store(tmp_path)
    reconcile(st, "k", [_belief("仓位管理", "永远留现金", type=BeliefType.PHILOSOPHY, d=date(2026, 1, 1))])
    reconcile(st, "k", [_belief("仓位管理", "集中持仓更好", type=BeliefType.PHILOSOPHY, d=date(2026, 6, 1))])
    # both philosophy statements coexist (no stance flip on stable types)
    assert len(st.active_beliefs("k")) == 2


def test_profile_md_groups_by_type(tmp_path):
    st = _store(tmp_path)
    reconcile(st, "k", [
        _belief("仓位", "别满仓", type=BeliefType.PHILOSOPHY, d=date(2026, 1, 1)),
        _belief("NVDA", "看多英伟达", Stance.BULLISH, d=date(2026, 1, 1)),
    ])
    md = build_profile_md(st, "k", "Test KOL")
    assert "Test KOL" in md and "Philosophy" in md and "Positions" in md and "NVDA" in md
