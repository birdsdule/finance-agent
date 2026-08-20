"""Objective fact verification for persisted daily briefings."""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from collections.abc import Callable, Iterable
from datetime import date, datetime, timezone
from difflib import SequenceMatcher
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from . import config
from .briefing import load_cached_briefing
from .config import load_kols
from .file_lock import advisory_file_lock
from .store import Store

log = logging.getLogger(__name__)

SCHEMA_VERSION = "1"
PROMPT_VERSION = "2026-08-19.1"
MAX_CLAIMS = 8
MAX_RESULTS_PER_CLAIM = 4
MAX_TRANSCRIPT_CHARS = 24000
MAX_BRIEFING_CHARS = 10000
MAX_SNIPPET_CHARS = 700
MAX_TITLE_CHARS = 240
MAX_EXPLANATION_CHARS = 700
MAX_EVIDENCE_IDS = 8
MAX_RENDERED_SNIPPET_CHARS = 300
MAX_INSUFFICIENT_DETAIL_SOURCES = 2


class VerificationStatus(str, Enum):
    COMPLETED = "completed"
    COMPLETED_WITH_ERRORS = "completed_with_errors"
    FAILED = "failed"


class Verdict(str, Enum):
    CONFIRMED = "confirmed"
    PARTIAL = "partial"
    CONTRADICTED = "contradicted"
    INSUFFICIENT = "insufficient"


class SourceAuthorityTier(str, Enum):
    PRIMARY_OFFICIAL = "primary_official"
    OFFICIAL_INSTITUTION = "official_institution"
    MAJOR_NEWS = "major_news"
    EDITORIAL = "editorial"
    UNKNOWN = "unknown"


_TIER_RANK = {
    SourceAuthorityTier.PRIMARY_OFFICIAL: 1,
    SourceAuthorityTier.OFFICIAL_INSTITUTION: 2,
    SourceAuthorityTier.MAJOR_NEWS: 3,
    SourceAuthorityTier.EDITORIAL: 4,
    SourceAuthorityTier.UNKNOWN: 5,
}


class FactualClaim(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, populate_by_name=True)

    id: str = Field(validation_alias=AliasChoices("id", "claim_id"), min_length=1, max_length=40)
    claim: str = Field(min_length=3, max_length=1200)
    category: str = Field(min_length=1, max_length=80)
    entities: list[str] = Field(default_factory=list, max_length=12)
    date_context: str = Field(default="", max_length=160)
    search_query: str = Field(min_length=2, max_length=500)

    @field_validator("entities")
    @classmethod
    def _clean_entities(cls, values: list[str]) -> list[str]:
        return [value.strip()[:120] for value in values if value and value.strip()]


