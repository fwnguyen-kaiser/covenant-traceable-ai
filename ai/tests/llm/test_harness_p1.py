"""Offline unit tests for Phase P1 section prompts, chaining, and intake optional-question fixes."""
from __future__ import annotations

from decimal import Decimal

from covenant_ai.domain.models import RevenueModel
from covenant_ai.llm.client import LLMConfig
from covenant_ai.llm.fact_pack import build_fact_pack_from_domain
from covenant_ai.llm.fake import FakeLLMClient
from covenant_ai.llm.intake_agent import extract_intake_from_text
from covenant_ai.llm.narrative_agent import draft_hybrid_narrative, parse_section_templates
from covenant_ai.llm.prompts.explain import (
    PROMPT_VERSION_EXPLAIN,
    build_section_system_prompt,
    build_section_user_prompt,
)
from covenant_ai.llm.prompts.intake import PROMPT_VERSION_INTAKE, build_intake_user_prompt
from covenant_ai.llm.report_contract import SECTION_SPECS, SECTION_SPEC_BY_ID
from covenant_ai.llm.schemas import IntakeExtractionResponse


def _sample_pack():
    return build_fact_pack_from_domain(
        valuation={
            "ev_low": Decimal("40000000"),
            "ev_mid": Decimal("50000000"),
            "ev_high": Decimal("60000000"),
            "multiples_used": {"PEER1": Decimal("10.0"), "PEER2": Decimal("12.0")},
            "peer_stats": {"ev_ebitda": {"p25": Decimal("10.5"), "median": Decimal("11.0"), "p75": Decimal("11.5")}},
            "risk_codes": ["equity_inputs_missing"],
        },
        company_profile=None,
        target_ebitda=Decimal("5000000"),
        target_period="LTM",
        industry_enum="application_software",
        inconsistencies=[],
    )


def test_section_tasks_route_to_writer_model() -> None:
    cfg = LLMConfig(fast_model="fast-m", writer_model="writer-m")
    assert cfg.resolve_model("intake_extract") == "fast-m"
    assert cfg.resolve_model("semantic_audit") == "fast-m"
    for spec in SECTION_SPECS:
        assert cfg.resolve_model(f"section_{spec.section_id}") == "writer-m"


def test_section_xml_prompt_scopes_facts_and_places_task_last() -> None:
    pack = _sample_pack()
    spec = SECTION_SPEC_BY_ID["valuation_positioning"]
    sys_prompt = build_section_system_prompt(spec)
    assert "<role>" in sys_prompt
    assert "<rules>" in sys_prompt
    assert "<glossary>" in sys_prompt
    assert "<examples>" in sys_prompt
    assert "{{fact:target_period_label}}" in sys_prompt

    usr_prompt = build_section_user_prompt(
        spec,
        pack,
        prior_findings=[
            {"section_id": "valuation_positioning", "rule": "stray_raw_number", "message": "Fix date token"},
            {"section_id": "key_risks_and_caveats", "rule": "missing_risk", "message": "Should be excluded"},
        ],
    )
    assert "<facts>" in usr_prompt
    assert "implied_ev_mid" in usr_prompt
    assert "Should be excluded" not in usr_prompt
    assert usr_prompt.index("<facts>") < usr_prompt.index("<retry_feedback>") < usr_prompt.index("<task ")


