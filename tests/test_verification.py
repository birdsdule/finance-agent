from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from distillation_kol import briefing, cli, config, verification
from distillation_kol.config import KOLConfig
from distillation_kol.models import RawItem, Source
from distillation_kol.research.search import SearchResult
from distillation_kol.store import Store
from distillation_kol.verification import (
    EvidenceSource,
    FactualClaim,
    SourceAuthorityTier,
    Verdict,
    VerdictSynthesisError,
    VerificationCacheError,
    VerificationResult,
    VerificationStatus,
)

DAY = date(2026, 8, 18)


def _claim(claim_id: str, query: str | None = None) -> FactualClaim:
    return FactualClaim(
        id=claim_id,
        claim=f"{claim_id} 客观事件已经发生",
        category="event",
        entities=["ACME"],
        date_context=DAY.isoformat(),
        search_query=query or f"{claim_id} official event",
    )


def _source(
    source_id: str,
    claim_id: str,
    domain: str,
    tier: SourceAuthorityTier,
) -> EvidenceSource:
    return EvidenceSource(
        id=source_id,
        claim_ids=[claim_id],
        title=f"{domain} source",
        url=f"https://{domain}/article",
        snippet="evidence",
        domain=domain,
        authority_tier=tier,
    )


def _seed_ready_briefing(
    tmp_path: Path,
    monkeypatch,
    *,
    db_name: str = "dkol.db",
    briefing_text: str = "## 基础简报\nACME 发布了财报。",
) -> Path:
    db = tmp_path / db_name
    monkeypatch.delenv("DKOL_VERIFICATION_CACHE_DIR", raising=False)
    monkeypatch.setattr(config, "DB_PATH", db)
    monkeypatch.setattr(config, "BRIEF_CACHE_DIR", tmp_path / "briefings")
    monkeypatch.setattr(config, "VERIFICATION_CACHE_DIR", tmp_path / "verifications")
    monkeypatch.setattr(
        verification,
        "load_kols",
        lambda: {
            "yt_blogger": KOLConfig("yt_blogger", "RhinoFinance", "youtube"),
        },
    )
    with Store(db) as store:
        store.add_raw_item(
            RawItem(
                kol_id="yt_blogger",
                source=Source.YOUTUBE,
                url=f"manual://yt_blogger/{db_name}.txt",
                published_at=datetime(2026, 8, 18, tzinfo=timezone.utc),
                text="ACME 在 2026 年第二季度营收增长 10%。",
            )
        )
    briefing._write_cached_briefing("yt_blogger", DAY, db, briefing_text)
    return db


def _verification_result(status: VerificationStatus) -> VerificationResult:
    now = datetime.now(timezone.utc)
    return VerificationResult(
        schema_version=verification.SCHEMA_VERSION,
        prompt_version=verification.PROMPT_VERSION,
        status=status,
        kol_id="yt_blogger",
        kol_name="RhinoFinance",
        day=DAY,
        database_identity=config.db_path_identity("selected.db"),
        database_hash=config.db_path_hash("selected.db"),
        started_at=now,
        completed_at=now,
        claims=[],
        verdicts=[],
        errors=[],
        sources=[],
        text="## 🔎 网络交叉验证",
    )


def test_extract_excludes_opinions_caps_and_deduplicates():
    claims = [
        {
            "id": "opinion",
            "claim": "我看多 NVDA，明年会翻倍",
            "category": "opinion",
            "entities": ["NVDA"],
            "date_context": "2026",
            "search_query": "NVDA outlook",
        },
        {
            "id": "technical",
            "claim": "NVDA 支撑位是 170",
            "category": "technical",
            "entities": ["NVDA"],
            "date_context": "",
            "search_query": "NVDA 170",
        },
    ]
    for index in range(10):
        claims.append(
            {
                "id": f"raw-{index}",
                "claim": f"公司 {index} 在第二季度发布客观事件 {index}%",
                "category": "company event",
                "entities": [f"Company {index}"],
                "date_context": "2026 Q2",
                "search_query": f"Company {index} Q2 event official",
            }
        )
    claims.insert(5, dict(claims[3], id="duplicate"))

    result = verification.extract_factual_claims(
        "transcript",
        "briefing",
        call_json=lambda *args, **kwargs: {"claims": claims},
    )

    assert len(result) == 8
    assert [claim.id for claim in result] == [f"C{i}" for i in range(1, 9)]
    assert all("看多" not in claim.claim and "支撑" not in claim.claim for claim in result)
    assert len({claim.claim for claim in result}) == 8


