"""Deterministic and live probe runner for Project Covenant AI benchmarks."""
from __future__ import annotations

import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from contextvars import ContextVar
from decimal import Decimal
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from pydantic import BaseModel, Field

from covenant_ai.domain.models import AuditVerdict
from covenant_ai.graph.checkpointer import build_checkpointer_serde
from covenant_ai.graph.workflow import _create_synthetic_eval_graph, create_valuation_graph
from covenant_ai.llm.client import LLMClient, require_local_client, require_synthetic_eval_client
from covenant_ai.llm.fake import FakeLLMClient
from covenant_ai.llm.local_demo import LocalShowcaseLLMClient
from covenant_ai.providers.fake import FakeProvider

_remote_client = ContextVar("approved_benchmark_transport", default=None)
DEFAULT_CASES_DIR = Path(__file__).resolve().parent / "cases"


class EvalCaseSpec(BaseModel):
    """Schema describing one permanent synthetic benchmark scenario."""

    case_id: str
    description: str
    raw_input: str
    clarify_reply: str | None = None
    expected_industry: str
    expected_period: str
    expected_normalized_ebitda: str
    expect_clarify: bool = False
    expect_risk_codes: list[str] = Field(default_factory=list)
    scripted_intake: dict[str, Any] | list[dict[str, Any]]
    peer_tickers: list[str]


@dataclass(frozen=True)
class EvalCaseResult:
    """Measured outcome of one benchmark execution."""

    case_id: str
    industry: str
    period: str
    clarify_triggered: bool
    intake_ok: bool
    audit_verdict: str
    fallback_used: bool
    ev_mid: Decimal | None
    risk_codes: tuple[str, ...]
    trace_count: int
    duration_ms: float
    passed: bool
    error: str | None = None
    audit_retry_count: int = 0
    first_pass: bool = False
    rate_limit_retries: int = 0
    llm_calls: int = 0
    failure_rules: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvalSuiteSummary:
    """Aggregated quality metrics across benchmark cases."""

    results: tuple[EvalCaseResult, ...] = field(default_factory=tuple)

    @property
    def total_cases(self) -> int:
        return len(self.results)

    @property
    def passed_cases(self) -> int:
        return sum(1 for r in self.results if r.passed)

    @property
    def first_pass_rate_pct(self) -> float:
        if not self.results:
            return 0.0
        first = sum(1 for r in self.results if r.first_pass)
        return (first / len(self.results)) * 100.0

    @property
    def retry_rate_pct(self) -> float:
        if not self.results:
            return 0.0
        retried = sum(1 for r in self.results if r.audit_retry_count > 0)
        return (retried / len(self.results)) * 100.0

    @property
    def audit_clean_rate_pct(self) -> float:
        if not self.results:
            return 0.0
        clean = sum(
            1 for r in self.results
            if r.audit_verdict in {AuditVerdict.PASS.value, AuditVerdict.WARN.value} and r.error is None
        )
        return (clean / len(self.results)) * 100.0

    @property
    def fallback_rate_pct(self) -> float:
        if not self.results:
            return 0.0
        fb = sum(1 for r in self.results if r.fallback_used)
        return (fb / len(self.results)) * 100.0

    @property
    def total_rate_limit_retries(self) -> int:
        return sum(r.rate_limit_retries for r in self.results)

    @property
    def total_llm_calls(self) -> int:
        return sum(r.llm_calls for r in self.results)

    @property
    def rule_counts(self) -> dict[str, int]:
        counts: Counter[str] = Counter()
        for r in self.results:
            counts.update(r.failure_rules)
        return dict(sorted(counts.items()))

    @property
    def total_duration_ms(self) -> float:
        return sum(r.duration_ms for r in self.results)


def load_eval_cases(cases_dir: Path | None = None) -> list[EvalCaseSpec]:
    """Load sorted synthetic JSON fixtures from `covenant_ai/eval/cases/`."""
    target = cases_dir or DEFAULT_CASES_DIR
    specs = []
    for path in sorted(target.glob("*.json")):
        specs.append(EvalCaseSpec.model_validate_json(path.read_text(encoding="utf-8")))
    return specs


def _build_fixture_provider(tickers: list[str]) -> FakeProvider:
    base_mcap = 900_000_000
    fixture: dict[str, dict[str, Decimal]] = {}
    for idx, ticker in enumerate(tickers):
        mcap = Decimal(base_mcap + idx * 250_000_000)
        ebitda = Decimal("100000000")
        da = Decimal("12000000")
        fixture[ticker] = {
            "market_cap": mcap,
            "total_debt": Decimal("25000000"),
            "cash": Decimal("15000000"),
            "income_continuing_ops": ebitda - da,
            "interest_expense_net": Decimal("0"),
            "income_tax_expense": Decimal("0"),
            "depreciation_amortization": da,
            "revenue": Decimal("500000000"),
        }
    return FakeProvider(fixture)


