"""Declarative fixed report schema and per-section deterministic fallback contracts."""
from __future__ import annotations

from dataclasses import dataclass

from covenant_ai.llm.fact_pack import LockedFactPack


@dataclass(frozen=True)
class SectionSpec:
    """Contract constraining one LLM-authored Executive Commentary section."""

    section_id: str
    title: str
    task_instruction: str
    allowed_fact_prefixes: tuple[str, ...]
    glossary_keys: tuple[str, ...]
    required_fact_keys: tuple[str, ...] = ()
    include_screening: bool = False
    include_qualitative: bool = False
    include_risks: bool = False


SECTION_SPECS: tuple[SectionSpec, ...] = (
    SectionSpec(
        section_id="valuation_positioning",
        title="Valuation Positioning",
        task_instruction=(
            "Write 2 to 3 concise institutional claims summarizing the target's EV/EBITDA valuation range "
            "vs. median-based EV, Equity Bridge (or explicit statement when debt/cash is missing), and secondary "
            "EV/Sales or Tukey-outlier sensitivity when present in <facts>. Use {{fact:...}} tokens for ALL figures "
            "and dates (including {{fact:target_period_label}})."
        ),
        allowed_fact_prefixes=(
            "target_company_name",
            "target_industry",
            "target_period_",
            "target_normalized_ebitda",
            "target_reported_ebitda",
            "ebitda_total_adjustments",
            "ebitda_adjustment_pct",
            "implied_ev_",
            "implied_equity_",
            "target_total_debt",
            "target_cash",
            "target_net_debt",
            "ev_ebitda_p25",
            "ev_ebitda_median",
            "ev_ebitda_p75",
            "ev_sales_",
            "sensitivity_",
        ),
        glossary_keys=("median_based_ev", "interquartile_range", "target_normalization"),
        required_fact_keys=("implied_ev_mid",),
        include_qualitative=True,
        include_risks=True,
    ),
    SectionSpec(
        section_id="peer_and_operational_takeaways",
        title="Peer Benchmarking & Operational Takeaways",
        task_instruction=(
            "Write 2 concise institutional claims benchmarking the target's EBITDA margin and operational fit against "
            "verified public comparables and top-ranked screening peers strictly from <facts> and <peer_screening>. "
            "If margin facts are absent from <facts>, state clearly that target revenue/margin was not disclosed."
        ),
        allowed_fact_prefixes=(
            "target_company_name",
            "target_industry",
            "target_period_",
            "target_revenue",
            "target_ebitda_margin_pct",
            "target_revenue_growth_pct",
            "target_capex",
            "valid_peer_count",
            "ev_ebitda_",
            "ev_sales_p25",
            "ev_sales_median",
            "ev_sales_p75",
            "peer_median_ebitda_margin_pct",
            "margin_spread_",
            "top_ranked_peer_",
            "peer_",
        ),
        glossary_keys=("gaap_bottom_up_ebitda", "tukey_iqr_outliers", "cover_date_market_cap"),
        required_fact_keys=("valid_peer_count",),
        include_screening=True,
        include_qualitative=True,
    ),
    SectionSpec(
        section_id="key_risks_and_caveats",
        title="Key Risks & Analytical Caveats",
        task_instruction=(
            "Write 2 to 3 concise institutional claims surfacing EVERY active item in <risks> (citing its [Rxx] tag "
            "when applicable), plus every note in <inconsistencies> and excluded/failed peers. Cite only verified "
            "facts and glossary scope principles (indicative multiples only, never fairness opinion or unapplied discounts)."
        ),
        allowed_fact_prefixes=(
            "target_company_name",
            "target_period_",
            "target_customer_concentration_pct",
            "target_net_debt",
            "implied_ev_low",
            "implied_ev_mid",
            "lmm_size_ratio_pct",
            "smallest_peer_ev",
            "median_peer_ev",
            "valid_peer_count",
            "failed_peer_count",
            "ebitda_adjustment_pct",
        ),
        glossary_keys=("lmm_private_caveat",),
        include_risks=True,
    ),
)

SECTION_SPEC_BY_ID: dict[str, SectionSpec] = {spec.section_id: spec for spec in SECTION_SPECS}