def test_search_runs_once_per_claim_sanitizes_dedupes_and_ranks():
    claims = [_claim("C1", "first query"), _claim("C2", "second query")]
    calls = []

    def fake_search(query, max_results):
        calls.append((query, max_results))
        if query == "second query":
            return []
        return [
            SearchResult("Unknown", "https://blog.example.com/post#part", "unknown"),
            SearchResult(
                "Reuters",
                "https://www.reuters.com/world/story?token=secret#section",
                "major",
            ),
            SearchResult("SEC", "https://www.sec.gov/Archives/report#one", "filing"),
            SearchResult("SEC duplicate", "https://www.sec.gov/Archives/report#two", "filing"),
            SearchResult("Bad", "javascript:alert(1)", "bad"),
        ]

    sources, errors = verification.search_claim_evidence(claims, search=fake_search)

    assert calls == [("first query", 4), ("second query", 4)]
    assert errors == []
    assert [source.authority_tier for source in sources] == [
        SourceAuthorityTier.PRIMARY_OFFICIAL,
        SourceAuthorityTier.MAJOR_NEWS,
        SourceAuthorityTier.UNKNOWN,
    ]
    assert len({source.url for source in sources}) == len(sources)
    assert all("#" not in source.url for source in sources)
    assert "secret" not in sources[1].url
    assert "REDACTED" in sources[1].url
    assert all(source.url.startswith(("http://", "https://")) for source in sources)


def test_source_sufficiency_and_structured_verdict_rules():
    primary = _source(
        "E1", "C1", "sec.gov", SourceAuthorityTier.PRIMARY_OFFICIAL
    )
    reuters = _source("E2", "C1", "reuters.com", SourceAuthorityTier.MAJOR_NEWS)
    ft = _source("E3", "C1", "ft.com", SourceAuthorityTier.MAJOR_NEWS)
    assert verification.has_sufficient_confirmation([primary])
    assert not verification.has_sufficient_confirmation([reuters])
    assert verification.has_sufficient_confirmation([reuters, ft])


def test_source_authority_recognizes_central_banks_and_company_corporate_sites():
    assert (
        verification.source_authority_tier("www.atlantafed.org")
        is SourceAuthorityTier.PRIMARY_OFFICIAL
    )
    assert (
        verification.source_authority_tier("corporate.homedepot.com")
        is SourceAuthorityTier.PRIMARY_OFFICIAL
    )
    assert (
        verification.source_authority_tier("newsroom.example.com")
        is SourceAuthorityTier.PRIMARY_OFFICIAL
    )

    claims = [_claim("C1"), _claim("C2"), _claim("C3")]
    sources = [
        _source("E1", "C1", "reuters.com", SourceAuthorityTier.MAJOR_NEWS),
        _source("E2", "C2", "ft.com", SourceAuthorityTier.MAJOR_NEWS),
        _source("E3", "C3", "example.com", SourceAuthorityTier.UNKNOWN),
    ]
    verdicts = verification.synthesize_claim_verdicts(
        claims,
        sources,
        call_json=lambda *args, **kwargs: {
            "verdicts": [
                {
                    "claim_id": "C1",
                    "verdict": "partial",
                    "explanation": "事件成立，但数字不同。",
                    "evidence_ids": ["E1"],
                },
                {
                    "claim_id": "C2",
                    "verdict": "contradicted",
                    "explanation": "可靠来源直接否定。",
                    "evidence_ids": ["E2"],
                },
                {
                    "claim_id": "C3",
                    "verdict": "insufficient",
                    "explanation": "只有未知来源。",
                    "evidence_ids": ["E3"],
                },
            ]
        },
    )
    assert [verdict.verdict for verdict in verdicts] == [
        Verdict.PARTIAL,
        Verdict.CONTRADICTED,
        Verdict.INSUFFICIENT,
    ]