class _HybridEvalLLMClient:
    """Combines scripted intake turns with LocalShowcaseLLMClient for narrative & audit."""

    local_only = True

    def __init__(self, intake_payload: dict[str, Any] | list[dict[str, Any]]) -> None:
        self._showcase = LocalShowcaseLLMClient()
        self.config = self._showcase.config
        self._intake = FakeLLMClient({"intake_extract": intake_payload}, config=self.config)

    def generate_structured(self, *, prompt: str, system_prompt: str, schema: Any, task_name: str, trace_id: str | None = None) -> Any:
        if task_name == "intake_extract":
            return self._intake.generate_structured(
                prompt=prompt,
                system_prompt=system_prompt,
                schema=schema,
                task_name=task_name,
                trace_id=trace_id,
            )
        return self._showcase.generate_structured(
            prompt=prompt,
            system_prompt=system_prompt,
            schema=schema,
            task_name=task_name,
            trace_id=trace_id,
        )


class _TelemetryLLMProxy:
    """Transparent telemetry wrapper counting per-case model calls and 429 retries."""

    def __init__(self, inner: LLMClient) -> None:
        self._inner = inner
        self.local_only = getattr(inner, "local_only", False)
        self.config = inner.config
        self.llm_calls = 0
        self.rate_limit_retries = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def generate_structured(
        self,
        *,
        prompt: str,
        system_prompt: str,
        schema: Any,
        task_name: str,
        trace_id: str | None = None,
    ) -> Any:
        self.llm_calls += 1
        try:
            return self._inner.generate_structured(
                prompt=prompt,
                system_prompt=system_prompt,
                schema=schema,
                task_name=task_name,
                trace_id=trace_id,
            )
        finally:
            meta = getattr(self._inner, "last_call_metadata", None)
            if isinstance(meta, dict):
                self.rate_limit_retries += int(meta.get("rate_limit_retries") or 0)


# Review fixture changes before extending the remote benchmark allowlist.
_REMOTE_FIXTURES = {
    "0cfc7f678454b601786bfaebf768df6d592203451206074779cfc3d1be4a3e79",
    "01c73d1196dc7a41f3e2fb39739d360f69c40736b5539eabe80b3cc8904492c6",
    "e8b01cbdc88c2571903018196f635c014112d0b593cb73510c6c63d16fb3eb1c",
    "2d316d77bc9d09184eae87531f0d55d4bd61ef1a05a8d783a51f9a3df9420544",
    "3deca62ebc5b6ab49312b6dc7aa701e4b6ff287996585d854a6ff66b1bf468fe",
}


def _remote_fixture(spec: EvalCaseSpec) -> EvalCaseSpec:
    from hashlib import sha256

    for path in DEFAULT_CASES_DIR.glob("*.json"):
        if path.resolve() != path or not path.is_file():
            continue
        data = path.read_text(encoding="utf-8")
        if sha256(data.encode()).hexdigest() in _REMOTE_FIXTURES:
            approved = EvalCaseSpec.model_validate_json(data)
            if approved == spec:
                return approved
    raise ValueError("Remote evaluation requires an approved synthetic fixture.")


def run_eval_case(
    spec: EvalCaseSpec,
    *,
    llm_client: LLMClient | None = None,
    allow_synthetic_remote: bool = False,
) -> EvalCaseResult:
    """Execute one benchmark end-to-end across intake -> HITL -> valuation -> explain -> audit."""
    if allow_synthetic_remote:
        approved = _remote_fixture(spec)
        token = _remote_client.set(llm_client)
        try:
            return _execute_case(approved, llm_client, True)
        finally:
            _remote_client.reset(token)
    return _execute_case(spec, llm_client, False)


