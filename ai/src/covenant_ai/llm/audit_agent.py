"""Two-tier Pitchbook narrative verification (per-claim deterministic gates + fast semantic audit)."""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from covenant_ai.domain.models import AuditVerdict
from covenant_ai.llm.client import LLMClient, require_local_client, require_synthetic_eval_client
from covenant_ai.llm.fact_pack import FACT_PATTERN, RISK_TOPIC_TO_CODE, LockedFactPack
from covenant_ai.llm.narrative_agent import parse_section_templates
from covenant_ai.llm.prompts import AUDIT_SYSTEM_PROMPT, build_audit_user_prompt
from covenant_ai.llm.schemas import AuditFinding, SemanticAuditResponse

if TYPE_CHECKING:
    from covenant_ai.graph.state import ValuationState

_LEXICONS_PATH = Path(__file__).resolve().with_name("lexicons.json")


@lru_cache(maxsize=1)
def load_audit_lexicons() -> dict[str, Any]:
    """Load data-driven allowlists and banned claim lexicons cleanly from lexicons.json."""
    return json.loads(_LEXICONS_PATH.read_text(encoding="utf-8"))


_LEX = load_audit_lexicons()

ALLOWED_TECHNICAL_NUMERIC_TOKENS = re.compile(
    r"(?:\[(?:R|I|L)\d{2}\]|\b(?:" + "|".join(_LEX["technical_numeric_allowlist"]) + r")\b)",
    re.IGNORECASE,
)
ALLOWED_LIST_INDEX_PREFIX = re.compile(r"^###\s*0\.", re.MULTILINE)
UNCLOSED_BRACE_PATTERN = re.compile(r"\{\{|\}\}")
STRAY_NUMBER_PATTERN = re.compile(
    r"(?:\$\s*[\d,.]+(?:\s*[kKmMbB])?|\b\d+(?:\.\d+)?\s*x\b|\b\d+(?:\.\d+)?\s*%|\b\d[\d,.]*(?:\.\d+)?\b)"
)
_NUMBER_WORD_PATTERN = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in _LEX["number_words"]) + r")\b",
    re.IGNORECASE,
)
_BANNED_CERTAINTY_PATTERN = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in _LEX["banned_certainty"]) + r")\b",
    re.IGNORECASE,
)
_BANNED_ADVISORY_PATTERN = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in _LEX["banned_advisory"]) + r")\b",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\[{])")

FORBIDDEN_CLAIM_PATTERNS: tuple[tuple[str, str], ...] = (
    *((item["pattern"], item["message"]) for item in _LEX["banned_discount_patterns"]),
    (
        r"\b(?:" + "|".join(re.escape(w) for w in _LEX["banned_advisory"]) + r")\b",
        "Improperly issues a buy/sell or M&A advisory recommendation.",
    ),
)


def _split_claims(section_body: str) -> list[str]:
    """Split a formatted section body into discrete verifiable claim strings."""
    cleaned = section_body.strip()
    if not cleaned:
        return []
    parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(cleaned) if p.strip()]
    return parts or [cleaned]


def _iter_section_claims(raw_template: str) -> list[tuple[str | None, int | None, str]]:
    """Return (section_id, claim_index, claim_text) tuples across canonical or flat templates."""
    parsed = parse_section_templates(raw_template)
    if parsed:
        items: list[tuple[str | None, int | None, str]] = []
        for sec_id, body in parsed.items():
            for idx, claim in enumerate(_split_claims(body), start=1):
                items.append((sec_id, idx, claim))
        return items
    return [(None, None, raw_template)]


def _suggest_fact_keys_for_tokens(tokens: list[str], claim: str, fact_pack: LockedFactPack) -> list[str]:
    """Suggest candidate {{fact:...}} tokens matching the stray token shapes or claim topic."""
    keys = list(fact_pack.facts.keys())
    suggestions: list[str] = []
    lower_claim = claim.lower()

    if any(re.fullmatch(r"20\d{2}|0?[1-9]|1[0-2]|[12]\d|3[01]", t) for t in tokens) and "target_period_label" in keys:
        suggestions.append("{{fact:target_period_label}}")
    if any(t.startswith("$") for t in tokens):
        if any(w in lower_claim for w in ("equity", "debt", "cash")):
            suggestions.extend(f"{{{{fact:{k}}}}}" for k in keys if "equity" in k or "debt" in k or "cash" in k)
        else:
            suggestions.extend(f"{{{{fact:{k}}}}}" for k in keys if "ev_" in k or "ebitda" in k)
    if any(t.lower().endswith("x") for t in tokens):
        suggestions.extend(f"{{{{fact:{k}}}}}" for k in keys if k.startswith(("ev_ebitda_", "ev_sales_", "sensitivity_")))
    if any(t.endswith("%") for t in tokens):
        suggestions.extend(f"{{{{fact:{k}}}}}" for k in keys if k.endswith("_pct"))
    if any(w in lower_claim for w in ("peer", "cohort", "comparable")) and "valid_peer_count" in keys:
        suggestions.append("{{fact:valid_peer_count}}")

    return list(dict.fromkeys(suggestions))[:5]