def test_synthesis_normalizes_invalid_claims_without_losing_valid_siblings():
    claims = [_claim(f"C{index}") for index in range(1, 6)]
    sources = [
        _source("E1", "C1", "sec.gov", SourceAuthorityTier.PRIMARY_OFFICIAL),
        _source("E2", "C2", "reuters.com", SourceAuthorityTier.MAJOR_NEWS),
        _source("E3", "C3", "ft.com", SourceAuthorityTier.MAJOR_NEWS),
        _source("E4", "C4", "example.com", SourceAuthorityTier.UNKNOWN),
    ]

    verdicts = verification.synthesize_claim_verdicts(
        claims,
        sources,
        call_json=lambda *args, **kwargs: {
            "verdicts": [
                {
                    "claim_id": "C1",
                    "verdict": "confirmed",
                    "explanation": "SEC 文件直接支持。",
                    "evidence_ids": ["E1"],
                },
                {
                    "claim_id": "C2",
                    "verdict": "confirmed",
                    "explanation": "只有一个媒体来源。",
                    "evidence_ids": ["E2", "E404"],
                },
                {
                    "claim_id": "C3",
                    "verdict": "contradicted",
                    "explanation": "可靠来源 https://hallucinated.example/source 直接否定。",
                    "evidence_ids": ["E3"],
                },
                {
                    "claim_id": "C4",
                    "verdict": "partial",
                    "explanation": "未知来源只支持一部分。",
                    "evidence_ids": ["E4"],
                },
            ]
        },
    )

    assert [verdict.verdict for verdict in verdicts] == [
        Verdict.CONFIRMED,
        Verdict.INSUFFICIENT,
        Verdict.CONTRADICTED,
        Verdict.INSUFFICIENT,
        Verdict.INSUFFICIENT,
    ]
    assert verdicts[0].evidence_ids == ["E1"]
    assert verdicts[1].evidence_ids == ["E2"]
    assert "严格证实门槛" in verdicts[1].explanation
    assert verdicts[2].evidence_ids == ["E3"]
    assert "http" not in verdicts[2].explanation
    assert "链接已移除" in verdicts[2].explanation
    assert verdicts[3].evidence_ids == ["E4"]
    assert "可靠证据" in verdicts[3].explanation
    assert verdicts[4].evidence_ids == []
    assert "综合判定未提供" in verdicts[4].explanation


