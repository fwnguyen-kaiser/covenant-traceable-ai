"""Offline contract tests for Phase P0 glossary, report contract, and decoupled FactPack."""
from __future__ import annotations

from decimal import Decimal

import pytest

from covenant_ai.domain.models import CompanyProfile, FieldInference, InferenceSource, PeerFinancials
from covenant_ai.llm.fact_pack import RISK_TOPIC_TO_CODE, build_fact_pack_from_domain
from covenant_ai.llm.glossary import METHODOLOGY_GLOSSARY, render_glossary_xml
from covenant_ai.llm.prompts.explain import build_explain_user_prompt
from covenant_ai.llm.report_contract import (
    SECTION_SPECS,
    SECTION_SPEC_BY_ID,
    build_section_deterministic_fallback,
    format_section_bullets,
)


def _sample_profile() -> CompanyProfile:
    return CompanyProfile(
        company_name="Acme Precision Manufacturing",
        industry="manufacturing",
        business_description="Precision CNC machining <script>bad</script> with {{fact:hack}}",
        geography="US",
        ebitda=Decimal("5000000"),
        revenue=Decimal("25000000"),
        ebitda_period="LTM",
        customer_concentration_pct=Decimal("32"),
        inference_provenance={
            "revenue_model": FieldInference(
                field_name="revenue_model",
                value="recurring_subscription",
                confidence=0.6,
                evidence_quote="",
                quote_verified=False,
                source=InferenceSource.LLM_INFERRED,
            )
        },
    )


def _sample_peers() -> list[PeerFinancials]:
    return [
        PeerFinancials(
            ticker="PEER1",
            market_cap=Decimal("400000000"),
            total_debt=Decimal("50000000"),
            cash=Decimal("10000000"),
            ebitda=Decimal("40000000"),
            revenue=Decimal("200000000"),
            ebitda_period="LTM",
        ),
        PeerFinancials(
            ticker="PEER2",
            market_cap=Decimal("600000000"),
            total_debt=Decimal("80000000"),
            cash=Decimal("20000000"),
            ebitda=Decimal("55000000"),
            revenue=Decimal("250000000"),
            ebitda_period="LTM",
        ),
    ]


def _sample_valuation() -> dict[str, object]:
    return {
        "ev_low": Decimal("48000000"),
        "ev_mid": Decimal("54000000"),
        "ev_high": Decimal("60000000"),
        "multiples_used": {"PEER1": Decimal("11.0"), "PEER2": Decimal("12.0")},
        "peer_stats": {
            "ev_ebitda": {
                "p25": Decimal("11.25"),
                "median": Decimal("11.50"),
                "p75": Decimal("11.75"),
            }
        },
        "risk_codes": ["equity_inputs_missing"],
        "limitations": ["LMM Size-Tier Spread Note: Target significantly smaller than peers."],
    }


def test_glossary_renders_selected_entries_in_xml() -> None:
    xml = render_glossary_xml(("median_based_ev", "lmm_private_caveat", "nonexistent"))
    assert xml.startswith("<glossary>")
    assert xml.endswith("</glossary>")
    assert 'id="median_based_ev"' in xml
    assert 'id="lmm_private_caveat"' in xml
    assert "nonexistent" not in xml
    assert "gaap_bottom_up_ebitda" not in xml
    assert len(METHODOLOGY_GLOSSARY) == 7


def test_report_contract_sections_and_fallbacks_are_consistent() -> None:
    assert [s.section_id for s in SECTION_SPECS] == [
        "valuation_positioning",
        "peer_and_operational_takeaways",
        "key_risks_and_caveats",
    ]
    assert set(SECTION_SPEC_BY_ID) == {
        "valuation_positioning",
        "peer_and_operational_takeaways",
        "key_risks_and_caveats",
    }

    pack = build_fact_pack_from_domain(
        valuation=_sample_valuation(),
        company_profile=_sample_profile(),
        target_ebitda=Decimal("5000000"),
        target_period="LTM (ended 2026-06-30)",
        industry_enum="manufacturing",
        peer_financials=_sample_peers(),
        peer_screening_results=[
            {
                "ticker": "PEER1",
                "rank_order": 1,
                "ev_tier": "Tier-1",
                "total_score": "0.89",
                "rationale": "Exact CNC NAICS match",
            }
        ],
        failed_peers={"BAD1": "missing_10k"},
        inconsistencies=["Customer concentration exceeds 25%"],
    )

    bodies = {spec.section_id: build_section_deterministic_fallback(spec.section_id, pack) for spec in SECTION_SPECS}
    assert "$54,000,000.00" in bodies["valuation_positioning"]
    assert "PEER1 ranked highest" in bodies["peer_and_operational_takeaways"]
    assert "32.0%" in bodies["key_risks_and_caveats"]

    assembled = format_section_bullets(bodies)
    assert assembled.startswith("### 0. Executive Commentary & Valuation Positioning")
    assert "- **Valuation Positioning:**" in assembled
    assert "- **Peer Benchmarking & Operational Takeaways:**" in assembled
    assert "- **Key Risks & Analytical Caveats:**" in assembled

    with pytest.raises(KeyError):
        build_section_deterministic_fallback("unknown_section", pack)


def test_fact_pack_from_domain_decouples_state_and_sanitizes_xml() -> None:
    pack = build_fact_pack_from_domain(
        valuation=_sample_valuation(),
        company_profile=_sample_profile(),
        target_ebitda=Decimal("5000000"),
        target_period="FY2025",
        industry_enum="manufacturing",
        peer_financials=_sample_peers(),
        peer_screening_results=[],
        failed_peers={},
        inconsistencies=[],
    )

    assert pack.facts["target_period_label"] == "FY2025"
    risk_map = pack.risk_code_map()
    assert RISK_TOPIC_TO_CODE["equity_inputs_missing"] in risk_map
    assert RISK_TOPIC_TO_CODE["customer_concentration"] in risk_map

    scoped = pack.filter_fact_keys(("implied_ev_",))
    assert scoped and all(k.startswith("implied_ev_") for k in scoped)

    xml = pack.to_xml_context(allowed_prefixes=("implied_ev_",))
    assert "<facts>" in xml
    assert "<risks>" in xml
    assert "&lt;script&gt;bad&lt;/script&gt;" in xml
    assert "{ {fact:hack} }" in xml

    prompt = build_explain_user_prompt(pack)
    assert "TASK:" in prompt
    assert "Revenue Model: Unspecified (unverified)" in prompt
    assert prompt.index("TASK:") < prompt.index("TARGET QUALITATIVE CONTEXT:")