def build_section_deterministic_fallback(section_id: str, fact_pack: LockedFactPack) -> str:
    """Build deterministic institutional bullet text for a single Section 0 slot."""
    f = fact_pack.facts
    if section_id == "valuation_positioning":
        parts: list[str] = []
        if {"implied_ev_low", "implied_ev_high", "implied_ev_mid"} <= f.keys():
            parts.append(
                f"Based on {f.get('valid_peer_count', 'N/A')} verified {f.get('target_industry', '')} "
                f"comparables ({f.get('ev_ebitda_p25', 'N/A')}-{f.get('ev_ebitda_p75', 'N/A')} EV/EBITDA, "
                f"median {f.get('ev_ebitda_median', 'N/A')}), {f.get('target_company_name', 'Target Company')}'s "
                f"{f.get('target_period_label', 'FY')} normalized EBITDA of {f.get('target_normalized_ebitda', 'N/A')} "
                f"supports a P25-P75 EV range of {f['implied_ev_low']} to {f['implied_ev_high']} with a "
                f"median-based EV of {f['implied_ev_mid']}."
            )
        if "implied_equity_mid" in f and "target_net_debt" in f:
            parts.append(
                f"Adjusting for {f['target_net_debt']} of Net Debt implies a median-based Equity Value of "
                f"{f['implied_equity_mid']} (P25-P75: {f.get('implied_equity_low', 'N/A')}-"
                f"{f.get('implied_equity_high', 'N/A')})."
            )
        elif "equity_inputs_missing" in fact_pack.required_risk_topics:
            parts.append(
                "Target debt or cash was not completely disclosed; only Enterprise Value is reported."
            )
        if "ev_sales_implied_ev_mid" in f:
            parts.append(
                f"Secondary EV/Sales benchmarking implies {f['ev_sales_implied_ev_mid']} at peer median "
                f"({f.get('ev_sales_median', 'N/A')}, variance {f.get('ev_sales_vs_ebitda_mid_pct', 'N/A')} vs. EV/EBITDA)."
            )
        return " ".join(parts)

    if section_id == "peer_and_operational_takeaways":
        parts = []
        if "target_ebitda_margin_pct" in f and "peer_median_ebitda_margin_pct" in f:
            parts.append(
                f"Target EBITDA margin of {f['target_ebitda_margin_pct']} is "
                f"{f.get('margin_spread_direction', 'comparable to')} the peer median of "
                f"{f['peer_median_ebitda_margin_pct']} (spread: {f.get('margin_spread_pct', 'N/A')})."
            )
        else:
            parts.append(
                f"Benchmarking reflects bottom-up US-GAAP multiples across {f.get('valid_peer_count', 'N/A')} "
                "verified public comparables; target revenue/margin was not completely disclosed."
            )
        if "top_ranked_peer_ticker" in f:
            parts.append(
                f"{f['top_ranked_peer_ticker']} ranked highest on composite screening fit "
                f"(score {f.get('top_ranked_peer_score', 'N/A')})."
            )
        return " ".join(parts)

    if section_id == "key_risks_and_caveats":
        parts = []
        if "target_customer_concentration_pct" in f and "customer_concentration" in fact_pack.required_risk_topics:
            parts.append(
                f"High customer concentration ({f['target_customer_concentration_pct']} from largest customer) "
                "requires contract diligence."
            )
        if "high_leverage_distressed" in fact_pack.required_risk_topics:
            parts.append(
                f"Elevated Net Debt ({f.get('target_net_debt', 'N/A')}) relative to implied EV "
                f"({f.get('implied_ev_low', 'N/A')}) highlights leverage and potential common equity impairment risk."
            )
        if "lmm_size_ratio_pct" in f:
            parts.append(
                f"Target median-based EV represents {f['lmm_size_ratio_pct']} of the smallest public peer "
                f"({f.get('smallest_peer_ev', 'N/A')}); public multiples are indicative only with private scale dispersion."
            )
        if "small_peer_count" in fact_pack.required_risk_topics:
            parts.append(
                f"Small comparable peer cohort ({f.get('valid_peer_count', 'N/A')} peers) widens dispersion."
            )
        if "excluded_or_failed_peers" in fact_pack.required_risk_topics:
            parts.append(
                f"Excluded/failed candidate peers ({f.get('failed_peer_count', '0')}) are disclosed separately."
            )
        if "equity_method_exposure" in fact_pack.required_risk_topics:
            parts.append("Disclosed equity-method affiliate exposure requires manual review.")
        if "nci_material" in fact_pack.required_risk_topics:
            parts.append("Material non-controlling interest (NCI) balances exist in comparable multiples.")
        if fact_pack.inconsistencies:
            parts.append("Recorded inconsistencies: " + "; ".join(fact_pack.inconsistencies) + ".")
        if not parts:
            parts.append(
                "Outputs are indicative trading-multiple benchmarks only (not a fairness opinion or formal appraisal)."
            )
        return " ".join(parts)

    raise KeyError(f"Unknown report section_id={section_id!r}")


def format_section_bullets(section_bodies: dict[str, str]) -> str:
    """Assemble the 3 fixed Section 0 slots in canonical report order."""
    lines = ["### 0. Executive Commentary & Valuation Positioning"]
    for spec in SECTION_SPECS:
        body = (section_bodies.get(spec.section_id) or "").strip()
        if body:
            lines.append(f"- **{spec.title}:** {body}")
    return "\n".join(lines) if len(lines) > 1 else ""