def test_synthesis_ignores_duplicate_unknown_and_wrong_claim_entries():
    claims = [_claim(f"C{index}") for index in range(1, 5)]
    sources = [
        _source("E1", "C1", "reuters.com", SourceAuthorityTier.MAJOR_NEWS),
        _source("E2", "C2", "sec.gov", SourceAuthorityTier.PRIMARY_OFFICIAL),
        _source("E3", "C3", "ft.com", SourceAuthorityTier.MAJOR_NEWS),
    ]

    verdicts = verification.synthesize_claim_verdicts(
        claims,
        sources,
        call_json=lambda *args, **kwargs: {
            "verdicts": [
                {
                    "claim_id": "C1",
                    "verdict": "partial",
                    "explanation": "可靠证据只支持部分事实。",
                    "evidence_ids": ["E1", "E1", "E404", "E2"],
                },
                {
                    "claim_id": "C2",
                    "verdict": "confirmed",
                    "explanation": "第一份重复结论。",
                    "evidence_ids": ["E2"],
                },
                {
                    "claim_id": "C2",
                    "verdict": "insufficient",
                    "explanation": "第二份重复结论。",
                    "evidence_ids": [],
                },
                {
                    "claim_id": "C3",
                    "verdict": "certain",
                    "explanation": "未知 verdict 值。",
                    "evidence_ids": ["E3"],
                },
                {
                    "claim_id": "C404",
                    "verdict": "confirmed",
                    "explanation": "未知主张。",
                    "evidence_ids": ["E2"],
                },
                "invalid entry",
            ]
        },
    )

    assert verdicts[0].verdict is Verdict.PARTIAL
    assert verdicts[0].evidence_ids == ["E1"]
    assert [verdict.verdict for verdict in verdicts[1:]] == [
        Verdict.INSUFFICIENT,
        Verdict.INSUFFICIENT,
        Verdict.INSUFFICIENT,
    ]
    assert all(verdict.evidence_ids == [] for verdict in verdicts[1:])
    assert all("综合判定未提供" in verdict.explanation for verdict in verdicts[1:])


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        {"verdicts": "not-a-list"},
        {"verdicts": [], "unexpected": True},
    ],
)
def test_synthesis_still_rejects_structurally_invalid_envelope(payload):
    with pytest.raises(VerdictSynthesisError, match="结构无效"):
        verification.synthesize_claim_verdicts(
            [_claim("C1")],
            [],
            call_json=lambda *args, **kwargs: payload,
        )


def test_partial_search_failure_is_local_and_base_briefing_is_untouched(
    tmp_path,
    monkeypatch,
):
    original = "## 基础简报\n原始内容必须保留。"
    db = _seed_ready_briefing(tmp_path, monkeypatch, briefing_text=original)
    calls = {"extract": 0, "synthesis": 0}

    def fake_call(system, user, model=None):
        if system == verification.EXTRACTION_SYSTEM:
            calls["extract"] += 1
            return {
                "claims": [
                    {
                        "id": "a",
                        "claim": "ACME 发布第二季度财报",
                        "category": "earnings",
                        "entities": ["ACME"],
                        "date_context": "2026 Q2",
                        "search_query": "ACME 2026 Q2 official results",
                    },
                    {
                        "id": "b",
                        "claim": "央行在 8 月降息",
                        "category": "central bank",
                        "entities": ["央行"],
                        "date_context": "2026-08",
                        "search_query": "central bank August 2026 rate decision official",
                    },
                ]
            }
        calls["synthesis"] += 1
        return {
            "verdicts": [
                {
                    "claim_id": "C1",
                    "verdict": "confirmed",
                    "explanation": "SEC 文件支持。",
                    "evidence_ids": ["E1"],
                },
                {
                    "claim_id": "C2",
                    "verdict": "confirmed",
                    "explanation": "模型不应覆盖搜索失败。",
                    "evidence_ids": ["E1"],
                },
            ]
        }

    def fake_search(query, max_results):
        if "central bank" in query:
            raise RuntimeError("search timeout token=super-secret")
        return [SearchResult("SEC filing", "https://sec.gov/filing", "supports claim")]

    result = verification.verify_briefing(
        "yt_blogger",
        DAY,
        db_path=db,
        call_json=fake_call,
        search=fake_search,
    )

    assert result.status is VerificationStatus.COMPLETED_WITH_ERRORS
    assert [verdict.verdict for verdict in result.verdicts] == [
        Verdict.CONFIRMED,
        Verdict.INSUFFICIENT,
    ]
    assert "联网搜索失败" in result.verdicts[1].explanation
    assert result.verdicts[1].evidence_ids == []
    assert calls == {"extract": 1, "synthesis": 1}
    assert "super-secret" not in json.dumps(result.model_dump(mode="json"))
    assert briefing.load_cached_briefing("yt_blogger", DAY, db_path=db) == original


