from datetime import date

from distillation_kol import config
from distillation_kol.agent import kol_agent
from distillation_kol.agent.persona import build_system_prompt, format_evidence
from distillation_kol.config import KOLConfig
from distillation_kol.models import BeliefType, BeliefUnit, KOLProfile, Stance
from distillation_kol.store import Store


def test_persona_prompt_and_evidence_formatting():
    sys = build_system_prompt("RhinoFinance", "# core\n- 别满仓")
    assert "RhinoFinance" in sys and "别满仓" in sys and "[推断]" in sys
    ev = format_evidence([
        BeliefUnit(kol_id="k", type=BeliefType.POSITION, subject="NVDA", statement="看多",
                   stance=Stance.BULLISH, quote="算力没拐点", effective_date=date(2026, 3, 12),
                   source_url="http://x/1")
    ])
    assert "NVDA" in ev and "算力没拐点" in ev and "2026-03-12" in ev and "http://x/1" in ev


class _Block:
    type = "text"
    def __init__(self, text):
        self.text = text


class _Resp:
    def __init__(self, text):
        self.content = [_Block(text)]


class _Messages:
    def __init__(self, text):
        self._text = text
        self.kwargs = None
    def create(self, **kwargs):
        self.kwargs = kwargs
        return _Resp(self._text)


class _Client:
    def __init__(self, text):
        self.messages = _Messages(text)


def test_answer_uses_persona_and_evidence(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    with Store(db) as st:
        st.add_belief(BeliefUnit(
            kol_id="k", type=BeliefType.POSITION, subject="NVDA", statement="我看多英伟达",
            stance=Stance.BULLISH, quote="算力需求没拐点", effective_date=date(2026, 3, 12),
            source_url="http://x/1",
        ))
        st.save_profile(KOLProfile(kol_id="k", summary_md="# core\n- 别满仓"))

    monkeypatch.setattr(config, "DB_PATH", db)
    monkeypatch.setattr(kol_agent, "load_kols", lambda: {"k": KOLConfig("k", "RhinoFinance", "youtube")})

    client = _Client("我大概率还是拿着。[推断]")
    out = kol_agent.answer("k", "你怎么看 NVDA?", client=client)
    assert out == "我大概率还是拿着。[推断]"
    # persona in system, evidence (with quote) in the user message
    assert "RhinoFinance" in client.messages.kwargs["system"]
    user_msg = client.messages.kwargs["messages"][0]["content"]
    assert "算力需求没拐点" in user_msg and "NVDA" in user_msg