def test_partial_retry_preserves_passing_sections_and_supports_parallel_workers() -> None:
    pack = _sample_pack()
    fake = FakeLLMClient(
        {
            "section_valuation_positioning": {
                "claims": ["Median EV is {{fact:implied_ev_mid}} for {{fact:target_period_label}}."]
            },
            "section_peer_and_operational_takeaways": {
                "claims": ["Median multiple across {{fact:valid_peer_count}} peers is {{fact:ev_ebitda_median}}."]
            },
            "section_key_risks_and_caveats": {
                "claims": ["[R01] Debt and cash inputs were omitted from public disclosure."]
            },
        },
        config=LLMConfig(section_max_workers=2),
    )

    raw, rendered, unknown, ver = draft_hybrid_narrative(fake, pack)
    assert ver == PROMPT_VERSION_EXPLAIN
    assert unknown == []
    assert len(fake.calls) == 3
    assert "$50,000,000.00" in rendered
    assert "[R01]" in raw
    assert "[R01]" not in rendered

    parsed = parse_section_templates(raw)
    assert set(parsed) == set(SECTION_SPEC_BY_ID)

    # Retrying only key_risks_and_caveats must call LLM once, not 3 times
    fake.calls.clear()
    raw_retry, rendered_retry, _, _ = draft_hybrid_narrative(
        fake,
        pack,
        failed_section_ids={"key_risks_and_caveats"},
        existing_sections=parsed,
    )
    assert [c["task_name"] for c in fake.calls] == ["section_key_risks_and_caveats"]
    assert "$50,000,000.00" in rendered_retry
    assert raw_retry.startswith("### 0. Executive Commentary")


def test_intake_ignores_unknown_revenue_model_and_optional_chatter_only() -> None:
    raw_text = (
        "HarborGrid Systems is a US manufacturing vendor producing precision valves. "
        "FY2025 revenue is $20,000,000 USD and reported EBITDA is $4,000,000 USD."
    )
    prompt = build_intake_user_prompt(raw_text)
    assert PROMPT_VERSION_INTAKE == "INTAKE_V3"
    assert prompt.index("ALLOWED INDUSTRY & SUB-INDUSTRY SLUGS:") < prompt.index("RAW USER INPUT:")
    assert prompt.endswith("</task>")

    # 1. Optional-field chatter + RevenueModel.UNKNOWN must NOT trigger intake_clarify or provenance warnings
    fake_clean = FakeLLMClient(
        {
            "intake_extract": IntakeExtractionResponse(
                company_name="HarborGrid Systems",
                business_description="Precision industrial valve manufacturer.",
                industry="industrial_machinery",
                geography="US",
                revenue_usd="20000000",
                reported_ebitda_usd="4000000",
                ebitda_period="FY",
                target_fiscal_year=2025,
                revenue_model=RevenueModel.UNKNOWN,
                clarify_questions=[
                    "Please provide total debt and cash balances.",
                    "What is the company's revenue model and customer type?",
                ],
                field_inferences=[
                    {
                        "field_name": "industry",
                        "value": "industrial_machinery",
                        "confidence": 0.95,
                        "evidence_quote": "manufacturing vendor producing precision valves",
                    },
                    {
                        "field_name": "ebitda_period",
                        "value": "FY",
                        "confidence": 0.95,
                        "evidence_quote": "FY2025",
                    },
                ],
            )
        }
    )
    prep_clean = extract_intake_from_text(fake_clean, raw_text)
    assert prep_clean.clarify_needed is False
    assert "revenue_model" not in prep_clean.provenance
    assert not any("revenue_model" in inc for inc in prep_clean.inconsistencies)

    # 2. Real blocker question (e.g., USD confirmation) is NEVER filtered out
    fake_blocked = FakeLLMClient(
        {
            "intake_extract": IntakeExtractionResponse(
                company_name="HarborGrid Systems",
                business_description="Precision industrial valve manufacturer.",
                industry="industrial_machinery",
                geography="US",
                revenue_usd="20000000",
                reported_ebitda_usd="4000000",
                ebitda_period="FY",
                clarify_questions=["Confirm whether the reported figures are denominated in USD."],
                field_inferences=[
                    {
                        "field_name": "industry",
                        "value": "industrial_machinery",
                        "confidence": 0.95,
                        "evidence_quote": "manufacturing vendor producing precision valves",
                    },
                    {
                        "field_name": "ebitda_period",
                        "value": "FY",
                        "confidence": 0.95,
                        "evidence_quote": "FY2025",
                    },
                ],
            )
        }
    )
    prep_blocked = extract_intake_from_text(fake_blocked, raw_text)
    assert prep_blocked.clarify_needed is True
    assert any("USD" in q for q in prep_blocked.clarify_payload["questions"])