def test_all_search_failures_return_failed_result_without_synthesis(
    tmp_path,
    monkeypatch,
):
    original = "## 基础简报\n不会被覆盖。"
    db = _seed_ready_briefing(tmp_path, monkeypatch, briefing_text=original)
    calls = []

    def fake_call(system, user, model=None):
        calls.append(system)
        if system != verification.EXTRACTION_SYSTEM:
            raise AssertionError("synthesis must not run when every search failed")
        return {
            "claims": [
                {
                    "id": "x",
                    "claim": "ACME 发布第二季度财报",
                    "category": "earnings",
                    "entities": ["ACME"],
                    "date_context": "2026 Q2",
                    "search_query": "ACME Q2 official",
                }
            ]
        }

    result = verification.verify_briefing(
        "yt_blogger",
        DAY,
        db_path=db,
        call_json=fake_call,
        search=lambda *args: (_ for _ in ()).throw(RuntimeError("Tavily unavailable")),
    )

    assert result.status is VerificationStatus.FAILED
    assert result.verdicts == []
    assert calls == [verification.EXTRACTION_SYSTEM]
    assert "全部事实主张" in result.text
    assert briefing.load_cached_briefing("yt_blogger", DAY, db_path=db) == original


def test_structurally_invalid_synthesis_preserves_evidence_as_explicit_failure(
    tmp_path,
    monkeypatch,
):
    db = _seed_ready_briefing(tmp_path, monkeypatch)

    def fake_call(system, user, model=None):
        if system == verification.EXTRACTION_SYSTEM:
            return {
                "claims": [
                    {
                        "id": "x",
                        "claim": "ACME 发布第二季度财报",
                        "category": "earnings",
                        "entities": ["ACME"],
                        "date_context": "2026 Q2",
                        "search_query": "ACME Q2 official",
                    }
                ]
            }
        return {"verdicts": "not-a-list"}

    result = verification.verify_briefing(
        "yt_blogger",
        DAY,
        db_path=db,
        call_json=fake_call,
        search=lambda *args: [
            SearchResult("SEC filing", "https://sec.gov/filing", "evidence")
        ],
    )

    assert result.status is VerificationStatus.FAILED
    assert result.sources and result.verdicts == []
    assert any(issue.stage == "synthesis" for issue in result.errors)
    cached = verification.load_cached_verification("yt_blogger", DAY, db_path=db)
    assert cached is not None and cached.sources == result.sources


def test_rendering_limits_source_details_to_relevant_deduplicated_evidence():
    claims = [_claim("C1"), _claim("C2"), _claim("C3")]
    sources = [
        _source(
            "E1", "C1", "sec.gov", SourceAuthorityTier.PRIMARY_OFFICIAL
        ).model_copy(update={"snippet": "A" * 500}),
        _source(
            "E2", "C2", "reuters.com", SourceAuthorityTier.MAJOR_NEWS
        ).model_copy(update={"snippet": "B" * 500}),
        _source(
            "E3", "C2", "ft.com", SourceAuthorityTier.MAJOR_NEWS
        ).model_copy(update={"snippet": "C" * 500}),
        _source(
            "E4", "C2", "wsj.com", SourceAuthorityTier.MAJOR_NEWS
        ).model_copy(update={"snippet": "D" * 500}),
        _source(
            "E5", "C3", "sec.gov", SourceAuthorityTier.PRIMARY_OFFICIAL
        ).model_copy(
            update={
                "url": "https://sec.gov/article",
                "snippet": "duplicate URL",
            }
        ),
        _source(
            "E6", "C1", "example.com", SourceAuthorityTier.UNKNOWN
        ).model_copy(update={"snippet": "uncited"}),
    ]
    verdicts = [
        verification.ClaimVerdict(
            claim_id="C1",
            verdict=Verdict.CONFIRMED,
            explanation="原始来源支持。",
            evidence_ids=["E1"],
        ),
        verification.ClaimVerdict(
            claim_id="C2",
            verdict=Verdict.INSUFFICIENT,
            explanation="没有达到严格门槛。",
            evidence_ids=[],
        ),
        verification.ClaimVerdict(
            claim_id="C3",
            verdict=Verdict.INSUFFICIENT,
            explanation="引用来源与既有来源重复。",
            evidence_ids=["E5"],
        ),
    ]
    result = _verification_result(VerificationStatus.COMPLETED).model_copy(
        update={"claims": claims, "verdicts": verdicts, "sources": sources}
    )

    markdown = verification.render_verification_markdown(result)
    details = markdown.split("### 搜索证据详情", 1)[1]

    assert "<details>" not in markdown and "</details>" not in markdown
    assert "**E1 " in details
    assert "**E2 " in details and "**E3 " in details
    assert "**E4 " not in details
    assert "**E5 " not in details
    assert "**E6 " not in details
    assert details.count("https://sec.gov/article") == 1
    assert "A" * 300 in details
    assert "A" * 301 not in details
    assert len(markdown) < 5000