def _check_claim_stray_numbers(
    raw_template: str,
    fact_pack: LockedFactPack | None = None,
) -> list[AuditFinding]:
    """Ensure zero raw numbers, dates, or banned number-words appear outside {{fact:...}} tokens."""
    findings: list[AuditFinding] = []
    for sec_id, claim_idx, text in _iter_section_claims(raw_template):
        cleaned = FACT_PATTERN.sub(" ", text)
        prefix = f"Claim {claim_idx}: " if claim_idx is not None else ""
        if UNCLOSED_BRACE_PATTERN.search(cleaned):
            findings.append(
                AuditFinding(
                    rule="malformed_placeholder",
                    severity="fail",
                    section_id=sec_id,
                    claim_index=claim_idx,
                    message=f"{prefix}Contains unresolved or malformed '{{{{' or '}}}}' placeholder syntax.",
                )
            )
            continue
        cleaned = ALLOWED_LIST_INDEX_PREFIX.sub("### ", cleaned)
        cleaned = ALLOWED_TECHNICAL_NUMERIC_TOKENS.sub(" ", cleaned)

        raw_matches = STRAY_NUMBER_PATTERN.findall(cleaned)
        if raw_matches:
            bad = list(dict.fromkeys(m.strip() for m in raw_matches[:6]))
            sample = ", ".join(bad)
            hint = ""
            if fact_pack is not None:
                sugg = _suggest_fact_keys_for_tokens(bad, text, fact_pack)
                if sugg:
                    hint = f" Valid replacement token(s): {', '.join(sugg)}."
            findings.append(
                AuditFinding(
                    rule="stray_raw_number",
                    severity="fail",
                    section_id=sec_id,
                    claim_index=claim_idx,
                    message=(
                        f"{prefix}Contains ungrounded raw numeric/date/multiple token(s) "
                        f"outside {{{{fact:...}}}} placeholders: {sample}.{hint}"
                    ),
                )
            )

        scrubbed_words = cleaned
        for phrase in _LEX["allowed_number_word_phrases"]:
            scrubbed_words = re.sub(re.escape(phrase), " ", scrubbed_words, flags=re.IGNORECASE)
        word_matches = _NUMBER_WORD_PATTERN.findall(scrubbed_words)
        if word_matches:
            bad_words = ", ".join(dict.fromkeys(w.lower() for w in word_matches[:4]))
            findings.append(
                AuditFinding(
                    rule="stray_number_word",
                    severity="fail",
                    section_id=sec_id,
                    claim_index=claim_idx,
                    message=(
                        f"{prefix}Uses cardinal number word(s) ({bad_words}); replace quantities with "
                        "exact {{fact:...}} tokens."
                    ),
                )
            )
    return findings


def _check_stray_numbers(raw_template: str) -> list[AuditFinding]:
    """Backward-compatible wrapper preserving helper signature for callers and tests."""
    return _check_claim_stray_numbers(raw_template, fact_pack=None)


def _check_unknown_placeholders_per_section(
    raw_template: str,
    fact_pack: LockedFactPack,
    unknown_keys: list[str],
) -> list[AuditFinding]:
    """Attribute unknown {{fact:...}} keys to exact section/claim indices when available."""
    if not unknown_keys:
        return []
    parsed_claims = _iter_section_claims(raw_template)
    findings: list[AuditFinding] = []
    seen_secs: set[str | None] = set()
    valid_sample = ", ".join(f"{{{{fact:{k}}}}}" for k in list(fact_pack.facts)[:8])
    for sec_id, claim_idx, text in parsed_claims:
        found = [m.group(1) for m in FACT_PATTERN.finditer(text) if m.group(1) in set(unknown_keys)]
        if found:
            seen_secs.add(sec_id)
            prefix = f"Claim {claim_idx}: " if claim_idx is not None else ""
            findings.append(
                AuditFinding(
                    rule="unknown_fact_placeholder",
                    severity="fail",
                    section_id=sec_id,
                    claim_index=claim_idx,
                    message=(
                        f"{prefix}References unknown fact key(s): {', '.join(dict.fromkeys(found))}. "
                        f"Use valid keys such as: {valid_sample}."
                    ),
                )
            )
    if not findings or (parsed_claims and len(seen_secs) == 0):
        findings.append(
            AuditFinding(
                rule="unknown_fact_placeholder",
                severity="fail",
                message=f"Narrative references unknown fact key(s): {', '.join(unknown_keys)}.",
            )
        )
    return findings