class EvidenceSource(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(min_length=1, max_length=40)
    claim_ids: list[str] = Field(min_length=1)
    title: str = Field(min_length=1, max_length=MAX_TITLE_CHARS)
    url: str = Field(min_length=1, max_length=3000)
    snippet: str = Field(default="", max_length=MAX_SNIPPET_CHARS)
    domain: str = Field(min_length=1, max_length=255)
    authority_tier: SourceAuthorityTier


class ClaimVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    claim_id: str = Field(min_length=1, max_length=40)
    verdict: Verdict
    explanation: str = Field(min_length=1, max_length=MAX_EXPLANATION_CHARS)
    evidence_ids: list[str] = Field(default_factory=list, max_length=MAX_EVIDENCE_IDS)


class VerificationIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    stage: str
    message: str
    claim_id: str | None = None


class VerificationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str
    prompt_version: str
    status: VerificationStatus
    kol_id: str
    kol_name: str
    day: date
    database_identity: str
    database_hash: str
    started_at: datetime
    completed_at: datetime
    claims: list[FactualClaim]
    verdicts: list[ClaimVerdict]
    errors: list[VerificationIssue]
    sources: list[EvidenceSource]
    text: str
    cached: bool = Field(default=False, exclude=True)


class VerificationError(RuntimeError):
    """Base error for a verification operation that cannot be started or loaded."""


class VerificationPrerequisiteError(VerificationError):
    """The persisted base briefing required for verification does not exist."""


class VerificationCacheError(VerificationError):
    """A verification cache exists but is corrupt, stale, or bound incorrectly."""


class ClaimExtractionError(VerificationError):
    """The extraction LLM response was not structurally trustworthy."""


class VerdictSynthesisError(VerificationError):
    """The synthesis LLM response violated evidence or verdict rules."""


class _VerdictEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verdicts: list[Any]


class _VerdictEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    claim_id: str = Field(min_length=1, max_length=40)
    verdict: Verdict
    explanation: str = Field(min_length=1, max_length=MAX_EXPLANATION_CHARS)
    evidence_ids: list[Any] = Field(default_factory=list, max_length=64)


EXTRACTION_SYSTEM = """\
你只提取可被外部来源客观核验的事实或已发生事件。输入包含视频转写和已经完成的基础日报。
最多返回 8 条高价值事实，优先财报数字/公司指引、宏观数据/利率、政策监管、诉讼并购融资
信用事件、公司公告/产品/资本开支。

必须排除：看多看空、预测或主观判断、估值、目标价、支撑/压力/技术点位、操作建议、含糊转写，
以及把年份、日期或百分比误当成价格的内容。事实与观点混合时只保留可核验的事实部分。
合并实质等价的重复主张。

只返回 JSON：
{"claims":[{"id":"C1","claim":"...","category":"...","entities":["..."],
"date_context":"...","search_query":"..."}]}
每条 search_query 必须是独立、定向的一次搜索，包含实体、关键数字/事件和相关日期/报告期；
适用时加入 official、SEC 或 press release。不要返回任何额外字段或解释。"""


SYNTHESIS_SYSTEM = """\
你核验一组客观事实主张。只能使用输入中给出的证据编号，不得生成 URL、来源或不存在的编号。
每条主张必须恰好输出一个结论：
- confirmed：一个原始权威来源直接支持核心事实，或两个相互独立的可靠来源一致支持；
- partial：核心事件成立，但数字、日期、范围或口径不同；
- contradicted：可靠来源直接否定核心事实；
- insufficient：只有低质量来源、来源无法统一、搜索失败或没有证据。
搜索失败的主张必须 insufficient。不要评价看多/看空、目标价、支撑压力或投资建议。

只返回 JSON：
{"verdicts":[{"claim_id":"C1","verdict":"confirmed|partial|contradicted|insufficient",
"explanation":"简洁说明证据如何支持结论","evidence_ids":["E1"]}]}
不得返回 URL 或额外字段。"""


_EXCLUDED_CATEGORY_TERMS = {
    "opinion",
    "prediction",
    "forecast",
    "valuation",
    "technical",
    "price target",
    "support",
    "resistance",
    "advice",
    "观点",
    "预测",
    "估值",
    "技术",
    "目标价",
    "支撑",
    "压力",
    "操作建议",
}
_EXCLUDED_CLAIM_PATTERNS = (
    r"看多|看空|目标价|支撑(?:位|区间)?|压力(?:位|区间)?|阻力位|建仓|加仓|减仓|止损|买入|卖出",
    r"\b(?:bullish|bearish|price target|support|resistance|buy|sell|stop loss)\b",
)
_AMBIGUOUS_PATTERNS = (
    r"听不清|无法确认|转写不清|疑似|可能是(?:\d|[A-Za-z])",
    r"\b(?:inaudible|unclear transcript|possibly said)\b",
)

_PRIMARY_DOMAINS = {
    "sec.gov",
    "federalreserve.gov",
    "atlantafed.org",
    "bostonfed.org",
    "chicagofed.org",
    "clevelandfed.org",
    "dallasfed.org",
    "kansascityfed.org",
    "minneapolisfed.org",
    "newyorkfed.org",
    "philadelphiafed.org",
    "richmondfed.org",
    "stlouisfed.org",
    "frbsf.org",
    "ecb.europa.eu",
    "bankofengland.co.uk",
    "pbc.gov.cn",
    "stats.gov.cn",
    "bls.gov",
    "bea.gov",
    "census.gov",
    "imf.org",
    "worldbank.org",
}
_INSTITUTION_DOMAINS = {
    "nyse.com",
    "nasdaq.com",
    "hkex.com.hk",
    "hkexnews.hk",
    "finra.org",
    "fca.org.uk",
    "esma.europa.eu",
    "supremecourt.gov",
    "courtlistener.com",
}
_MAJOR_NEWS_DOMAINS = {
    "reuters.com",
    "bloomberg.com",
    "apnews.com",
    "ft.com",
    "wsj.com",
}
_EDITORIAL_DOMAINS = {
    "cnbc.com",
    "marketwatch.com",
    "barrons.com",
    "economist.com",
    "forbes.com",
    "nikkei.com",
    "scmp.com",
    "theguardian.com",
}
_AGGREGATOR_DOMAINS = {
    "finance.yahoo.com",
    "news.google.com",
    "msn.com",
    "seekingalpha.com",
    "fool.com",
}
_SENSITIVE_QUERY_KEY = re.compile(
    r"(?:api[_-]?key|access[_-]?token|token|auth|authorization|signature|sig|"
    r"x-amz-(?:credential|signature|security-token))",
    re.IGNORECASE,
)
_SENSITIVE_TEXT = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|token|auth|authorization|signature|sig)"
    r"=([^&\s]+)"
)
_URL_IN_TEXT = re.compile(
    r"(?:(?:https?://)|(?:www\.))[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+",
    re.IGNORECASE,
)

