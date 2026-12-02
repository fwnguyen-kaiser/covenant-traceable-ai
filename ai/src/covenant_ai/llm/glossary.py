"""Hand-written institutional IB methodology glossary for grounded LLM sections and fallbacks."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class GlossaryEntry:
    """Authoritative methodological definition injected into prompts and fallbacks."""

    key: str
    title: str
    definition: str


METHODOLOGY_GLOSSARY: dict[str, GlossaryEntry] = {
    "median_based_ev": GlossaryEntry(
        key="median_based_ev",
        title="Median-Based EV vs. Arithmetic Range Midpoint",
        definition=(
            "Primary point estimate equals Target Normalized EBITDA multiplied by the peer cohort median EV/EBITDA "
            "multiple, reported separately from the arithmetic range midpoint ((P25 EV + P75 EV) / 2)."
        ),
    ),
    "interquartile_range": GlossaryEntry(
        key="interquartile_range",
        title="Interquartile Valuation Band (P25-P75)",
        definition=(
            "Primary EV/EBITDA and secondary EV/Sales bands span the 25th percentile (P25) to 75th percentile (P75) "
            "using linear quartile interpolation across valid comparable issuers."
        ),
    ),
    "tukey_iqr_outliers": GlossaryEntry(
        key="tukey_iqr_outliers",
        title="Tukey 1.5xIQR Statistical Outliers vs. Quartiles",
        definition=(
            "Statistical outliers are flagged using Tukey 1.5xIQR fences ([Q1 - 1.5*IQR, Q3 + 1.5*IQR]). "
            "Sensitivity excluding statistical outliers is disclosed alongside the preserved base cohort."
        ),
    ),
    "gaap_bottom_up_ebitda": GlossaryEntry(
        key="gaap_bottom_up_ebitda",
        title="Bottom-Up US-GAAP Peer EBITDA",
        definition=(
            "Public peer EBITDA uses consolidated bottom-up US-GAAP (Income from Continuing Operations + Net Interest "
            "Expense + Income Tax + D&A), never management-reported Adjusted EBITDA."
        ),
    ),
    "target_normalization": GlossaryEntry(
        key="target_normalization",
        title="Target EBITDA Normalization",
        definition=(
            "Only evidenced owner compensation, discretionary, rent, or non-recurring items in EbitdaAdjustmentSchedule "
            "adjust target Reported EBITDA to Normalized EBITDA; undocumented adjustments default to $0.00."
        ),
    ),
    "cover_date_market_cap": GlossaryEntry(
        key="cover_date_market_cap",
        title="Filing Cover-Date Market Capitalization",
        definition=(
            "Peer Market Cap pairs SEC cover-page EntityCommonStockSharesOutstanding with the exact same-date closing "
            "share price (or verified prior trading session on US market holidays)."
        ),
    ),
    "lmm_private_caveat": GlossaryEntry(
        key="lmm_private_caveat",
        title="Indicative Scope & Private-Company Dispersion",
        definition=(
            "Public trading multiples serve strictly as indicative benchmarks rather than a fairness opinion or formal "
            "appraisal, and no hard-coded private-company liquidity or size discount is applied to the base multiples."
        ),
    ),
}


def render_glossary_xml(keys: Sequence[str] | None = None) -> str:
    """Format selected methodology glossary definitions cleanly inside <glossary> XML tags."""
    selected = list(keys) if keys is not None else list(METHODOLOGY_GLOSSARY.keys())
    entries = [METHODOLOGY_GLOSSARY[k] for k in selected if k in METHODOLOGY_GLOSSARY]
    if not entries:
        return ""
    lines = ["<glossary>"]
    for entry in entries:
        lines.append(f'  <term id="{entry.key}" title="{entry.title}">{entry.definition}</term>')
    lines.append("</glossary>")
    return "\n".join(lines)