def _check_directional_consistency(
    raw_template: str,
    rendered_md: str,
    fact_pack: LockedFactPack,
) -> list[AuditFinding]:
    """Catch obvious directional inversions on profitability vs peer median."""
    findings: list[AuditFinding] = []
    direction = fact_pack.facts.get("margin_spread_direction")
    parsed = parse_section_templates(rendered_md)
    peer_text = parsed.get("peer_and_operational_takeaways", rendered_md).lower()
    sec_id = "peer_and_operational_takeaways" if parsed else None
    if direction == "below":
        if re.search(
            r"(?:margin|profitability)[^.]{0,60}\b(?:above|exceeds|outperforms|higher than|superior to)\b[^.]{0,40}\b(?:peer|median)",
            peer_text,
        ):
            findings.append(
                AuditFinding(
                    rule="directional_contradiction",
                    severity="fail",
                    section_id=sec_id,
                    message="Commentary claims target margin is above peer median while Fact Pack margin_spread_direction='below'.",
                )
            )
    elif direction == "above":
        if re.search(
            r"(?:margin|profitability)[^.]{0,60}\b(?:below|trails|underperforms|lower than|inferior to)\b[^.]{0,40}\b(?:peer|median)",
            peer_text,
        ):
            findings.append(
                AuditFinding(
                    rule="directional_contradiction",
                    severity="fail",
                    section_id=sec_id,
                    message="Commentary claims target margin is below peer median while Fact Pack margin_spread_direction='above'.",
                )
            )
    if "{{fact:margin_spread_direction}}" not in raw_template and direction in {"above", "below"}:
        if "below" in peer_text and direction == "above":
            findings.append(
                AuditFinding(
                    rule="directional_contradiction",
                    severity="fail",
                    section_id=sec_id,
                    message="Narrative directional wording conflicts with Fact Pack ('above').",
                )
            )
    return findings


def _check_period_parity(
    raw_template: str,
    rendered_md: str,
    fact_pack: LockedFactPack,
) -> list[AuditFinding]:
    findings: list[AuditFinding] = []
    basis = fact_pack.facts.get("target_period_basis", "").upper()
    lower = rendered_md.lower()
    parsed = parse_section_templates(raw_template)
    sec_id = "valuation_positioning" if parsed else None
    if basis == "LTM":
        if re.search(r"\bfy\b|\bfiscal\s+year\b", lower) and not re.search(r"\bltm\b|\btrailing\s+twelve\s+months\b", lower):
            findings.append(
                AuditFinding(
                    rule="period_parity",
                    severity="fail",
                    section_id=sec_id,
                    message="Target basis is LTM, but narrative cites FY terminology without LTM disclosure.",
                )
            )
    elif basis == "FY":
        if re.search(r"\btrailing\s+twelve\s+months\b|\bltm\b", lower):
            findings.append(
                AuditFinding(
                    rule="period_parity",
                    severity="fail",
                    section_id=sec_id,
                    message="Target basis is FY, but narrative refers to LTM.",
                )
            )
    return findings