_SYNTHESIS_COVERAGE_EXPLANATION = (
    "综合判定未提供唯一且结构有效的结论，已按证据不足处理。"
)
_SEARCH_FAILED_EXPLANATION = "该主张的联网搜索失败，已按证据不足处理。"
_CONFIRMATION_THRESHOLD_EXPLANATION = (
    "现有可靠证据未达到一个原始来源或两个独立来源的严格证实门槛。"
)
_RELIABLE_EVIDENCE_EXPLANATION = (
    "引用的可靠证据不足以支持部分一致或存在冲突，已按证据不足处理。"
)


def _compact_text(value: object, maximum: int) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:maximum]


def _safe_error_message(exc: BaseException) -> str:
    message = _compact_text(exc, 500)
    key = config.TAVILY_API_KEY
    if key:
        message = message.replace(key, "REDACTED")
    return _SENSITIVE_TEXT.sub(r"\1=REDACTED", message)


def _redact_explanation_urls(value: str) -> str:
    redacted = _URL_IN_TEXT.sub("链接已移除", value)
    return _compact_text(redacted, MAX_EXPLANATION_CHARS) or "综合判定解释无有效文本。"


def _strip_json_fence(raw: str) -> str:
    text = raw.strip()
    if not text.startswith("```"):
        return text
    text = text[3:]
    if text.lstrip().lower().startswith("json"):
        text = text.lstrip()[4:]
    text = text.lstrip("\r\n")
    if text.rstrip().endswith("```"):
        text = text.rstrip()[:-3]
    return text.strip()


def _decode_json(raw: str | dict[str, Any] | list[Any], stage: str) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(_strip_json_fence(raw))
    except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as exc:
        raise VerificationError(f"{stage}返回的 JSON 无法解析") from exc


def _claim_is_objective(claim: FactualClaim) -> bool:
    category = claim.category.casefold()
    if any(term in category for term in _EXCLUDED_CATEGORY_TERMS):
        return False
    text = claim.claim.casefold()
    return not any(
        re.search(pattern, text, flags=re.IGNORECASE)
        for pattern in (*_EXCLUDED_CLAIM_PATTERNS, *_AMBIGUOUS_PATTERNS)
    )


def _normalized_claim(value: str) -> str:
    return re.sub(r"[\W_]+", "", value.casefold(), flags=re.UNICODE)


def _numeric_tokens(value: str) -> tuple[str, ...]:
    return tuple(re.findall(r"\d+(?:\.\d+)?%?", value))


def _materially_equivalent(left: FactualClaim, right: FactualClaim) -> bool:
    a = _normalized_claim(left.claim)
    b = _normalized_claim(right.claim)
    if not a or not b:
        return False
    if a == b or (min(len(a), len(b)) >= 12 and (a in b or b in a)):
        return True
    if _normalized_claim(left.search_query) == _normalized_claim(right.search_query):
        return True
    same_numbers = _numeric_tokens(left.claim) == _numeric_tokens(right.claim)
    same_entities = {
        _normalized_claim(entity) for entity in left.entities
    } == {
        _normalized_claim(entity) for entity in right.entities
    }
    return (
        same_numbers
        and same_entities
        and SequenceMatcher(None, a, b).ratio() >= 0.82
    )


def extract_factual_claims(
    transcript: str,
    briefing_text: str,
    *,
    call_json: Callable[..., Any] | None = None,
    max_claims: int = MAX_CLAIMS,
) -> list[FactualClaim]:
    """Extract, validate, exclude, deduplicate, and cap objective claims."""
    if call_json is None:
        from .llm import call_json

    limit = min(max(max_claims, 1), MAX_CLAIMS)
    user = (
        f"视频转写：\n---\n{transcript[:MAX_TRANSCRIPT_CHARS]}\n---\n\n"
        f"基础日报：\n---\n{briefing_text[:MAX_BRIEFING_CHARS]}\n---"
    )
    raw = call_json(EXTRACTION_SYSTEM, user, model=config.RESEARCH_MODEL)
    try:
        data = _decode_json(raw, "事实提取")
    except VerificationError as exc:
        raise ClaimExtractionError(str(exc)) from exc
    if not isinstance(data, dict) or not isinstance(data.get("claims"), list):
        raise ClaimExtractionError("事实提取返回必须包含 claims 数组")

    valid: list[FactualClaim] = []
    validation_failures = 0
    for item in data["claims"]:
        try:
            claim = FactualClaim.model_validate(item)
        except ValidationError:
            validation_failures += 1
            continue
        if not _claim_is_objective(claim):
            continue
        if any(_materially_equivalent(claim, previous) for previous in valid):
            continue
        valid.append(claim.model_copy(update={"id": f"C{len(valid) + 1}"}))
        if len(valid) >= limit:
            break
    if data["claims"] and not valid and validation_failures == len(data["claims"]):
        raise ClaimExtractionError("事实提取未返回任何结构有效的主张")
    return valid


