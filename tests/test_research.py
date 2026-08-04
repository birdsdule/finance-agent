from datetime import date

from distillation_kol import config
from distillation_kol.config import KOLConfig
from distillation_kol.models import BeliefType, BeliefUnit, KOLPlaybook, Stance
from distillation_kol.research import agent, playbook
from distillation_kol.research.search import SearchResult, search_many, tavily_search
from distillation_kol.store import Store


class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def _framework_belief(subject: str, statement: str) -> BeliefUnit:
    return BeliefUnit(
        kol_id="x_blogger", type=BeliefType.FRAMEWORK, subject=subject,
        statement=statement, stance=Stance.NA, quote="q", effective_date=date(2026, 5, 1),
        source_url="http://x/1",
    )


# ---------------- search ----------------
def test_tavily_search_parses_and_caps(monkeypatch):
    import httpx

    captured = {}

    def fake_post(url, json=None, timeout=None):
        captured["url"] = url
        captured["query"] = json["query"]
        return _Resp({"results": [
            {"title": "A", "url": "http://a", "content": "ca"},
            {"title": "B", "url": "http://b", "content": "cb"},
            {"title": "no-url", "url": "", "content": "skip"},
        ]})

    monkeypatch.setattr(httpx, "post", fake_post)
    out = tavily_search("intu suppliers", max_results=5, api_key="k")
    assert captured["url"].endswith("/search")
    assert [r.url for r in out] == ["http://a", "http://b"]  # blank url skipped


def test_tavily_search_requires_key(monkeypatch):
    monkeypatch.setattr(config, "TAVILY_API_KEY", "")
    try:
        tavily_search("x")
        assert False, "expected RuntimeError"
    except RuntimeError as e:
        assert "TAVILY_API_KEY" in str(e)


def test_search_many_dedupes_and_tolerates_failures():
    def fake(q, k):
        if q == "boom":
            raise ValueError("down")
        return [SearchResult("t", "http://dup", "c"), SearchResult("t2", f"http://{q}", "c")]

    out = search_many(["boom", "q1", "q2"], search=fake)
    urls = [r.url for r in out]
    assert "http://dup" in urls and urls.count("http://dup") == 1  # deduped
    assert "http://q1" in urls and "http://q2" in urls  # boom skipped, others kept


# ---------------- playbook ----------------
def test_build_playbook_synthesizes_and_stores(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    with Store(db) as st:
        st.add_belief(_framework_belief("chokepoints", "map the supply-chain chokepoint"))
        st.add_belief(_framework_belief("subsidies", "track CHIPS-act grant recipients"))

        seen = {}

        def fake_call(system, user, model=None, max_tokens=None):
            seen["user"] = user
            return "# playbook\n- map chokepoints\n- track subsidies"

        pb = playbook.build_playbook(st, "x_blogger", "aleabitoreddit", call=fake_call)
        assert isinstance(pb, KOLPlaybook) and pb.version == 1
        assert "chokepoint" in seen["user"]  # framework evidence fed to the prompt
        assert st.latest_playbook("x_blogger").playbook_md.startswith("# playbook")


def test_get_or_build_returns_existing_without_calling(tmp_path):
    db = tmp_path / "t.db"
    with Store(db) as st:
        st.save_playbook(KOLPlaybook(kol_id="x_blogger", playbook_md="# existing"))

        def boom(*a, **k):
            raise AssertionError("should not rebuild")

        pb = playbook.get_or_build_playbook(st, "x_blogger", "aleabitoreddit", call=boom)
        assert pb.playbook_md == "# existing"


# ---------------- research agent ----------------
def test_research_pipeline_plan_search_synthesize(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    with Store(db) as st:
        st.save_playbook(KOLPlaybook(kol_id="x_blogger", playbook_md="# pb\n- chokepoints"))

    monkeypatch.setattr(config, "DB_PATH", db)
    monkeypatch.setattr(agent, "load_kols",
                        lambda: {"x_blogger": KOLConfig("x_blogger", "aleabitoreddit", "x")})

    calls = {}

    def fake_json(system, user, model=None):
        calls["plan_user"] = user
        return '{"angles": ["supply chain"], "search_queries": ["INTU suppliers", "INTU rivals"]}'

    def fake_text(system, user, model=None, max_tokens=None):
        calls["synth_user"] = user
        return "INTU 报告：套用瓶颈框架 [1]。[推断]"

    def fake_search(q, k):
        return [SearchResult(f"title-{q}", f"http://{q.split()[1]}", "content")]

    res = agent.research("x_blogger", "INTU",
                         call_text=fake_text, call_json=fake_json, search=fake_search)

    assert res.text.startswith("INTU 报告")
    assert res.target == "INTU" and res.kol_name == "aleabitoreddit"
    assert res.angles == ["supply chain"]
    # both search queries ran and produced web sources
    assert sorted(u for _, u in res.web_sources) == ["http://rivals", "http://suppliers"]
    # evidence was numbered and passed into synthesis
    assert "[1]" in calls["synth_user"] and "# pb" in calls["synth_user"]


def test_parse_plan_falls_back_on_bad_json():
    plan = agent._parse_plan("not json", "INTU")
    assert plan.search_queries  # non-empty fallback queries
    assert any("INTU" in q for q in plan.search_queries)
