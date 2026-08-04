from datetime import date, datetime

from distillation_kol import config, report
from distillation_kol.models import BeliefType, BeliefUnit, Stance


def _belief() -> BeliefUnit:
    return BeliefUnit(
        kol_id="x_blogger", type=BeliefType.POSITION, subject="NVDA",
        statement="我看多英伟达", stance=Stance.BULLISH, quote="算力需求没拐点",
        effective_date=date(2026, 3, 12), source_url="http://x/1",
    )


def test_render_includes_meta_body_and_sources():
    md = report.render(
        "你对 NVDA 怎么看",
        "NVDA 是节拍器。[推断]",
        meta={"KOL": "aleabitoreddit (x_blogger)", "模型 / Model": "claude"},
        sources=[_belief()],
    )
    assert md.startswith("# 你对 NVDA 怎么看")
    assert "**KOL**: aleabitoreddit (x_blogger)" in md
    assert "NVDA 是节拍器。[推断]" in md
    # source appendix carries the verbatim quote, url and date for verification
    assert "算力需求没拐点" in md and "http://x/1" in md and "2026-03-12" in md


def test_render_includes_web_sources():
    md = report.render(
        "INTU 调研",
        "正文 [1]",
        web_sources=[("Intuit 10-K", "https://sec.gov/intu"), ("Rival", "https://x.com/r")],
    )
    assert "## 联网来源 / Web sources" in md
    assert "[Intuit 10-K](https://sec.gov/intu)" in md
    assert "[Rival](https://x.com/r)" in md


def test_slug_keeps_cjk_and_drops_punctuation():
    assert report._slug("你对 NVDA 怎么看？") == "你对-NVDA-怎么看"
    assert report._slug("!!!") == "consult"


def test_write_consult_writes_under_dated_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONSULT_DIR", tmp_path)
    when = datetime(2026, 7, 1, 11, 22, 33)
    path = report.write_consult(
        "ask", "你对 NVDA 怎么看", "正文", meta={"KOL": "x"}, sources=[_belief()], when=when,
    )
    assert path.parent.name == "2026-07-01"
    assert path.name == "112233_ask_你对-NVDA-怎么看.md"
    assert path.exists()
    assert "正文" in path.read_text(encoding="utf-8")
