"""Typed client valuation deliverable builder and deterministic Markdown renderer."""
from __future__ import annotations

import hashlib
import re
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from covenant_ai.domain.models import AdjustmentCategory
from covenant_ai.domain.evidence import MethodologyVersion
from covenant_ai.domain.valuation import BASE_LIMITATIONS

CLIENT_RENDERER_VERSION = "client-md-v2"
CLIENT_VALUATION_BASIS = "Indicative Public Comparable Valuation (Non-Binding)"

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_WIN_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|\\\\)[^\s,;\"')\]>]+")
_POSIX_PATH_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s(\"'\[=]))/(?:tmp|app|var|etc|home|Users|mnt|opt|srv|root|proc|dev)/[^\s,;\"')\]>]+"
)
_CACHE_PATH_RE = re.compile(r"(?:\.edgar_cache|[A-Za-z0-9_.-]*cache[/\\])[^\s,;\"')\]>]+", re.IGNORECASE)
_DSN_RE = re.compile(r"postgres(?:ql)?(?:\+psycopg)?://[^\s,;\"')\]>]+", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_TRACEBACK_RE = re.compile(r"(traceback \(most recent call last\)|file \".*?\", line \d+|psycopg\.|sqlalchemy\.|pydantic\.)", re.IGNORECASE)


class ClientCapitalBridge(BaseModel):
    """Typed client-safe target capital structure and equity bridge summary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    total_debt: Decimal | None = None
    cash: Decimal | None = None
    net_debt: Decimal | None = None
    debt_like_items: Decimal | None = None
    lease_liabilities: Decimal | None = None
    preferred_equity: Decimal | None = None
    minority_interest: Decimal | None = None
    pension_liabilities: Decimal | None = None
    working_capital_adjustment: Decimal | None = None
    net_deductions: Decimal | None = None
    ev_only: bool
    distressed_leverage_warning: bool = False


class ClientAdjustmentItem(BaseModel):
    """Typed client-safe EBITDA normalization line item (excludes raw quotes/internal notes)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    category: str
    description: str
    amount: Decimal


class ClientValuationRange(BaseModel):
    """Typed implied valuation range distinguishing median-based EV from arithmetic midpoint."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metric_label: str
    p25_low: Decimal
    median_based_mid: Decimal
    p75_high: Decimal
    arithmetic_midpoint: Decimal | None = None


class ClientMultipleStats(BaseModel):
    """Typed peer cohort benchmark multiple statistics."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metric_label: str
    min_val: Decimal | None = None
    p25_val: Decimal | None = None
    median_val: Decimal | None = None
    mean_val: Decimal | None = None
    p75_val: Decimal | None = None
    max_val: Decimal | None = None


class ClientPeerRow(BaseModel):
    """Typed comparable public peer row with public SEC/market-data citations only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ticker: str
    period_end: str
    filing_date: str
    market_cap_date: str
    ev_ebitda_multiple: Decimal
    ev_sales_multiple: Decimal | None = None
    public_notes: tuple[str, ...] = ()
    public_sources: tuple[str, ...] = ()


class ClientExcludedPeer(BaseModel):
    """Typed excluded comparable peer with plain-language screening explanation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ticker: str
    reason: str


class ClientComparabilitySummary(BaseModel):
    """Typed as-of date and filing period comparability governance summary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    valuation_as_of_date: str
    period_end_span: str | None = None
    filing_date_span: str | None = None
    price_date_span: str | None = None
    price_date_spread_days: int | None = None


class ClientValuationReport(BaseModel):
    """Strict allowlisted client deliverable model; forbids unknown or internal fields."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    renderer_version: str = CLIENT_RENDERER_VERSION
    method_version: str
    company_name: str
    industry_label: str
    geography: str
    period_label: str
    basis: str = CLIENT_VALUATION_BASIS
    outcome_code: str
    approved_fact_codes: tuple[str, ...] = ()
    revenue: Decimal | None = None
    reported_ebitda: Decimal | None = None
    normalized_ebitda: Decimal | None = None
    total_adjustments: Decimal = Decimal("0")
    adjustments: tuple[ClientAdjustmentItem, ...] = ()
    ev_ebitda_range: ClientValuationRange
    equity_ev_ebitda_range: ClientValuationRange | None = None
    ev_sales_range: ClientValuationRange | None = None
    equity_ev_sales_range: ClientValuationRange | None = None
    capital_bridge: ClientCapitalBridge
    peer_stats: tuple[ClientMultipleStats, ...] = ()
    peers: tuple[ClientPeerRow, ...] = ()
    excluded_peers: tuple[ClientExcludedPeer, ...] = ()
    comparability: ClientComparabilitySummary | None = None
    material_limitations: tuple[str, ...] = ()
    unresolved_disclosures: tuple[str, ...] = ()
    audit_status_summary: str


def content_sha256_hash(content_md: str) -> str:
    """Compute canonical prefixed SHA-256 digest of exact UTF-8 Markdown deliverable bytes."""
    return "sha256:" + hashlib.sha256(content_md.encode("utf-8")).hexdigest()


def _to_decimal_or_none(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    return Decimal(str(value))


def _fmt_money_or_missing(value: Decimal | None) -> str:
    if value is None:
        return "Missing / Not Provided"
    return f"${Decimal(str(value)):,.2f}"


def _fmt_signed_money(value: Decimal) -> str:
    d = Decimal(str(value))
    if d > Decimal("0"):
        return f"+${d:,.2f}"
    if d < Decimal("0"):
        return f"-${abs(d):,.2f}"
    return "$0.00"


def _fmt_multiple(value: Decimal | None) -> str:
    if value is None:
        return "N/A"
    return f"{Decimal(str(value)):.2f}x"


def _sanitize_client_text(value: Any, *, max_len: int = 240, fallback: str = "") -> str:
    """Strip host paths, emails, UUIDs, credentials, and control chars from client text."""
    text = _CONTROL_CHARS_RE.sub(" ", str(value or "")).strip()
    if not text or _TRACEBACK_RE.search(text):
        return fallback
    text = _DSN_RE.sub("[redacted]", text)
    text = _WIN_PATH_RE.sub("[redacted]", text)
    text = _POSIX_PATH_RE.sub("[redacted]", text)
    text = _CACHE_PATH_RE.sub("[redacted]", text)
    text = _EMAIL_RE.sub("[redacted]", text)
    text = _UUID_RE.sub("[redacted]", text)
    text = " ".join(text.split())
    if not text or text == "[redacted]":
        return fallback
    if len(text) > max_len:
        text = text[: max_len - 3].rstrip() + "..."
    # External Markdown viewers may interpret HTML, image URLs and table separators.
    return re.sub(r"([\\\[\]<>|*_!~\x60])", r"\\\1", text)


def _iso_date(value: Any) -> str:
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        return "Unrecorded"


def _date_span(values: Any) -> str | None:
    if isinstance(values, (list, tuple)) and len(values) == 2:
        return f"{_iso_date(values[0])} to {_iso_date(values[1])}"
    return None


def _ticker(value: Any) -> str:
    symbol = str(value).upper()
    return symbol if re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,9}", symbol) else "Unrecorded"


def _sanitize_exclusion_reason(raw_reason: Any) -> str:
    """Map screening/failure entries into plain-language client-safe exclusion notes."""
    if isinstance(raw_reason, dict):
        msg = raw_reason.get("message") or raw_reason.get("reason") or raw_reason.get("code") or ""
    else:
        msg = str(raw_reason or "")
    lower = msg.lower()
    if any(tok in lower for tok in ("20-f", "foreign", "adr")):
        return "Excluded: Foreign or non-US Form 10-K filing outside peer eligibility criteria."
    if "warrant" in lower:
        return "Excluded: Non-operating equity / warrant instrument outside common equity peer scope."
    if "100m" in lower or "minimum ev" in lower or "enterprise value below" in lower:
        return "Excluded: Below minimum public comparable enterprise value size floor."
    if "negative" in lower and "ebitda" in lower:
        return "Excluded: Non-positive consolidated EBITDA prevents meaningful multiple comparison."
    if any(tok in lower for tok in ("http", "timeout", "connection", "traceback", "psycopg", "edgar", "yahoo", "cache")):
        if "market cap" in lower or "price" in lower:
            return "Excluded: Point-in-time market capitalization pricing data was unavailable."
        return "Excluded: Required public SEC filing data was incomplete or unavailable."
    return "Excluded during peer comparability and financial quality screening."


def _format_period_label(profile: dict[str, Any], target_period: str) -> str:
    fy = profile.get("target_fiscal_year")
    pe = profile.get("period_end_date")
    if target_period == "FY" and re.fullmatch(r"[0-9]{4}", str(fy)):
        return f"FY{fy}"
    if target_period == "LTM" and pe:
        return f"LTM ending {_iso_date(pe)}"
    return target_period if target_period in {"FY", "LTM"} else "Unrecorded"


def _build_range(
    label: str,
    low: Any,
    mid: Any,
    high: Any,
    arith: Any = None,
) -> ClientValuationRange | None:
    d_low = _to_decimal_or_none(low)
    d_mid = _to_decimal_or_none(mid)
    d_high = _to_decimal_or_none(high)
    if d_low is None or d_mid is None or d_high is None:
        return None
    d_arith = _to_decimal_or_none(arith)
    if d_arith is None:
        d_arith = (d_low + d_high) / Decimal("2")
    return ClientValuationRange(
        metric_label=label,
        p25_low=d_low,
        median_based_mid=d_mid,
        p75_high=d_high,
        arithmetic_midpoint=d_arith,
    )


def _peer_evidence(packet: dict, ticker: str) -> tuple[str, str, str, tuple[str, ...]]:
    """Use the exact frozen origin selection from the valuation bridge."""
    selected = packet.get("lineage", {}).get("ev_mid", {}).get("peer_snapshot_ids", {})
    ids = set(selected.get(ticker, []))
    dates = {}
    refs = set()
    for point in packet.get("sources") or []:
        if point.get("peer_ticker") != ticker or (selected and point.get("snapshot_id") not in ids):
            continue
        ref = point.get("source_ref") or ""
        source_type = str(point.get("source_type", "")).lower()
        if source_type in {"sec_filing", "market_data"} and re.search(r"\b(SEC|10-K|10-Q)\b", ref):
            for accession in re.findall(r"\b(?:accn:|FY:|prior:|accession )([0-9]{10}-[0-9]{2}-[0-9]{6})\b", ref):
                refs.add(f"SEC accession {accession}")
        end = _iso_date(point.get("period_end"))
        if point.get("metric") == "income_continuing_ops":
            dates["period_end"] = end
            filed = re.search(r"\bfiled:(\d{4}-\d{2}-\d{2})\b", ref)
            dates["filing_date"] = _iso_date(point.get("filing_date") or (filed and filed[1]))
        if point.get("metric") == "market_cap":
            dates["market_cap_date"] = end
            if source_type == "market_data" and end != "Unrecorded" and (
                f"Yahoo Finance chart API daily close; ticker={ticker}; date={end};" in ref
            ):
                refs.add(f"Yahoo Finance daily close on {end}")
    if not selected:
        for peer in packet.get("peer_financials") or []:
            if peer.get("ticker") == ticker:
                for key in ("period_end", "filing_date", "market_cap_date"):
                    dates.setdefault(key, _iso_date(peer.get(key)))
    return (
        dates.get("period_end", "Unrecorded"),
        dates.get("filing_date", "Unrecorded"),
        dates.get("market_cap_date", "Unrecorded"),
        tuple(sorted(refs)),
    )


_RISKS = {
    "nci_material": "Material noncontrolling interests affect comparability of enterprise values.",
    "nci_unassessable": "Noncontrolling interests could not be assessed for materiality.",
    "equity_method_exposure": "Equity-method exposure can affect peer multiples. No automatic EBIT or EV adjustment was made.",
    "equity_method_asymmetric_disclosure": "Evidence covers only one side of equity-method activity, limiting comparability.",
    "small_peer_count": "The small peer group makes the estimated range less reliable.",
    "excluded_or_failed_peers": "Some candidates were excluded, reducing benchmark coverage.",
    "equity_inputs_missing": "Equity value requires evidence for both debt and cash.",
    "statistical_outliers_present": "Statistical outliers are retained and may widen the range.",
    "price_date_spread_wide": "Peer prices span different market conditions, limiting comparability.",
    "stale_market_cap": "Some share prices predate the valuation by a material interval.",
    "lmm_size_spread": "The target is smaller than the public cohort. Scale and liquidity differences can overstate value.",
    "customer_concentration": "Customer concentration exposes earnings to the loss of a major customer.",
    "safe_fallback_triggered": "Automated commentary failed verification. Rely on the documented inputs and computed results.",
}
_RISKS["equity_method_disclosed"] = _RISKS["equity_method_exposure"]

# Older snapshots carry display strings. Publish only the corresponding fixed explanation.
_LIMITATIONS = {
    "Target revenue was not supplied": "Revenue was unavailable for an EV/Sales estimate.",
    "Peer group has fewer than ": _RISKS["small_peer_count"],
    "Tukey statistical outlier": _RISKS["statistical_outliers_present"],
    "Non-outlier observations": "Quartile flags identify observations outside the middle half of the cohort.",
    "Market Cap Comparability Warning": _RISKS["price_date_spread_wide"],
    "Stale Market Data Warning": _RISKS["stale_market_cap"],
    "Look-Ahead Guard": "Peers with later evidence were excluded to preserve the valuation date.",
    "Equity value is unavailable": _RISKS["equity_inputs_missing"],
    "Target Equity Bridge assumes": "The bridge assumes normalized working capital and omits undocumented optional claims.",
    "Distressed Capital Structure": "Bridge deductions impair common equity across the entire range.",
    "High Leverage Warning": "Bridge deductions impair common equity at the lower bound.",
    "Peer cover-date prices span ": "Peer prices use individual cover dates, limiting price comparability.",
    "LMM Size-Tier Spread Note": _RISKS["lmm_size_spread"],
    "Customer Concentration Risk": _RISKS["customer_concentration"],
    "Target Revenue Model:": "Differences in revenue models may affect multiple comparability.",
    "Target Capital Intensity:": "EBITDA excludes capital spending required to maintain operations.",
    "Hybrid LLM narrative failed self-audit": _RISKS["safe_fallback_triggered"],
}


def _disclosures(packet: dict, resolutions: dict[str, str]) -> tuple[list[str], list[str]]:
    valuation = packet["valuation"]
    published: list[str] = []
    unknown: list[str] = []

    def add(label: str, explanation: str | None) -> None:
        if not explanation:
            unknown.append(label)
            explanation = resolutions.get(label)
            if label in resolutions:
                if not isinstance(explanation, str) or not 1 <= len(explanation.strip()) <= 500:
                    raise ValueError("Client disclosures must contain 1 to 500 characters.")
                explanation = _sanitize_client_text(explanation, max_len=500)
                if not explanation or "redacted" in explanation.lower() or re.search(r"https?://|www\.", explanation, re.I):
                    raise ValueError("Replace private details with a client-facing explanation.")
        if explanation and explanation not in published:
            published.append(explanation)

    for i, code in enumerate(valuation.get("risk_codes") or [], 1):
        add(f"Risk {i}", _RISKS.get(code))
    duplicate_notes = set()
    for ticker, flags in sorted((valuation.get("peer_flags") or {}).items()):
        for i, (code, note) in enumerate(sorted(flags.items()), 1):
            duplicate_notes.add(f"{ticker}: {note}")
            add(f"{_ticker(ticker)} flag {i}", _RISKS.get(code))
    for group, items in (
        ("Limitation", valuation.get("limitations")),
        ("Inconsistency", packet.get("inconsistencies")),
    ):
        for i, note in enumerate(items or [], 1):
            if note in duplicate_notes:
                continue
            explanation = next((v for k, v in _LIMITATIONS.items() if str(note).startswith(k)), None)
            add(f"{group} {i}", note if note in BASE_LIMITATIONS else explanation)
    findings = packet.get("audit_findings") or []
    for i, finding in enumerate(findings, 1):
        rule = str(finding.get("rule", "")) if isinstance(finding, dict) else ""
        if rule == "recorded_inconsistencies" and packet.get("inconsistencies"):
            continue
        add(f"Audit finding {i}", _RISKS.get(rule.removeprefix("missing_")))
    if packet.get("audit_verdict") == "warn" and not (findings or packet.get("inconsistencies")):
        add("Audit warning", None)
    if set(resolutions) - set(unknown):
        raise ValueError("Client disclosures do not match the frozen findings.")
    return published, [label for label in unknown if label not in resolutions]


def build_client_valuation_report(packet: dict[str, Any], disclosures: dict[str, str] | None = None) -> ClientValuationReport:
    """Construct a strict typed ClientValuationReport strictly from allowlisted review_packet fields."""
    if not isinstance(packet, dict):
        raise ValueError("Frozen review packet must be a mapping.")
    val = packet.get("valuation")
    if not isinstance(val, dict) or val.get("ev_low") is None or val.get("ev_mid") is None or val.get("ev_high") is None:
        raise ValueError("Valuation summary metrics are missing from frozen review packet.")

    profile = packet.get("company_profile") if isinstance(packet.get("company_profile"), dict) else {}
    schedule = packet.get("adjustment_schedule")
    if not isinstance(schedule, dict):
        schedule = profile.get("adjustment_schedule") if isinstance(profile.get("adjustment_schedule"), dict) else {}

    target_period = str(packet.get("target_period") or val.get("ebitda_period") or profile.get("ebitda_period") or "Unrecorded")
    period_label = _format_period_label(profile, target_period)
    company_name = _sanitize_client_text(profile.get("company_name"), max_len=120, fallback="Target Company")
    geography = _sanitize_client_text(profile.get("geography"), max_len=80, fallback="Unrecorded")
    industry_label = _sanitize_client_text(str(profile.get("industry") or "Unrecorded").replace("_", " ").title())
    method = packet.get("method_version")
    method_version = method if method in tuple(MethodologyVersion) else "Unrecorded"

    revenue = _to_decimal_or_none(profile.get("revenue"))
    normalized_ebitda = _to_decimal_or_none(
        schedule.get("normalized_ebitda")
        if schedule.get("normalized_ebitda") is not None
        else (packet.get("target_ebitda") if packet.get("target_ebitda") is not None else profile.get("ebitda"))
    )
    reported_ebitda = _to_decimal_or_none(
        schedule.get("reported_ebitda")
        if schedule.get("reported_ebitda") is not None
        else profile.get("reported_ebitda")
    )

    adj_items: list[ClientAdjustmentItem] = []
    raw_items = schedule.get("line_items") if isinstance(schedule.get("line_items"), list) else []
    if raw_items:
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            amt = _to_decimal_or_none(item.get("amount"))
            if amt is None:
                continue
            cat = item.get("category", "other")
            if cat not in set(AdjustmentCategory):
                cat = "other"
            desc = cat.replace("_", " ").capitalize()
            adj_items.append(ClientAdjustmentItem(category=cat, description=desc, amount=amt))
    else:
        for field_name, cat_name, label in (
            ("owner_compensation_adjustment", "owner_compensation", "Owner Compensation Adjustment"),
            ("discretionary_expenses", "discretionary_expenses", "Discretionary Expenses"),
            ("rent_adjustment", "related_party_rent", "Related-Party Rent Adjustment"),
            ("non_recurring_charges", "non_recurring_charges", "Non-Recurring Charges"),
        ):
            amt = _to_decimal_or_none(schedule.get(field_name))
            if amt is not None and amt != Decimal("0"):
                adj_items.append(ClientAdjustmentItem(category=cat_name, description=label, amount=amt))
        nri = _to_decimal_or_none(schedule.get("non_recurring_income"))
        if nri is not None and nri != Decimal("0"):
            adj_items.append(
                ClientAdjustmentItem(
                    category="non_recurring_income",
                    description="Non-Recurring Income Deduction",
                    amount=-abs(nri),
                )
            )

    total_adj = _to_decimal_or_none(schedule.get("total_adjustments"))
    if total_adj is None:
        total_adj = sum((it.amount for it in adj_items), Decimal("0"))

    ev_ebitda_range = _build_range(
        "Primary EV/EBITDA",
        val.get("ev_low"),
        val.get("ev_mid"),
        val.get("ev_high"),
        val.get("ev_arithmetic_midpoint"),
    )
    if ev_ebitda_range is None:
        raise ValueError("The frozen enterprise value range is incomplete.")

    equity_bridge = val.get("target_equity_bridge") if isinstance(val.get("target_equity_bridge"), dict) else {}
    total_debt = _to_decimal_or_none(
        equity_bridge["total_debt"] if "total_debt" in equity_bridge else profile.get("total_debt")
    )
    cash = _to_decimal_or_none(
        equity_bridge["cash"] if "cash" in equity_bridge else profile.get("cash")
    )
    equity_ev_ebitda_range = None
    if total_debt is not None and cash is not None:
        equity_ev_ebitda_range = _build_range(
            "Implied Equity Value (EV/EBITDA)",
            val.get("equity_low"),
            val.get("equity_mid"),
            val.get("equity_high"),
            val.get("equity_arithmetic_midpoint"),
        )
    ev_only = total_debt is None or cash is None or equity_ev_ebitda_range is None

    net_debt = _to_decimal_or_none(val.get("target_net_debt"))
    if net_debt is None and total_debt is not None and cash is not None:
        net_debt = total_debt - cash
    net_deductions = _to_decimal_or_none(equity_bridge.get("net_deductions"))
    if net_deductions is None:
        net_deductions = net_debt
    distressed = bool(
        not ev_only
        and net_deductions is not None
        and net_deductions > Decimal("0")
        and ev_ebitda_range.p25_low > Decimal("0")
        and net_deductions >= ev_ebitda_range.p25_low
    )

    capital_bridge = ClientCapitalBridge(
        total_debt=total_debt,
        cash=cash,
        net_debt=net_debt,
        debt_like_items=_to_decimal_or_none(equity_bridge.get("debt_like_items") if equity_bridge else profile.get("debt_like_items")),
        lease_liabilities=_to_decimal_or_none(equity_bridge.get("lease_liabilities") if equity_bridge else profile.get("lease_liabilities")),
        preferred_equity=_to_decimal_or_none(equity_bridge.get("preferred_equity") if equity_bridge else profile.get("preferred_equity")),
        minority_interest=_to_decimal_or_none(equity_bridge.get("minority_interest") if equity_bridge else profile.get("minority_interest")),
        pension_liabilities=_to_decimal_or_none(equity_bridge.get("pension_liabilities") if equity_bridge else profile.get("pension_liabilities")),
        working_capital_adjustment=_to_decimal_or_none(
            equity_bridge.get("working_capital_adjustment") if equity_bridge else profile.get("working_capital_adjustment")
        ),
        net_deductions=net_deductions,
        ev_only=ev_only,
        distressed_leverage_warning=distressed,
    )

    implied_sales = val.get("implied_ev_by_sales") if isinstance(val.get("implied_ev_by_sales"), dict) else {}
    ev_sales_range = (
        _build_range(
            "Secondary Benchmark (EV/Sales)",
            implied_sales.get("ev_low"),
            implied_sales.get("ev_mid"),
            implied_sales.get("ev_high"),
            implied_sales.get("ev_arithmetic_midpoint"),
        )
        if implied_sales
        else None
    )
    equity_ev_sales_range = (
        _build_range(
            "Implied Equity Value (EV/Sales)",
            implied_sales.get("equity_low"),
            implied_sales.get("equity_mid"),
            implied_sales.get("equity_high"),
            implied_sales.get("equity_arithmetic_midpoint"),
        )
        if implied_sales and not ev_only
        else None
    )

    multiples_used = val.get("multiples_used") if isinstance(val.get("multiples_used"), dict) else {}
    sales_multiples = val.get("sales_multiples_used") if isinstance(val.get("sales_multiples_used"), dict) else {}
    outlier_flags = val.get("outlier_flags") if isinstance(val.get("outlier_flags"), dict) else {}
    stat_flags = val.get("statistical_outlier_flags") if isinstance(val.get("statistical_outlier_flags"), dict) else {}
    quartile_flags = val.get("quartile_flags") if isinstance(val.get("quartile_flags"), dict) else {}
    peer_flags = val.get("peer_flags") if isinstance(val.get("peer_flags"), dict) else {}

    peer_rows: list[ClientPeerRow] = []
    for raw_ticker, raw_mult in sorted(multiples_used.items()):
        ticker = str(raw_ticker).upper()
        mult = _to_decimal_or_none(raw_mult)
        if mult is None:
            continue
        sm = _to_decimal_or_none(sales_multiples.get(raw_ticker) if raw_ticker in sales_multiples else sales_multiples.get(ticker))
        notes: list[str] = []
        if stat_flags.get(ticker):
            notes.append("Statistical outlier retained in benchmark.")
        if quartile_flags.get(ticker):
            notes.append("Outside the interquartile range.")
        if not notes and outlier_flags.get(ticker):
            notes.append("Flagged multiple retained in benchmark.")
        for code in sorted(peer_flags.get(ticker) or {}):
            if code in _RISKS:
                notes.append(_RISKS[code])
        pe_s, fd_s, mc_s, pub_sources = _peer_evidence(packet, ticker)
        peer_rows.append(
            ClientPeerRow(
                ticker=_ticker(ticker),
                period_end=pe_s,
                filing_date=fd_s,
                market_cap_date=mc_s,
                ev_ebitda_multiple=mult,
                ev_sales_multiple=sm,
                public_notes=tuple(n for n in notes if n),
                public_sources=pub_sources,
            )
        )

    raw_stats = val.get("peer_stats") if isinstance(val.get("peer_stats"), dict) else {}
    peer_stats: list[ClientMultipleStats] = []
    for stat_key, stat_label in (("ev_ebitda", "EV / EBITDA"), ("ev_sales", "EV / Sales")):
        entry = raw_stats.get(stat_key)
        if isinstance(entry, dict):
            peer_stats.append(
                ClientMultipleStats(
                    metric_label=stat_label,
                    min_val=_to_decimal_or_none(entry.get("min")),
                    p25_val=_to_decimal_or_none(entry.get("p25")),
                    median_val=_to_decimal_or_none(entry.get("median")),
                    mean_val=_to_decimal_or_none(entry.get("mean")),
                    p75_val=_to_decimal_or_none(entry.get("p75")),
                    max_val=_to_decimal_or_none(entry.get("max")),
                )
            )

    excluded: list[ClientExcludedPeer] = []
    seen_excluded: set[str] = set()
    screening_failures = packet.get("screening_failures") if isinstance(packet.get("screening_failures"), dict) else {}
    failed_peers = packet.get("failed_peers") if isinstance(packet.get("failed_peers"), dict) else {}
    excluded_peers = val.get("excluded_peers") or {}
    for raw_t, raw_r in sorted({**excluded_peers, **screening_failures, **failed_peers}.items()):
        t = str(raw_t).upper()
        if not t or t in seen_excluded:
            continue
        seen_excluded.add(t)
        excluded.append(ClientExcludedPeer(ticker=_ticker(t), reason=_sanitize_exclusion_reason(raw_r)))

    comp = val.get("data_comparability") if isinstance(val.get("data_comparability"), dict) else {}
    comparability = None
    if comp:
        pe_rng = comp.get("period_end_range")
        fd_rng = comp.get("filing_date_range")
        mc_rng = comp.get("price_date_range")
        comparability = ClientComparabilitySummary(
            valuation_as_of_date=_iso_date(comp.get("valuation_as_of_date") or val.get("valuation_as_of_date")),
            period_end_span=_date_span(pe_rng),
            filing_date_span=_date_span(fd_rng),
            price_date_span=_date_span(mc_rng),
            price_date_spread_days=int(comp["price_date_spread_days"]) if comp.get("price_date_spread_days") is not None else None,
        )

    limitations, unresolved = _disclosures(packet, disclosures or {})

    fact_codes: list[str] = []
    if ev_only:
        fact_codes.append("R01")
    else:
        fact_codes.append("C01_EQUITY_BRIDGE_COMPLETE")
    if distressed:
        fact_codes.append("R03")
    if len(peer_rows) < 5:
        fact_codes.append("R07")
    if excluded:
        fact_codes.append("R08")
    verdict = str(packet.get("audit_verdict") or "").lower()
    if verdict == "pass":
        audit_summary = "Quantitative integrity and comparability checks passed."
        fact_codes.append("A01_PASS")
    elif verdict == "warn":
        audit_summary = "Indicative valuation includes disclosed data completeness or comparability limitations noted below."
        fact_codes.append("R09")
    else:
        audit_summary = "Quantitative review recorded material limitations disclosed below."
        fact_codes.append("R09")

    return ClientValuationReport(
        renderer_version=CLIENT_RENDERER_VERSION,
        method_version=method_version,
        company_name=company_name,
        industry_label=industry_label,
        geography=geography,
        period_label=period_label,
        outcome_code="EV_ONLY_INCOMPLETE_BRIDGE" if ev_only else "COMPLETE_EQUITY_BRIDGE",
        approved_fact_codes=tuple(fact_codes),
        revenue=revenue,
        reported_ebitda=reported_ebitda,
        normalized_ebitda=normalized_ebitda,
        total_adjustments=total_adj,
        adjustments=tuple(adj_items),
        ev_ebitda_range=ev_ebitda_range,
        equity_ev_ebitda_range=equity_ev_ebitda_range,
        ev_sales_range=ev_sales_range,
        equity_ev_sales_range=equity_ev_sales_range,
        capital_bridge=capital_bridge,
        peer_stats=tuple(peer_stats),
        peers=tuple(peer_rows),
        excluded_peers=tuple(excluded),
        comparability=comparability,
        material_limitations=tuple(limitations),
        unresolved_disclosures=tuple(unresolved),
        audit_status_summary="Material disclosures pending review." if unresolved else audit_summary,
    )


def render_client_markdown(report: ClientValuationReport) -> str:
    """Render deterministic client-ready Markdown strictly from a validated ClientValuationReport."""
    ev_r = report.ev_ebitda_range
    eq_r = report.equity_ev_ebitda_range
    cb = report.capital_bridge

    lines: list[str] = [
        f"# Client Indicative Valuation Report — {report.company_name} ({report.period_label})",
        "",
        f"- **Valuation Basis**: {report.basis}",
        f"- **Sector / Geography**: {report.industry_label} | {report.geography}",
        f"- **Methodology Version**: {report.method_version} (Deliverable Renderer: {report.renderer_version})",
        f"- **Review Outcome**: {report.audit_status_summary}",
        "",
        "## 1. Valuation Summary",
        (
            f"- **Primary Metric (EV/EBITDA)**: P25–P75 Enterprise Value Range **{_fmt_money_or_missing(ev_r.p25_low)}** – "
            f"**{_fmt_money_or_missing(ev_r.p75_high)}** | **Median-Based EV**: **{_fmt_money_or_missing(ev_r.median_based_mid)}** | "
            f"Arithmetic Range Midpoint ((Low+High)/2): {_fmt_money_or_missing(ev_r.arithmetic_midpoint)}"
        ),
    ]

    if eq_r is not None and not cb.ev_only:
        lines.append(
            f"- **Implied Equity Value (Post-Bridge)**: P25–P75 Equity Value Range **{_fmt_money_or_missing(eq_r.p25_low)}** – "
            f"**{_fmt_money_or_missing(eq_r.p75_high)}** | **Median-Based Equity Value**: **{_fmt_money_or_missing(eq_r.median_based_mid)}** | "
            f"Arithmetic Range Midpoint ((Low+High)/2): {_fmt_money_or_missing(eq_r.arithmetic_midpoint)}"
        )
    elif cb.total_debt is not None and cb.cash is not None:
        lines.append("- **Enterprise Value Only**. The frozen equity range is unrecorded.")
    else:
        lines.append(
            "- **Valuation Scope Limitation (Enterprise Value Only)**: Implied Equity Value is not presented because "
            f"Target Total Debt ({_fmt_money_or_missing(cb.total_debt)}) and/or Cash ({_fmt_money_or_missing(cb.cash)}) is Missing / Not Provided."
        )

    if cb.distressed_leverage_warning:
        lines.append(
            f"- **Capital Structure Caution**: Net bridge deductions ({_fmt_money_or_missing(cb.net_deductions)}) meet or exceed lower-bound implied Enterprise Value."
        )

    if report.ev_sales_range is not None:
        sr = report.ev_sales_range
        lines.append(
            f"- **Secondary Benchmark (EV/Sales)**: P25–P75 EV Range **{_fmt_money_or_missing(sr.p25_low)}** – "
            f"**{_fmt_money_or_missing(sr.p75_high)}** | **Median-Based EV (EV/Sales)**: **{_fmt_money_or_missing(sr.median_based_mid)}** | "
            f"Arithmetic Range Midpoint ((Low+High)/2): {_fmt_money_or_missing(sr.arithmetic_midpoint)}"
        )
        if report.equity_ev_sales_range is not None and not cb.ev_only:
            seq = report.equity_ev_sales_range
            lines.append(
                f"  *(EV/Sales Equity Range: {_fmt_money_or_missing(seq.p25_low)} – {_fmt_money_or_missing(seq.p75_high)} | "
                f"Median-Based Equity: {_fmt_money_or_missing(seq.median_based_mid)} | "
                f"Arithmetic Range Midpoint ((Low+High)/2): {_fmt_money_or_missing(seq.arithmetic_midpoint)})*"
            )

    lines.extend([
        "",
        "## 2. Target Financial Inputs & Capital Structure Bridge",
        f"- **Revenue ({report.period_label})**: {_fmt_money_or_missing(report.revenue)}",
        f"- **Reported EBITDA ({report.period_label})**: {_fmt_money_or_missing(report.reported_ebitda)}",
    ])
    if report.adjustments:
        lines.append("- **Documented EBITDA Normalizations**:")
        for adj in report.adjustments:
            lines.append(f"  - [{adj.category}] {adj.description}: {_fmt_signed_money(adj.amount)}")
        lines.append(f"- **Net EBITDA Adjustments**: {_fmt_signed_money(report.total_adjustments)}")
    else:
        lines.append("- **Net EBITDA Adjustments**: $0.00 (No adjustments documented)")
    lines.extend([
        f"- **Normalized EBITDA ({report.period_label})**: {_fmt_money_or_missing(report.normalized_ebitda)}",
        f"- **Target Total Debt**: {_fmt_money_or_missing(cb.total_debt)}",
        f"- **Target Cash**: {_fmt_money_or_missing(cb.cash)}",
    ])
    if cb.net_debt is not None:
        lines.append(f"- **Net Debt (Total Debt minus Cash)**: {_fmt_money_or_missing(cb.net_debt)}")
    for b_val, b_lbl in (
        (cb.debt_like_items, "Debt-Like Items"),
        (cb.lease_liabilities, "Lease Liabilities"),
        (cb.preferred_equity, "Preferred Equity"),
        (cb.minority_interest, "Minority Interest"),
        (cb.pension_liabilities, "Pension Liabilities"),
        (cb.working_capital_adjustment, "Working Capital Adjustment"),
    ):
        if b_val is not None:
            lines.append(f"- **{b_lbl}**: {_fmt_money_or_missing(b_val)}")
    if cb.net_deductions is not None and not cb.ev_only:
        lines.append(f"- **Total Net Bridge Deductions**: {_fmt_money_or_missing(cb.net_deductions)}")

    lines.extend([
        "",
        "## 3. Comparable Companies Analysis & Benchmark Statistics",
        "| Peer Ticker | Period End | SEC Filing Date | Market Cap Date | EV/EBITDA | EV/Sales | Notes |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ])
    for peer in report.peers:
        note_str = "; ".join(peer.public_notes) if peer.public_notes else "None"
        lines.append(
            f"| {peer.ticker} | {peer.period_end} | {peer.filing_date} | {peer.market_cap_date} | "
            f"{_fmt_multiple(peer.ev_ebitda_multiple)} | {_fmt_multiple(peer.ev_sales_multiple)} | {note_str} |"
        )

    if report.peer_stats:
        eb = next((s for s in report.peer_stats if s.metric_label == "EV / EBITDA"), None)
        sl = next((s for s in report.peer_stats if s.metric_label == "EV / Sales"), None)
        lines.extend([
            "",
            "| Statistic | EV / EBITDA | EV / Sales |",
            "| :--- | :--- | :--- |",
            f"| High (Max) | {_fmt_multiple(eb.max_val if eb else None)} | {_fmt_multiple(sl.max_val if sl else None)} |",
            f"| 75th Percentile (P75) | {_fmt_multiple(eb.p75_val if eb else None)} | {_fmt_multiple(sl.p75_val if sl else None)} |",
            f"| Median | {_fmt_multiple(eb.median_val if eb else None)} | {_fmt_multiple(sl.median_val if sl else None)} |",
            f"| Mean | {_fmt_multiple(eb.mean_val if eb else None)} | {_fmt_multiple(sl.mean_val if sl else None)} |",
            f"| 25th Percentile (P25) | {_fmt_multiple(eb.p25_val if eb else None)} | {_fmt_multiple(sl.p25_val if sl else None)} |",
            f"| Low (Min) | {_fmt_multiple(eb.min_val if eb else None)} | {_fmt_multiple(sl.min_val if sl else None)} |",
        ])

    peers_with_sources = [p for p in report.peers if p.public_sources]
    if peers_with_sources:
        lines.extend(["", "### Approved Public Data Sources"])
        for peer in peers_with_sources:
            lines.append(f"- **{peer.ticker}**: {'; '.join(peer.public_sources)}")

    if report.excluded_peers:
        lines.extend(["", "## 4. Excluded / Disqualified Comparable Candidates"])
        for ex in report.excluded_peers:
            lines.append(f"- **{ex.ticker}**: {ex.reason}")
        lim_section_num = "5"
    else:
        lim_section_num = "4"

    lines.extend(["", f"## {lim_section_num}. Data Comparability, Material Limitations & Disclaimer"])
    if report.comparability is not None:
        c = report.comparability
        lines.append(f"- **Valuation As-Of Reference Date**: {c.valuation_as_of_date}")
        if c.period_end_span:
            lines.append(f"- **Peer Financial Period Ends**: {c.period_end_span}")
        if c.filing_date_span:
            lines.append(f"- **Peer SEC Filing Dates**: {c.filing_date_span}")
        if c.price_date_span:
            lines.append(
                f"- **Market Cap Alignment Dates**: {c.price_date_span} ({c.price_date_spread_days if c.price_date_spread_days is not None else 'Unrecorded'} calendar days spread)"
            )
    else:
        lines.append("- **Valuation As-Of Reference Date**: Unrecorded")
    if report.material_limitations:
        for lim in report.material_limitations:
            lines.append(f"- {lim}")
    if report.approved_fact_codes:
        lines.append(f"- **Governance Outcome Codes**: {', '.join(report.approved_fact_codes)}")
    lines.append(
        "- **Indicative Non-Binding Notice**: This deliverable summarizes indicative public comparable benchmarks prepared strictly for informational review and does not constitute a formal fairness opinion, investment recommendation, or binding offer."
    )
    return "\n".join(lines) + "\n"


def render_client_report_artifact(packet: dict[str, Any], disclosures: dict[str, str] | None = None) -> tuple[ClientValuationReport, str, str]:
    """Build typed client report, render canonical Markdown, and return (model, content_md, sha256_hash)."""
    report = build_client_valuation_report(packet, disclosures)
    content_md = render_client_markdown(report)
    return report, content_md, content_sha256_hash(content_md)


def suggest_client_report_filename(report: ClientValuationReport, run_id: UUID | str | None = None) -> str:
    """Build a sanitized downloadable .md filename for the client deliverable."""
    slug = re.sub(r"[^a-z0-9]+", "-", f"{report.company_name}-{report.period_label}".lower()).strip("-")
    if not slug:
        slug = str(run_id or "valuation")[:8]
    return f"client-valuation-report-{slug[:64]}.md"