def _execute_case(spec: EvalCaseSpec, llm_client: LLMClient | None,
                  allow_synthetic_remote: bool) -> EvalCaseResult:
    started = time.perf_counter()
    raw_llm: LLMClient = llm_client or _HybridEvalLLMClient(spec.scripted_intake)
    if allow_synthetic_remote:
        require_synthetic_eval_client(raw_llm)
    else:
        require_local_client(raw_llm)
    active_llm = _TelemetryLLMProxy(raw_llm)
    provider = _build_fixture_provider(spec.peer_tickers)
    graph_factory = _create_synthetic_eval_graph if allow_synthetic_remote else create_valuation_graph
    app = graph_factory(
        provider,
        checkpointer=MemorySaver(serde=build_checkpointer_serde()),
        llm_client=active_llm,
    )
    cfg = {"configurable": {"thread_id": f"eval-{spec.case_id}"}}

    try:
        out = app.invoke({"raw_input": spec.raw_input}, config=cfg)
        clarify_triggered = False
        if "__interrupt__" in out and out["__interrupt__"][0].value.get("action") == "intake_clarify":
            clarify_triggered = True
            if not spec.clarify_reply:
                raise RuntimeError("Unexpected intake_clarify interrupt with no clarify_reply configured.")
            out = app.invoke(Command(resume=spec.clarify_reply), config=cfg)

        intr = out.get("__interrupt__", [])
        if not intr or intr[0].value.get("action") != "confirm_industry":
            raise RuntimeError(f"Expected confirm_industry interrupt, got {intr}")

        proposed_industry = intr[0].value.get("proposed")
        out = app.invoke(Command(resume=spec.expected_industry), config=cfg)
        intr = out.get("__interrupt__", [])
        if not intr or intr[0].value.get("action") != "peer_review":
            raise RuntimeError(f"Expected peer_review interrupt, got {intr}")

        final = app.invoke(Command(resume=spec.peer_tickers), config=cfg)
        val = final.get("valuation") or {}
        profile = final.get("company_profile")
        ev_mid = Decimal(str(val["ev_mid"])) if val.get("ev_mid") is not None else None
        risk_codes = tuple(val.get("risk_codes") or ())
        audit_verdict = str(final.get("audit_verdict") or "unknown").lower()
        fallback_used = bool(final.get("audit_fallback_used"))
        audit_retry_count = int(final.get("audit_retry_count") or 0)
        failure_rules = tuple(
            str(f.get("rule"))
            for f in (final.get("audit_findings") or ())
            if isinstance(f, dict) and f.get("rule")
        )
        norm_ebitda = Decimal(str(final.get("target_ebitda") or "0"))
        expected_ebitda = Decimal(spec.expected_normalized_ebitda)

        intake_ok = (
            profile is not None
            and proposed_industry == spec.expected_industry
            and final.get("target_period") == spec.expected_period
            and norm_ebitda == expected_ebitda
            and clarify_triggered == spec.expect_clarify
        )
        missing_risks = set(spec.expect_risk_codes) - set(risk_codes)
        passed = (
            intake_ok
            and not missing_risks
            and ev_mid is not None
            and audit_verdict in {AuditVerdict.PASS.value, AuditVerdict.WARN.value}
            and not fallback_used
        )
        first_pass = passed and audit_retry_count == 0
        err = None if passed else f"intake_ok={intake_ok}, missing_risks={sorted(missing_risks)}, fallback={fallback_used}"
        return EvalCaseResult(
            case_id=spec.case_id,
            industry=spec.expected_industry,
            period=spec.expected_period,
            clarify_triggered=clarify_triggered,
            intake_ok=intake_ok,
            audit_verdict=audit_verdict,
            fallback_used=fallback_used,
            ev_mid=ev_mid,
            risk_codes=risk_codes,
            trace_count=len(final.get("trace_steps") or ()),
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
            passed=passed,
            error=err,
            audit_retry_count=audit_retry_count,
            first_pass=first_pass,
            rate_limit_retries=active_llm.rate_limit_retries,
            llm_calls=active_llm.llm_calls,
            failure_rules=failure_rules,
        )
    except Exception as exc:
        return EvalCaseResult(
            case_id=spec.case_id,
            industry=spec.expected_industry,
            period=spec.expected_period,
            clarify_triggered=False,
            intake_ok=False,
            audit_verdict="error",
            fallback_used=True,
            ev_mid=None,
            risk_codes=(),
            trace_count=0,
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
            passed=False,
            error=f"{type(exc).__name__}: {exc}",
            audit_retry_count=0,
            first_pass=False,
            rate_limit_retries=active_llm.rate_limit_retries,
            llm_calls=active_llm.llm_calls,
            failure_rules=(),
        )


def run_eval_suite(
    cases_dir: Path | None = None,
    *,
    llm_client: LLMClient | None = None,
    case_ids: Sequence[str] | None = None,
    inter_case_sleep_s: float = 0.0,
    allow_synthetic_remote: bool = False,
) -> EvalSuiteSummary:
    """Execute configured benchmark fixtures and aggregate metrics."""
    if allow_synthetic_remote and (cases_dir or DEFAULT_CASES_DIR).resolve() != DEFAULT_CASES_DIR.resolve():
        raise ValueError("Synthetic remote evaluation is permitted ONLY for approved default synthetic fixtures.")
    specs = load_eval_cases(cases_dir)
    if case_ids:
        wanted = set(case_ids)
        specs = [s for s in specs if s.case_id in wanted]
    results: list[EvalCaseResult] = []
    for idx, spec in enumerate(specs):
        if idx > 0 and inter_case_sleep_s > 0:
            time.sleep(inter_case_sleep_s)
        results.append(
            run_eval_case(
                spec,
                llm_client=llm_client,
                allow_synthetic_remote=allow_synthetic_remote,
            )
        )
    return EvalSuiteSummary(results=tuple(results))