def test_cache_is_db_scoped_forceable_and_reports_corruption_or_versions(
    tmp_path,
    monkeypatch,
):
    db_a = _seed_ready_briefing(tmp_path, monkeypatch, db_name="a.db")
    db_b = tmp_path / "b.db"
    with Store(db_b) as store:
        store.add_raw_item(
            RawItem(
                kol_id="yt_blogger",
                source=Source.YOUTUBE,
                url="manual://yt_blogger/b.txt",
                published_at=datetime(2026, 8, 18, tzinfo=timezone.utc),
                text="B transcript",
            )
        )
    briefing._write_cached_briefing("yt_blogger", DAY, db_b, "B briefing")
    calls = {"n": 0}

    def no_claims(*args, **kwargs):
        calls["n"] += 1
        return {"claims": []}

    first_a = verification.verify_briefing(
        "yt_blogger", DAY, db_path=db_a, call_json=no_claims
    )
    first_b = verification.verify_briefing(
        "yt_blogger", DAY, db_path=db_b, call_json=no_claims
    )
    assert first_a.status is first_b.status is VerificationStatus.COMPLETED
    path_a, _ = verification.verification_cache_paths("yt_blogger", DAY, db_a)
    path_b, _ = verification.verification_cache_paths("yt_blogger", DAY, db_b)
    assert path_a.parent != path_b.parent and path_a.exists() and path_b.exists()

    cached = verification.verify_briefing(
        "yt_blogger",
        DAY,
        db_path=db_a,
        call_json=lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("cache must avoid LLM")
        ),
    )
    assert cached.cached is True and calls["n"] == 2
    verification.verify_briefing(
        "yt_blogger", DAY, db_path=db_a, force=True, call_json=no_claims
    )
    assert calls["n"] == 3
    assert briefing.load_cached_briefing("yt_blogger", DAY, db_path=db_a) == (
        "## 基础简报\nACME 发布了财报。"
    )

    path_a.write_text("{broken", encoding="utf-8")
    with pytest.raises(VerificationCacheError, match="损坏"):
        verification.load_cached_verification("yt_blogger", DAY, db_path=db_a)

    payload = json.loads(path_b.read_text(encoding="utf-8"))
    payload["schema_version"] = "old"
    path_b.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(VerificationCacheError, match="schema"):
        verification.load_cached_verification("yt_blogger", DAY, db_path=db_b)

    payload["schema_version"] = verification.SCHEMA_VERSION
    payload["prompt_version"] = "old"
    path_b.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(VerificationCacheError, match="prompt"):
        verification.load_cached_verification("yt_blogger", DAY, db_path=db_b)


def test_verify_requires_existing_base_briefing(tmp_path, monkeypatch):
    db = tmp_path / "empty.db"
    monkeypatch.setattr(config, "BRIEF_CACHE_DIR", tmp_path / "briefings")
    monkeypatch.setattr(config, "VERIFICATION_CACHE_DIR", tmp_path / "verifications")
    with pytest.raises(verification.VerificationPrerequisiteError, match="先运行"):
        verification.verify_briefing("yt_blogger", DAY, db_path=db)