def sanitize_url(value: str) -> str | None:
    """Return a fragment-free HTTP(S) URL with sensitive query values redacted."""
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except (AttributeError, TypeError, ValueError):
        return None
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip(".").lower()
    if scheme not in {"http", "https"} or not host:
        return None
    if ":" in host:
        netloc = f"[{host}]"
    else:
        netloc = host
    if port is not None:
        netloc = f"{netloc}:{port}"
    safe_query = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        safe_query.append(
            (key, "REDACTED" if _SENSITIVE_QUERY_KEY.search(key) else value)
        )
    path = quote(parsed.path or "/", safe="/:@!$&'()*+,;=-._~%")
    return urlunsplit((scheme, netloc, path, urlencode(safe_query, doseq=True), ""))


def _domain_matches(domain: str, candidates: Iterable[str]) -> bool:
    return any(domain == candidate or domain.endswith(f".{candidate}") for candidate in candidates)


def source_authority_tier(domain: str) -> SourceAuthorityTier:
    """Classify a source deterministically; the LLM never assigns authority."""
    host = domain.strip(".").lower()
    if not host or _domain_matches(host, _AGGREGATOR_DOMAINS):
        return SourceAuthorityTier.UNKNOWN
    first_label = host.split(".", 1)[0]
    if (
        _domain_matches(host, _PRIMARY_DOMAINS)
        or re.search(r"(?:^|\.)gov(?:\.[a-z]{2})?$", host)
        or first_label
        in {
            "ir",
            "investor",
            "investors",
            "newsroom",
            "corporate",
        }
    ):
        return SourceAuthorityTier.PRIMARY_OFFICIAL
    if _domain_matches(host, _INSTITUTION_DOMAINS):
        return SourceAuthorityTier.OFFICIAL_INSTITUTION
    if _domain_matches(host, _MAJOR_NEWS_DOMAINS):
        return SourceAuthorityTier.MAJOR_NEWS
    if _domain_matches(host, _EDITORIAL_DOMAINS):
        return SourceAuthorityTier.EDITORIAL
    return SourceAuthorityTier.UNKNOWN


def _result_value(result: object, name: str, fallback: str = "") -> str:
    if isinstance(result, dict):
        return str(result.get(name, fallback) or fallback)
    return str(getattr(result, name, fallback) or fallback)


def search_claim_evidence(
    claims: list[FactualClaim],
    *,
    search: Callable[..., Any] | None = None,
    max_results: int = MAX_RESULTS_PER_CLAIM,
) -> tuple[list[EvidenceSource], list[VerificationIssue]]:
    """Execute exactly one bounded search per claim and isolate each failure."""
    if search is None:
        from .research.search import tavily_search as search

    limit = min(max(max_results, 1), MAX_RESULTS_PER_CLAIM)
    sources: list[EvidenceSource] = []
    by_url: dict[str, int] = {}
    errors: list[VerificationIssue] = []
    for claim in claims:
        try:
            raw_results = list(search(claim.search_query, limit) or [])
        except Exception as exc:  # noqa: BLE001 - a single claim must not abort the batch
            message = _safe_error_message(exc)
            log.warning("verification search failed for %s: %s", claim.id, message)
            errors.append(VerificationIssue(stage="search", claim_id=claim.id, message=message))
            continue

        candidates: list[
            tuple[int, str, str, str, SourceAuthorityTier, str]
        ] = []
        seen_for_claim: set[str] = set()
        for result in raw_results:
            safe_url = sanitize_url(_result_value(result, "url"))
            if safe_url is None or safe_url in seen_for_claim:
                continue
            seen_for_claim.add(safe_url)
            domain = (urlsplit(safe_url).hostname or "").lower()
            tier = source_authority_tier(domain)
            title = _compact_text(_result_value(result, "title", safe_url), MAX_TITLE_CHARS)
            snippet = _compact_text(
                _result_value(result, "content", _result_value(result, "snippet")),
                MAX_SNIPPET_CHARS,
            )
            candidates.append((_TIER_RANK[tier], domain, title, snippet, tier, safe_url))

        candidates.sort(key=lambda item: (item[0], item[1], item[2].casefold(), item[5]))
        for _, domain, title, snippet, tier, safe_url in candidates[:limit]:
            existing_index = by_url.get(safe_url)
            if existing_index is not None:
                existing = sources[existing_index]
                if claim.id not in existing.claim_ids:
                    sources[existing_index] = existing.model_copy(
                        update={"claim_ids": [*existing.claim_ids, claim.id]}
                    )
                continue
            source = EvidenceSource(
                id=f"E{len(sources) + 1}",
                claim_ids=[claim.id],
                title=title or domain,
                url=safe_url,
                snippet=snippet,
                domain=domain,
                authority_tier=tier,
            )
            by_url[safe_url] = len(sources)
            sources.append(source)
    return sources, errors


