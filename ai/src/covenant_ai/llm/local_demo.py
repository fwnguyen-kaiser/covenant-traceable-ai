"""Explicit opt-in local showcase LLM adapter for zero-network demos and offline evals.

Never returned implicitly by `build_default_llm_client()`. Designed solely for
local Pitchbook narrative/audit/eval verification where external API keys are not used.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, TypeVar

from pydantic import BaseModel

from covenant_ai.llm.client import (
    LLMConfig,
    LLMInterceptor,
    apply_after_interceptors,
    apply_before_interceptors,
)
from covenant_ai.llm.schemas import AuditVerdict

T = TypeVar("T", bound=BaseModel)


def _extract_fact_keys(prompt: str) -> set[str]:
    return set(re.findall(r"\{\{fact:([a-z0-9_]+)\}\}", prompt))


def _build_valuation_claims(keys: set[str]) -> list[str]:
    claims = [
        "{{fact:target_company_name}} earns normalized EBITDA of {{fact:target_normalized_ebitda}} in "
        "{{fact:target_period_label}}, indicating an implied Enterprise Value range of "
        "{{fact:implied_ev_low}} to {{fact:implied_ev_high}} with a median-based Enterprise Value of "
        "{{fact:implied_ev_mid}} (at {{fact:ev_ebitda_median}} median EV/EBITDA)."
    ]
    if {"implied_equity_mid", "target_net_debt"} <= keys:
        claims.append("Net of {{fact:target_net_debt}}, median-based Equity Value sits at {{fact:implied_equity_mid}}.")
    else:
        claims.append("Target debt or cash was not completely disclosed; only Enterprise Value is reported cleanly.")
    if "ev_sales_implied_ev_mid" in keys:
        claims.append("Secondary EV/Sales benchmarking implies a median-based Enterprise Value of {{fact:ev_sales_implied_ev_mid}}.")
    return claims


def _build_peer_claims(keys: set[str]) -> list[str]:
    claims = [
        "Across {{fact:valid_peer_count}} comparable SEC 10-K/10-Q issuers, EV/EBITDA spans "
        "from P25 ({{fact:ev_ebitda_p25}}) to P75 ({{fact:ev_ebitda_p75}})."
    ]
    if {"target_ebitda_margin_pct", "margin_spread_direction", "peer_median_ebitda_margin_pct"} <= keys:
        claims.append(
            "Target EBITDA margin of {{fact:target_ebitda_margin_pct}} is "
            "{{fact:margin_spread_direction}} the peer median of {{fact:peer_median_ebitda_margin_pct}}."
        )
    else:
        claims.append("Operational positioning reflects verified US-GAAP peer multiples; target margin was not disclosed.")
    if "top_ranked_peer_ticker" in keys:
        claims.append("Screening ranked {{fact:top_ranked_peer_ticker}} highest on composite fit.")
    return claims


def _build_risk_claims(prepared: str, keys: set[str]) -> list[str]:
    lower = prepared.lower()
    claims: list[str] = []
    if "equity_inputs_missing" in lower:
        claims.append("[R01] Target debt or cash inputs were not completely disclosed; Equity Bridge is omitted.")
    if "target_customer_concentration_pct" in keys:
        claims.append(
            "[R02] Customer concentration of {{fact:target_customer_concentration_pct}} requires commercial contract diligence."
        )
    elif "customer_concentration" in lower:
        claims.append("[R02] High customer concentration requires commercial contract diligence.")
    if "high_leverage_distressed" in lower or "high leverage" in lower or "impaired" in lower:
        claims.append("[R03] Elevated net debt indicates leverage risk and potential common equity impairment.")
    if "lmm_size_ratio_pct" in keys:
        claims.append(
            "[R04] Lower-middle-market scale spread ({{fact:lmm_size_ratio_pct}} of {{fact:smallest_peer_ev}} "
            "smallest peer EV) introduces a private-company size risk factor."
        )
    elif "lmm_size_spread" in lower:
        claims.append("[R04] Lower-middle-market scale spread introduces a private-company size risk factor.")
    if "equity_method" in lower:
        claims.append("[R05] Affiliate equity-method carrying exposures noted in comparable footnotes.")
    if "nci_material" in lower:
        claims.append("[R06] Material non-controlling interest (NCI) balances exist in comparable multiples.")
    if "small_peer_count" in lower:
        claims.append("[R07] Small peer cohort size ({{fact:valid_peer_count}}) widens dispersion sensitivity.")
    if "excluded_or_failed_peers" in lower or "failed peers" in lower:
        claims.append("[R08] Excluded or failed peer disclosures ({{fact:failed_peer_count}}) remain visible in the packet.")
    inconsistency_tags = re.findall(r"\[I\d{2}\]", prepared)
    if "inconsistenc" in lower or inconsistency_tags:
        tag_str = " ".join(dict.fromkeys(inconsistency_tags)) or "[I01]"
        claims.append(f"[R09] Recorded process and intake inconsistencies ({tag_str}) are explicitly disclosed.")
    if not claims:
        claims.append(
            "Outputs remain indicative SEC 10-K/10-Q public benchmarks with standard private-company liquidity scope."
        )
    return claims


class LocalShowcaseLLMClient:
    """Deterministic local-only LLM adapter producing compliant {{fact:...}} outputs."""

    local_only = True

    def __init__(
        self,
        *,
        intake_payload: dict[str, Any] | None = None,
        config: LLMConfig | None = None,
        interceptors: Sequence[LLMInterceptor] = (),
    ) -> None:
        self.config = config or LLMConfig()
        self.interceptors = tuple(interceptors)
        self._intake_payload = dict(intake_payload or {})
        self.calls: list[dict[str, Any]] = []

    def generate_structured(
        self,
        *,
        prompt: str,
        system_prompt: str,
        schema: type[T],
        task_name: str,
        trace_id: str | None = None,
    ) -> T:
        model_name = self.config.resolve_model(task_name)
        prepared = apply_before_interceptors(
            self.interceptors,
            task_name=task_name,
            model_name=model_name,
            prompt=prompt,
            trace_id=trace_id,
        )
        self.calls.append({"task_name": task_name, "model_name": model_name, "trace_id": trace_id})

        keys = _extract_fact_keys(prepared)
        if task_name == "section_valuation_positioning":
            result = schema.model_validate({"claims": _build_valuation_claims(keys)})
        elif task_name == "section_peer_and_operational_takeaways":
            result = schema.model_validate({"claims": _build_peer_claims(keys)})
        elif task_name == "section_key_risks_and_caveats":
            result = schema.model_validate({"claims": _build_risk_claims(prepared, keys)})
        elif task_name in {"explain_narrative", "narrative"}:
            raw_obj: Any = {
                "valuation_positioning": " ".join(_build_valuation_claims(keys)),
                "peer_and_operational_takeaways": " ".join(_build_peer_claims(keys)),
                "key_risks_and_caveats": " ".join(_build_risk_claims(prepared, keys)),
            }
            result = schema.model_validate(raw_obj)
        elif task_name == "semantic_audit":
            result = schema.model_validate({"verdict": AuditVerdict.PASS.value, "issues": []})
        elif task_name == "intake_extract":
            result = schema.model_validate(self._intake_payload)
        else:
            raise KeyError(f"Unsupported local showcase task {task_name!r}")

        return apply_after_interceptors(
            self.interceptors,
            task_name=task_name,
            model_name=model_name,
            parsed=result,
            trace_id=trace_id,
        )