def test_verification_settings_tolerate_malformed_environment(tmp_path):
    settings = config.load_verification_settings(
        {
            "DKOL_VERIFICATION_CACHE_DIR": str(tmp_path / "cache"),
            "DKOL_VERIFICATION_MAX_CLAIMS": "not-an-int",
            "DKOL_VERIFICATION_MAX_RESULTS": "-2",
        }
    )
    assert settings.cache_dir == tmp_path / "cache"
    assert settings.max_claims == 8
    assert settings.max_results == 4


def test_verify_brief_cli_uses_selected_database_and_returns_distinct_status(
    monkeypatch,
    capsys,
):
    seen = {}
    failed = _verification_result(VerificationStatus.FAILED)

    def fake_verify(kol_id, day, db_path=None, force=False):
        seen.update(kol_id=kol_id, day=day, db_path=db_path, force=force)
        return failed

    monkeypatch.setattr(verification, "verify_briefing", fake_verify)
    monkeypatch.setattr(
        verification,
        "verification_cache_paths",
        lambda *args, **kwargs: (Path("cache.json"), Path("cache.md")),
    )

    exit_code = cli.main(
        [
            "verify-brief",
            "--kol",
            "yt_blogger",
            "--date",
            DAY.isoformat(),
            "--db",
            "selected.db",
            "--force",
        ]
    )

    assert exit_code == 1
    assert seen == {
        "kol_id": "yt_blogger",
        "day": DAY,
        "db_path": "selected.db",
        "force": True,
    }
    assert "网络交叉验证" in capsys.readouterr().out


def test_brief_cli_verifies_only_fresh_generation_unless_disabled(monkeypatch):
    fresh = SimpleNamespace(
        text="base briefing",
        cached=False,
        day=DAY,
        video_urls=["video"],
        kol_name="RhinoFinance",
        beliefs=[],
    )
    cached = SimpleNamespace(**{**fresh.__dict__, "cached": True})
    calls = []
    from distillation_kol import briefing as briefing_module

    monkeypatch.setattr(briefing_module, "build_briefing", lambda *args, **kwargs: fresh)
    monkeypatch.setattr(
        verification,
        "verify_briefing",
        lambda *args, **kwargs: calls.append((args, kwargs))
        or _verification_result(VerificationStatus.COMPLETED),
    )
    assert cli.main(["brief", "--kol", "yt_blogger", "--no-save"]) == 0
    assert len(calls) == 1 and calls[0][1]["force"] is True

    calls.clear()
    assert cli.main(
        ["brief", "--kol", "yt_blogger", "--no-save", "--no-verify"]
    ) == 0
    assert calls == []

    monkeypatch.setattr(briefing_module, "build_briefing", lambda *args, **kwargs: cached)
    assert cli.main(["brief", "--kol", "yt_blogger", "--no-save"]) == 0
    assert calls == []


def test_brief_cli_returns_failure_without_losing_fresh_base(monkeypatch, capsys):
    fresh = SimpleNamespace(
        text="persisted base briefing",
        cached=False,
        day=DAY,
        video_urls=["video"],
        kol_name="RhinoFinance",
        beliefs=[],
    )
    from distillation_kol import briefing as briefing_module

    monkeypatch.setattr(briefing_module, "build_briefing", lambda *args, **kwargs: fresh)
    monkeypatch.setattr(
        verification,
        "verify_briefing",
        lambda *args, **kwargs: _verification_result(VerificationStatus.FAILED),
    )

    assert cli.main(["brief", "--kol", "yt_blogger", "--no-save"]) == 1
    output = capsys.readouterr()
    assert "persisted base briefing" in output.out
    assert "基础简报已保存" in output.err