def _check_mandatory_disclosures(
    raw_template: str,
    rendered_md: str,
    fact_pack: LockedFactPack,
) -> list[AuditFinding]:
    """Verify every required risk topic and recorded inconsistency is disclosed transparently."""
    findings: list[AuditFinding] = []
    lower = "\n".join(line for line in rendered_md.lower().splitlines() if not line.lstrip().startswith("#"))
    risks = set(fact_pack.required_risk_topics)
    parsed = parse_section_templates(raw_template)
    sec_id = "key_risks_and_caveats" if parsed else None

    def _cited(topic: str) -> bool:
        code = RISK_TOPIC_TO_CODE.get(topic)
        return bool(code and f"[{code}]" in raw_template)

    if "customer_concentration" in risks:
        if not _cited("customer_concentration") and (
            "concentration" not in lower and "{{fact:target_customer_concentration_pct}}" not in raw_template
        ):
            findings.append(
                AuditFinding(
                    rule="missing_risk_customer_concentration",
                    severity="fail",
                    section_id=sec_id,
                    message="Cite [R02] disclosing high customer concentration (>= 25%) using {{fact:target_customer_concentration_pct}}.",
                )
            )

    if "high_leverage_distressed" in risks:
        if not _cited("high_leverage_distressed") and not any(
            k in lower for k in ("leverage", "net debt", "impaired", "distressed", "debt")
        ):
            findings.append(
                AuditFinding(
                    rule="missing_risk_leverage",
                    severity="fail",
                    section_id=sec_id,
                    message="Cite [R03] disclosing elevated leverage / equity impairment risk.",
                )
            )

    if "lmm_size_spread" in risks:
        if not _cited("lmm_size_spread") and not any(
            k in lower for k in ("size", "scale", "smaller", "lmm", "liquidity")
        ):
            findings.append(
                AuditFinding(
                    rule="missing_risk_lmm_size",
                    severity="fail",
                    section_id=sec_id,
                    message="Cite [R04] disclosing LMM public-vs-private scale spread caveat.",
                )
            )

    for code, terms in {
        "equity_method_exposure": ("equity method", "equity-method", "affiliate earnings", "affiliate investment"),
        "nci_material": ("nci", "non-controlling", "noncontrolling"),
        "small_peer_count": ("small cohort", "small peer", "limited peer", "few peers", "thin cohort"),
        "excluded_or_failed_peers": ("excluded", "failed", "omitted peer", "disqualified"),
    }.items():
        if code in risks and not _cited(code) and not any(term in lower for term in terms):
            r_tag = RISK_TOPIC_TO_CODE.get(code, "")
            tag_hint = f"[{r_tag}] " if r_tag else ""
            findings.append(
                AuditFinding(
                    rule=f"missing_{code}",
                    severity="fail",
                    section_id=sec_id,
                    message=f"Include {tag_hint}disclosing {code} in Key Risks & Analytical Caveats.",
                )
            )

    if fact_pack.inconsistencies:
        has_i_tag = bool(re.search(r"\[I\d{2}\]", raw_template))
        if not has_i_tag and not any(k in lower for k in ("inconsisten", "unverified", "mismatch", "discrepanc")):
            findings.append(
                AuditFinding(
                    rule="missing_inconsistency_disclosure",
                    severity="fail",
                    section_id=sec_id,
                    message="Cite [I01] (or [R09]) acknowledging recorded process/data inconsistencies explicitly.",
                )
            )
    return findings


def _check_forbidden_claims(
    raw_template: str,
    rendered_md: str,
    fact_pack: LockedFactPack | None = None,
) -> list[AuditFinding]:
    """Enforce data-driven banned certainty, advisory, discount, and unverified concept gates."""
    findings: list[AuditFinding] = []
    pack_corpus = ""
    if fact_pack is not None:
        pack_corpus = " ".join([
            *fact_pack.descriptions.values(),
            *fact_pack.limitations,
            *fact_pack.screening_context,
            *fact_pack.qualitative_context.values(),
        ]).lower()

    for sec_id, claim_idx, text in _iter_section_claims(raw_template):
        lower = text.lower()
        prefix = f"Claim {claim_idx}: " if claim_idx is not None else ""
        for pat, msg in FORBIDDEN_CLAIM_PATTERNS:
            if re.search(pat, lower):
                findings.append(
                    AuditFinding(
                        rule="forbidden_claim",
                        severity="fail",
                        section_id=sec_id,
                        claim_index=claim_idx,
                        message=f"{prefix}{msg}",
                    )
                )
        m_cert = _BANNED_CERTAINTY_PATTERN.search(lower)
        if m_cert:
            findings.append(
                AuditFinding(
                    rule="forbidden_certainty",
                    severity="fail",
                    section_id=sec_id,
                    claim_index=claim_idx,
                    message=(
                        f"{prefix}Uses prohibited certainty word '{m_cert.group(0)}'; "
                        "use objective indicative phrasing only."
                    ),
                )
            )
        if fact_pack is not None:
            for concept in _LEX["banned_unverified_concepts"]:
                if concept in lower and concept not in pack_corpus:
                    findings.append(
                        AuditFinding(
                            rule="unverified_financial_concept",
                            severity="fail",
                            section_id=sec_id,
                            claim_index=claim_idx,
                            message=(
                                f"{prefix}Introduces unverified concept '{concept}' absent from <facts> or target context; "
                                "remove ungrounded commentary."
                            ),
                        )
                    )
    return findings


