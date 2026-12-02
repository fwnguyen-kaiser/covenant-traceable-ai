"""Adversarial golden tests for Phase P2 claim-level audit validator, lexicons, and partial fallback."""
from __future__ import annotations

from decimal import Decimal

from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from covenant_ai.domain.industry import Industry
from covenant_ai.domain.models import AuditVerdict, CompanyProfile
from covenant_ai.graph.workflow import create_valuation_graph
from covenant_ai.llm.audit_agent import load_audit_lexicons, run_deterministic_audit
from covenant_ai.llm.fact_pack import build_fact_pack_from_domain
from covenant_ai.llm.fake import FakeLLMClient
from covenant_ai.providers.fake import FakeProvider

FIXTURE = {
    "ADBE": {
        "market_cap": Decimal("2000000000"),
        "total_debt": Decimal("200000000"),
        "cash": Decimal("100000000"),
        "income_continuing_ops": Decimal("150000000"),
        "interest_expense_net": Decimal("5000000"),
        "income_tax_expense": Decimal("25000000"),
        "depreciation_amortization": Decimal("20000000"),
        "revenue": Decimal("500000000"),
    },
    "CRM": {
        "market_cap": Decimal("2500000000"),
        "total_debt": Decimal("150000000"),
        "cash": Decimal("150000000"),
        "income_continuing_ops": Decimal("160000000"),
        "interest_expense_net": Decimal("4000000"),
        "income_tax_expense": Decimal("26000000"),
        "depreciation_amortization": Decimal("20000000"),
        "revenue": Decimal("625000000"),
    },
    "INTU": {
        "market_cap": Decimal("3000000000"),
        "total_debt": Decimal("100000000"),
        "cash": Decimal("50000000"),
        "income_continuing_ops": Decimal("200000000"),
        "interest_expense_net": Decimal("3000000"),
        "income_tax_expense": Decimal("30000000"),
        "depreciation_amortization": Decimal("17000000"),
        "revenue": Decimal("750000000"),
    },
}


def _pack_for_audit():
    return build_fact_pack_from_domain(
        valuation={
            "ev_low": Decimal("2500"),
            "ev_mid": Decimal("2800"),
            "ev_high": Decimal("3100"),
            "multiples_used": {"ADBE": Decimal("10.5"), "CRM": Decimal("12.0")},
            "peer_stats": {
                "ev_ebitda": {"p25": Decimal("10.8"), "median": Decimal("11.25"), "p75": Decimal("11.6")},
            },
            "risk_codes": ["equity_inputs_missing"],
        },
        company_profile=CompanyProfile(
            company_name="ClearPath Metrics",
            industry=Industry.APPLICATION_SOFTWARE.value,
            geography="US",
            revenue=Decimal("1000"),
            ebitda=Decimal("250"),
            ebitda_period="LTM",
        ),
        target_ebitda=Decimal("250"),
        target_period="LTM",
        industry_enum=Industry.APPLICATION_SOFTWARE.value,
        inconsistencies=["Target revenue model could not be verified verbatim."],
    )


def test_lexicons_load_and_claim_validator_catches_dates_number_words_and_banned_terms() -> None:
    lex = load_audit_lexicons()
    assert "definitely" in lex["banned_certainty"]
    assert "five" in lex["number_words"]
    assert "one" not in lex["number_words"]

    pack = _pack_for_audit()
    bad_template = "\n".join([
        "### 0. Executive Commentary & Valuation Positioning",
        (
            "- **Valuation Positioning:** Based on 2026-06-30 figures, "
            "{{fact:target_company_name}} implies EV of {{fact:implied_ev_mid}}. "
            "Investors can also check dividend yields."
        ),
        (
            "- **Peer Benchmarking & Operational Takeaways:** Across five comparables, "
            "median is {{fact:ev_ebitda_median}}. This is definitely attractive and you should buy immediately."
        ),
        (
            "- **Key Risks & Analytical Caveats:** Small peer cohort applies across [R01] and [I01]."
        ),
    ])

    findings = run_deterministic_audit(bad_template, bad_template, pack, [])
    rules_by_sec = {(f.rule, f.section_id, f.claim_index): f.message for f in findings}

    assert ("stray_raw_number", "valuation_positioning", 1) in rules_by_sec
    assert "{{fact:target_period_label}}" in rules_by_sec[("stray_raw_number", "valuation_positioning", 1)]
    assert ("unverified_financial_concept", "valuation_positioning", 2) in rules_by_sec
    assert ("stray_number_word", "peer_and_operational_takeaways", 1) in rules_by_sec
    assert ("forbidden_certainty", "peer_and_operational_takeaways", 2) in rules_by_sec
    assert ("forbidden_claim", "peer_and_operational_takeaways", 2) in rules_by_sec


def test_claim_validator_allows_safe_contexts_and_technical_markers() -> None:
    pack = build_fact_pack_from_domain(
        valuation={
            "ev_low": Decimal("2500"),
            "ev_mid": Decimal("2800"),
            "ev_high": Decimal("3100"),
            "multiples_used": {"ADBE": Decimal("10.5"), "CRM": Decimal("12.0")},
            "peer_stats": {"ev_ebitda": {"p25": Decimal("10.8"), "median": Decimal("11.25"), "p75": Decimal("11.6")}},
            "risk_codes": ["equity_inputs_missing"],
        },
        company_profile=None,
        target_ebitda=Decimal("250"),
        target_period="LTM",
        industry_enum="application_software",
        inconsistencies=[],
    )
    clean_template = "\n".join([
        "### 0. Executive Commentary & Valuation Positioning",
        (
            "- **Valuation Positioning:** Trailing twelve months EBITDA of {{fact:target_normalized_ebitda}} for "
            "{{fact:target_period_label}} supports EV midpoint {{fact:implied_ev_mid}} based on P25-P75 multiples "
            "after applying a 1.5xIQR outlier screen."
        ),
        (
            "- **Peer Benchmarking & Operational Takeaways:** One of the peers sits above Q1 on SEC 10-K/10-Q figures, "
            "keeping median EV/EBITDA at {{fact:ev_ebitda_median}} across {{fact:valid_peer_count}} peers."
        ),
        (
            "- **Key Risks & Analytical Caveats:** [R01] Debt and cash inputs were omitted; [R07] Small cohort caveat applies."
        ),
    ])
    findings = run_deterministic_audit(clean_template, clean_template, pack, [])
    assert not any(f.severity == "fail" for f in findings)