def _publication_domain(source: EvidenceSource) -> str:
    for candidates in (
        _PRIMARY_DOMAINS,
        _INSTITUTION_DOMAINS,
        _MAJOR_NEWS_DOMAINS,
        _EDITORIAL_DOMAINS,
        _AGGREGATOR_DOMAINS,
    ):
        for candidate in candidates:
            if source.domain == candidate or source.domain.endswith(f".{candidate}"):
                return candidate
    return source.domain


def has_sufficient_confirmation(sources: Iterable[EvidenceSource]) -> bool:
    cited = list(sources)
    if any(
        source.authority_tier
        in {SourceAuthorityTier.PRIMARY_OFFICIAL, SourceAuthorityTier.OFFICIAL_INSTITUTION}
        for source in cited
    ):
        return True
    reliable_domains = {
        _publication_domain(source)
        for source in cited
        if source.authority_tier is not SourceAuthorityTier.UNKNOWN
    }
    return len(reliable_domains) >= 2


def _synthesis_payload(
    claims: list[FactualClaim],
    sources: list[EvidenceSource],
    search_errors: list[VerificationIssue],
) -> str:
    payload = {
        "claims": [claim.model_dump(mode="json") for claim in claims],
        "evidence": [source.model_dump(mode="json") for source in sources],
        "search_errors": [
            issue.model_dump(mode="json")
            for issue in search_errors
            if issue.stage == "search"
        ],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def synthesize_claim_verdicts(
    claims: list[FactualClaim],
    sources: list[EvidenceSource],
    *,
    search_errors: list[VerificationIssue] | None = None,
    call_json: Callable[..., Any] | None = None,
) -> list[ClaimVerdict]:
    """Run one structured synthesis call and enforce evidence-reference rules."""
    if call_json is None:
        from .llm import call_json

    errors = search_errors or []
    raw = call_json(
        SYNTHESIS_SYSTEM,
        _synthesis_payload(claims, sources, errors),
        model=config.RESEARCH_MODEL,
    )
    try:
        data = _decode_json(raw, "综合判定")
        envelope = _VerdictEnvelope.model_validate(data)
    except (VerificationError, ValidationError) as exc:
        raise VerdictSynthesisError("综合判定返回的结构无效") from exc

    source_by_id = {source.id: source for source in sources}
    failed_claims = {
        issue.claim_id
        for issue in errors
        if issue.stage == "search" and issue.claim_id is not None
    }
    entries_by_claim: dict[str, list[Any]] = {claim.id: [] for claim in claims}
    for raw_entry in envelope.verdicts:
        if not isinstance(raw_entry, dict):
            continue
        raw_claim_id = raw_entry.get("claim_id")
        if not isinstance(raw_claim_id, str):
            continue
        claim_id = raw_claim_id.strip()
        if claim_id in entries_by_claim:
            entries_by_claim[claim_id].append(raw_entry)

    verdicts: list[ClaimVerdict] = []
    for claim in claims:
        raw_entries = entries_by_claim[claim.id]
        entry: _VerdictEntry | None = None
        if len(raw_entries) == 1:
            try:
                entry = _VerdictEntry.model_validate(raw_entries[0])
            except ValidationError:
                entry = None

        if entry is None:
            explanation = (
                _SEARCH_FAILED_EXPLANATION
                if claim.id in failed_claims
                else _SYNTHESIS_COVERAGE_EXPLANATION
            )
            verdicts.append(
                ClaimVerdict(
                    claim_id=claim.id,
                    verdict=Verdict.INSUFFICIENT,
                    explanation=explanation,
                    evidence_ids=[],
                )
            )
            continue

        evidence_ids: list[str] = []
        cited: list[EvidenceSource] = []
        seen_evidence_ids: set[str] = set()
        for raw_evidence_id in entry.evidence_ids:
            if not isinstance(raw_evidence_id, str):
                continue
            evidence_id = raw_evidence_id.strip()
            if not evidence_id or evidence_id in seen_evidence_ids:
                continue
            seen_evidence_ids.add(evidence_id)
            source = source_by_id.get(evidence_id)
            if source is None or claim.id not in source.claim_ids:
                continue
            evidence_ids.append(evidence_id)
            cited.append(source)
            if len(evidence_ids) >= MAX_EVIDENCE_IDS:
                break

        verdict = entry.verdict
        explanation = _redact_explanation_urls(entry.explanation)
        if claim.id in failed_claims:
            verdict = Verdict.INSUFFICIENT
            explanation = _SEARCH_FAILED_EXPLANATION
        elif verdict is Verdict.CONFIRMED and not has_sufficient_confirmation(cited):
            verdict = Verdict.INSUFFICIENT
            explanation = _CONFIRMATION_THRESHOLD_EXPLANATION
        elif verdict in {Verdict.PARTIAL, Verdict.CONTRADICTED} and (
            not cited
            or all(
                source.authority_tier is SourceAuthorityTier.UNKNOWN
                for source in cited
            )
        ):
            verdict = Verdict.INSUFFICIENT
            explanation = _RELIABLE_EVIDENCE_EXPLANATION

        verdicts.append(
            ClaimVerdict(
                claim_id=claim.id,
                verdict=verdict,
                explanation=explanation,
                evidence_ids=evidence_ids,
            )
        )
    return verdicts


def verification_cache_paths(
    kol_id: str,
    day: date,
    db_path: str | Path | None = None,
    *,
    cache_dir: str | Path | None = None,
) -> tuple[Path, Path]:
    root = Path(cache_dir) if cache_dir is not None else config.load_verification_settings().cache_dir
    safe_kol = re.sub(r"[^A-Za-z0-9_.-]+", "_", kol_id).strip("._") or "kol"
    directory = root / config.db_path_hash(db_path)
    stem = f"{safe_kol}_{day.isoformat()}"
    return directory / f"{stem}.json", directory / f"{stem}.md"


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _write_cached_verification(
    result: VerificationResult,
    db_path: str | Path | None,
    *,
    cache_dir: str | Path | None = None,
) -> tuple[Path, Path]:
    json_path, markdown_path = verification_cache_paths(
        result.kol_id,
        result.day,
        db_path,
        cache_dir=cache_dir,
    )
    lock_path = json_path.with_suffix(".lock")
    payload = json.dumps(
        result.model_dump(mode="json"),
        ensure_ascii=False,
        indent=2,
    )
    with advisory_file_lock(lock_path, "等待交叉验证缓存锁超时"):
        _atomic_write(json_path, payload)
        _atomic_write(markdown_path, result.text)
    return json_path, markdown_path


def load_cached_verification(
    kol_id: str,
    day: date,
    db_path: str | Path | None = None,
    *,
    cache_dir: str | Path | None = None,
) -> VerificationResult | None:
    """Load a DB-scoped verification cache without invoking search or an LLM."""
    json_path, _ = verification_cache_paths(
        kol_id,
        day,
        db_path,
        cache_dir=cache_dir,
    )
    if not json_path.exists():
        return None
    try:
        raw = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise VerificationCacheError(f"交叉验证缓存损坏：{json_path}") from exc
    if not isinstance(raw, dict):
        raise VerificationCacheError(f"交叉验证缓存格式无效：{json_path}")
    if raw.get("schema_version") != SCHEMA_VERSION:
        raise VerificationCacheError(
            f"交叉验证缓存 schema 版本不兼容：{raw.get('schema_version')!r}"
        )
    if raw.get("prompt_version") != PROMPT_VERSION:
        raise VerificationCacheError(
            f"交叉验证缓存 prompt 版本不兼容：{raw.get('prompt_version')!r}"
        )
    try:
        result = VerificationResult.model_validate(raw)
    except ValidationError as exc:
        raise VerificationCacheError(f"交叉验证缓存内容无效：{json_path}") from exc
    expected_identity = config.db_path_identity(db_path)
    if (
        result.kol_id != kol_id
        or result.day != day
        or result.database_identity != expected_identity
        or result.database_hash != config.db_path_hash(db_path)
    ):
        raise VerificationCacheError("交叉验证缓存与请求的 KOL、日期或数据库不匹配")
    return result.model_copy(update={"cached": True})


def _escape_table(value: str, maximum: int = 1500) -> str:
    return _compact_text(value, maximum).replace("\\", "\\\\").replace("|", "\\|")


def _escape_link_label(value: str) -> str:
    return _compact_text(value, 300).replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


_VERDICT_LABEL = {
    Verdict.CONFIRMED: "✅ 已证实",
    Verdict.PARTIAL: "🟡 部分一致",
    Verdict.CONTRADICTED: "❌ 存在冲突",
    Verdict.INSUFFICIENT: "⚪ 证据不足",
}


def _rendered_detail_sources(result: VerificationResult) -> list[EvidenceSource]:
    source_by_id = {source.id: source for source in result.sources}
    verdict_by_claim = {verdict.claim_id: verdict for verdict in result.verdicts}
    selected: list[EvidenceSource] = []
    selected_urls: set[str] = set()

    def add_source(source: EvidenceSource) -> None:
        if source.url in selected_urls:
            return
        selected_urls.add(source.url)
        selected.append(source)

    for claim in result.claims:
        verdict = verdict_by_claim.get(claim.id)
        if verdict is None:
            continue
        for evidence_id in verdict.evidence_ids:
            source = source_by_id.get(evidence_id)
            if source is not None:
                add_source(source)

    for claim in result.claims:
        verdict = verdict_by_claim.get(claim.id)
        if verdict is not None and verdict.verdict is not Verdict.INSUFFICIENT:
            continue
        cited_urls = {
            source_by_id[evidence_id].url
            for evidence_id in (verdict.evidence_ids if verdict is not None else [])
            if evidence_id in source_by_id
        }
        candidates = sorted(
            (
                source
                for source in result.sources
                if claim.id in source.claim_ids and source.url not in cited_urls
            ),
            key=lambda source: (
                _TIER_RANK[source.authority_tier],
                source.domain,
                source.id,
            ),
        )
        for source in candidates:
            cited_urls.add(source.url)
            add_source(source)
            if len(cited_urls) >= MAX_INSUFFICIENT_DETAIL_SOURCES:
                break
    return selected


def render_verification_markdown(result: VerificationResult) -> str:
    """Render safe Markdown for CLI, cache, and dashboard display."""
    source_by_id = {source.id: source for source in result.sources}
    verdict_by_claim = {verdict.claim_id: verdict for verdict in result.verdicts}
    lines = [
        "## 🔎 网络交叉验证",
        "",
        "| 视频主张 | 结论 | 核验摘要 | 来源 |",
        "|---|---|---|---|",
    ]
    for claim in result.claims:
        verdict = verdict_by_claim.get(claim.id)
        if verdict is None:
            label = _VERDICT_LABEL[Verdict.INSUFFICIENT]
            explanation = "核验综合未完成；请查看错误并重新核验。"
            evidence_ids: list[str] = []
        else:
            label = _VERDICT_LABEL[verdict.verdict]
            explanation = verdict.explanation
            evidence_ids = verdict.evidence_ids
        links = []
        for evidence_id in evidence_ids:
            source = source_by_id.get(evidence_id)
            if source is None:
                continue
            links.append(
                f"[{_escape_link_label(source.title)}]({source.url})"
            )
        lines.append(
            f"| {_escape_table(claim.claim, 500)} | {label} | "
            f"{_escape_table(explanation, 500)} | {' · '.join(links) or '—'} |"
        )
    if not result.claims:
        lines.append("| 本期未提取到适合联网核验的客观事实 | ⚪ 证据不足 | 未核验观点、预测或技术点位。 | — |")

    if result.errors:
        lines.extend(["", "### 核验错误"])
        for issue in result.errors:
            prefix = f"{issue.claim_id} · " if issue.claim_id else ""
            lines.append(f"- {prefix}{_escape_table(issue.message)}")

    detail_sources = _rendered_detail_sources(result)
    if detail_sources:
        # Keep cached/CLI output as pure Markdown. Streamlit does not render raw
        # <details> consistently and can expose a stray closing tag on the page.
        lines.extend(["", "### 搜索证据详情", ""])
        for source in detail_sources:
            lines.append(
                f"- **{source.id} · {source.authority_tier.value} · {source.domain}** "
                f"[{_escape_link_label(source.title)}]({source.url})"
                + (
                    f" — {_escape_table(source.snippet, MAX_RENDERED_SNIPPET_CHARS)}"
                    if source.snippet
                    else ""
                )
            )
    return "\n".join(lines).strip()


def _base_result(
    *,
    status: VerificationStatus,
    kol_id: str,
    kol_name: str,
    day: date,
    db_path: str | Path,
    started_at: datetime,
    claims: list[FactualClaim],
    verdicts: list[ClaimVerdict],
    errors: list[VerificationIssue],
    sources: list[EvidenceSource],
) -> VerificationResult:
    result = VerificationResult(
        schema_version=SCHEMA_VERSION,
        prompt_version=PROMPT_VERSION,
        status=status,
        kol_id=kol_id,
        kol_name=kol_name,
        day=day,
        database_identity=config.db_path_identity(db_path),
        database_hash=config.db_path_hash(db_path),
        started_at=started_at,
        completed_at=datetime.now(timezone.utc),
        claims=claims,
        verdicts=verdicts,
        errors=errors,
        sources=sources,
        text="",
    )
    return result.model_copy(update={"text": render_verification_markdown(result)})


def verify_briefing(
    kol_id: str,
    day: date,
    db_path: str | Path | None = None,
    force: bool = False,
    *,
    call_json: Callable[..., Any] | None = None,
    search: Callable[..., Any] | None = None,
) -> VerificationResult:
    """Verify a persisted base briefing without ever regenerating that briefing."""
    resolved_db_path = config.resolve_db_path(db_path)
    settings = config.load_verification_settings()
    briefing_text = load_cached_briefing(kol_id, day, db_path=resolved_db_path)
    if briefing_text is None:
        raise VerificationPrerequisiteError(
            f"{day.isoformat()} 尚无基础简报；请先运行 "
            f"`dkol brief --kol {kol_id} --date {day.isoformat()} --no-verify` 生成简报。"
        )
    if not force:
        cached = load_cached_verification(
            kol_id,
            day,
            resolved_db_path,
            cache_dir=settings.cache_dir,
        )
        if cached is not None:
            return cached

    cfg = load_kols()[kol_id]
    with Store(resolved_db_path) as store:
        rows = store.conn.execute(
            "SELECT text FROM raw_items WHERE kol_id=? "
            "AND substr(published_at,1,10)=? ORDER BY url",
            (kol_id, day.isoformat()),
        ).fetchall()
    if not rows:
        raise VerificationPrerequisiteError(
            f"{day.isoformat()} 没有可供核验的视频转写。"
        )
    transcript = "\n\n".join(str(row["text"] or "") for row in rows)
    started_at = datetime.now(timezone.utc)
    claims: list[FactualClaim] = []
    sources: list[EvidenceSource] = []
    verdicts: list[ClaimVerdict] = []
    errors: list[VerificationIssue] = []

    try:
        claims = extract_factual_claims(
            transcript,
            briefing_text,
            call_json=call_json,
            max_claims=settings.max_claims,
        )
    except Exception as exc:  # noqa: BLE001 - persist an explicit local failure
        errors.append(
            VerificationIssue(stage="extract", message=_safe_error_message(exc))
        )
        result = _base_result(
            status=VerificationStatus.FAILED,
            kol_id=kol_id,
            kol_name=cfg.name,
            day=day,
            db_path=resolved_db_path,
            started_at=started_at,
            claims=claims,
            verdicts=verdicts,
            errors=errors,
            sources=sources,
        )
        _write_cached_verification(
            result,
            resolved_db_path,
            cache_dir=settings.cache_dir,
        )
        return result

    if claims:
        sources, search_errors = search_claim_evidence(
            claims,
            search=search,
            max_results=settings.max_results,
        )
        errors.extend(search_errors)
        failed_search_claims = {
            issue.claim_id for issue in search_errors if issue.claim_id
        }
        if len(failed_search_claims) == len(claims) and not sources:
            errors.append(
                VerificationIssue(
                    stage="search",
                    message="全部事实主张的联网搜索均失败；基础简报已保留，可稍后重新核验。",
                )
            )
        else:
            try:
                verdicts = synthesize_claim_verdicts(
                    claims,
                    sources,
                    search_errors=search_errors,
                    call_json=call_json,
                )
            except Exception as exc:  # noqa: BLE001 - preserve gathered evidence
                errors.append(
                    VerificationIssue(stage="synthesis", message=_safe_error_message(exc))
                )

    if not claims and not errors:
        status = VerificationStatus.COMPLETED
    elif not verdicts:
        status = VerificationStatus.FAILED
    elif errors:
        status = VerificationStatus.COMPLETED_WITH_ERRORS
    else:
        status = VerificationStatus.COMPLETED
    result = _base_result(
        status=status,
        kol_id=kol_id,
        kol_name=cfg.name,
        day=day,
        db_path=resolved_db_path,
        started_at=started_at,
        claims=claims,
        verdicts=verdicts,
        errors=errors,
        sources=sources,
    )
    _write_cached_verification(
        result,
        resolved_db_path,
        cache_dir=settings.cache_dir,
    )
    return result