def run_deterministic_audit(
    raw_template: str,
    rendered_md: str,
    fact_pack: LockedFactPack,
    unknown_keys: list[str],
) -> list[AuditFinding]:
    """Run fast per-claim deterministic verification gates before optional semantic audit."""
    parsed = parse_section_templates(raw_template)
    val_sec = "valuation_positioning" if parsed else None
    findings: list[AuditFinding] = []

    findings.extend(_check_unknown_placeholders_per_section(raw_template, fact_pack, unknown_keys))
    findings.extend(_check_claim_stray_numbers(raw_template, fact_pack))
    if "implied_ev_mid" in fact_pack.facts and not re.search(r"\{\{fact:implied_ev_(?:mid|low|high)\}\}", raw_template):
        findings.append(
            AuditFinding(
                rule="missing_enterprise_value",
                severity="fail",
                section_id=val_sec,
                message="Valuation Positioning must cite a frozen enterprise value ({{fact:implied_ev_mid}} / {{fact:implied_ev_low}}-{{fact:implied_ev_high}}).",
            )
        )
    if re.search(
        r"\bequity\s+(?:value|midpoint|range|valuation)\b"
        r"(?:\s+(?:is|of|at|from|equals|midpoint|estimated|between))*\s*[:=]?\s*\{\{fact:implied_ev_",
        raw_template,
        re.I,
    ):
        findings.append(
            AuditFinding(
                rule="equity_ev_mismatch",
                severity="fail",
                section_id=val_sec,
                message="An enterprise value ({{fact:implied_ev_*}}) is mislabeled as an equity value; keep EV and Equity distinct.",
            )
        )
    findings.extend(_check_directional_consistency(raw_template, rendered_md, fact_pack))
    findings.extend(_check_period_parity(raw_template, rendered_md, fact_pack))
    findings.extend(_check_mandatory_disclosures(raw_template, rendered_md, fact_pack))
    findings.extend(_check_forbidden_claims(raw_template, rendered_md, fact_pack))
    return findings


def audit_narrative(
    client: LLMClient | None,
    *,
    raw_template: str,
    rendered_md: str,
    fact_pack: LockedFactPack,
    unknown_keys: list[str],
    state: ValuationState,
    allow_synthetic_benchmark: bool = False,
    trace_id: str | None = None,
) -> tuple[AuditVerdict, list[AuditFinding]]:
    """Verify drafted IB commentary using Tier-1 per-claim deterministic gates and Tier-2 fast semantic audit."""
    findings = run_deterministic_audit(raw_template, rendered_md, fact_pack, unknown_keys)

    if any(f.severity == "fail" for f in findings):
        return AuditVerdict.FAIL, findings

    if client is not None and rendered_md.strip():
        prompt = build_audit_user_prompt(fact_pack, rendered_md)
        try:
            if allow_synthetic_benchmark:
                require_synthetic_eval_client(client)
            else:
                require_local_client(client)
            sem = client.generate_structured(
                prompt=prompt,
                system_prompt=AUDIT_SYSTEM_PROMPT,
                schema=SemanticAuditResponse,
                task_name="semantic_audit",
                trace_id=trace_id,
            )
        except Exception as exc:
            findings.append(
                AuditFinding(
                    rule="semantic_audit_unavailable",
                    severity="warn",
                    message=(
                        f"Tier-2 semantic audit LLM call failed ({type(exc).__name__}: {exc}); "
                        "report verified via Tier-1 deterministic gates only."
                    ),
                )
            )
            return AuditVerdict.WARN, findings
        if sem.verdict == AuditVerdict.FAIL and not sem.issues:
            findings.append(
                AuditFinding(
                    rule="semantic_fail",
                    severity="fail",
                    message="Semantic reviewer rejected the draft without issue details.",
                )
            )
        if sem.verdict == AuditVerdict.WARN and not sem.issues:
            findings.append(
                AuditFinding(
                    rule="semantic_warn",
                    severity="warn",
                    message="Semantic reviewer returned WARN without issue details.",
                )
            )
        for issue in sem.issues:
            findings.append(
                AuditFinding(
                    rule=f"semantic:{issue.rule}",
                    severity=issue.severity,
                    message=issue.message,
                )
            )
        if sem.verdict == AuditVerdict.FAIL or any(f.severity == "fail" for f in findings):
            return AuditVerdict.FAIL, findings

    if fact_pack.inconsistencies:
        findings.append(
            AuditFinding(
                rule="recorded_inconsistencies",
                severity="warn",
                message=f"Surfaced {len(fact_pack.inconsistencies)} recorded data/intake inconsistency note(s) in final report.",
            )
        )

    verdict = AuditVerdict.WARN if any(f.severity == "warn" for f in findings) else AuditVerdict.PASS
    return verdict, findings