def _run_graph_with_llm(llm: FakeLLMClient, thread_id: str) -> dict:
    profile = CompanyProfile(
        company_name="ClearPath Metrics",
        industry=Industry.APPLICATION_SOFTWARE.value,
        geography="US",
        revenue=Decimal("1000"),
        ebitda=Decimal("250"),
        ebitda_period="LTM",
    )
    app = create_valuation_graph(FakeProvider(FIXTURE), checkpointer=MemorySaver(), llm_client=llm)
    s1 = app.invoke({"company_profile": profile}, config={"configurable": {"thread_id": thread_id}})
    if "__interrupt__" in s1 and s1["__interrupt__"][0].value.get("action") == "confirm_industry":
        s1 = app.invoke(
            Command(resume=Industry.APPLICATION_SOFTWARE.value),
            config={"configurable": {"thread_id": thread_id}},
        )
    if "__interrupt__" in s1 and s1["__interrupt__"][0].value.get("action") == "peer_review":
        s1 = app.invoke(Command(resume=["ADBE", "CRM", "INTU"]), config={"configurable": {"thread_id": thread_id}})
    assert "audit_verdict" in s1, (
        f"keys={list(s1.keys())} interrupt={s1.get('__interrupt__')} "
        f"trace={s1.get('trace_steps')} val={s1.get('valuation')}"
    )
    return s1


def test_section_retry_re_runs_only_failing_section_and_recovers() -> None:
    llm = FakeLLMClient(
        {
            "section_valuation_positioning": {
                "claims": [
                    "For {{fact:target_period_label}}, {{fact:target_company_name}} normalized EBITDA of "
                    "{{fact:target_normalized_ebitda}} supports median-based EV of {{fact:implied_ev_mid}}."
                ]
            },
            "section_peer_and_operational_takeaways": {
                "claims": [
                    "Across {{fact:valid_peer_count}} SEC 10-K/10-Q comparables, median EV/EBITDA is {{fact:ev_ebitda_median}}."
                ]
            },
            "section_key_risks_and_caveats": [
                {
                    # Turn 0 fails due to cardinal number word "three" + missing [R07]
                    "claims": [
                        "[R01] Only three peers exist in this cohort; [R04] LMM scale ratio is {{fact:lmm_size_ratio_pct}}."
                    ]
                },
                {
                    # Retry receives surgical feedback and fixes only section 3
                    "claims": [
                        "[R01] Debt and cash were omitted. "
                        "[R04] LMM scale equals {{fact:lmm_size_ratio_pct}} of {{fact:smallest_peer_ev}}. "
                        "[R07] Small cohort of {{fact:valid_peer_count}} peers widens dispersion."
                    ]
                },
            ],
            "semantic_audit": {"verdict": "pass", "issues": []},
        }
    )

    final = _run_graph_with_llm(llm, "p2-partial-retry-1")
    assert final["audit_verdict"] == AuditVerdict.PASS.value
    assert final["audit_retry_count"] == 1
    assert final["audit_fallback_used"] is False
    task_names = [c["task_name"] for c in llm.calls]
    # 3 initial sections + ONLY 1 retried section (not 3!) + 1 semantic audit = 5 calls
    assert task_names.count("section_valuation_positioning") == 1
    assert task_names.count("section_peer_and_operational_takeaways") == 1
    assert task_names.count("section_key_risks_and_caveats") == 2


def test_partial_section_fallback_preserves_verified_llm_sections() -> None:
    llm = FakeLLMClient(
        {
            "section_valuation_positioning": {
                "claims": [
                    "Verified Valuation Positioning: {{fact:target_company_name}} earns {{fact:target_normalized_ebitda}} in "
                    "{{fact:target_period_label}}, implying {{fact:implied_ev_mid}} median EV."
                ]
            },
            "section_peer_and_operational_takeaways": {
                "claims": [
                    "Verified Peer Benchmarks: Median EV/EBITDA sits at {{fact:ev_ebitda_median}} across {{fact:valid_peer_count}} peers."
                ]
            },
            # Section 3 persistently violates forbidden_certainty ("definitely")
            "section_key_risks_and_caveats": {
                "claims": [
                    "[R01] Debt inputs missing; [R04] LMM scale definitely guarantees multiple expansion; [R07] Small cohort."
                ]
            },
            "semantic_audit": {"verdict": "pass", "issues": []},
        }
    )

    final = _run_graph_with_llm(llm, "p2-partial-fallback-1")
    assert final["audit_retry_count"] == 2
    assert final["audit_fallback_used"] is True
    assert final["audit_verdict"] == AuditVerdict.WARN.value
    # Passing sections 1 and 2 are preserved cleanly; failing section 3 was deterministically replaced
    assert "### 0. Executive Commentary & Valuation Positioning" in final["explanation"]
    assert "Verified Valuation Positioning:" in final["explanation"]
    assert "Verified Peer Benchmarks:" in final["explanation"]
    assert "definitely guarantees multiple expansion" not in final["explanation"]
    assert "Safe Deterministic Fallback Applied" in final["explanation"]
