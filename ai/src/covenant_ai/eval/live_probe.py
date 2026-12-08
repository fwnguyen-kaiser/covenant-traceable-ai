"""Manual synthetic-only live Gemini evaluation CLI (`python -m covenant_ai.eval.live_probe`).

CONFIDENTIALITY BOUNDARY:
- Operates EXCLUSIVELY on synthetic JSON fixtures in `covenant_ai/eval/cases/`.
- Refuses PostgreSQL case IDs or non-synthetic directories so private M&A deal data
  is never routed through `GeminiClient`.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

from covenant_ai.eval.probe_runner import DEFAULT_CASES_DIR, EvalSuiteSummary, run_eval_suite
from covenant_ai.eval.report import format_eval_markdown
from covenant_ai.llm.client import LLMConfig, _read_env_or_dotenv
from covenant_ai.llm.gemini import GeminiClient

T = TypeVar("T", bound=BaseModel)

_PLACEHOLDER_API_KEYS = frozenset({"", "your_gemini_api_key_here", "test-only-unused"})


class _SyntheticEvalGeminiWrapper:
    """Explicit eval-only adapter permitting GeminiClient ONLY inside synthetic probes."""

    local_only = False
    synthetic_benchmark_only = True

    def __init__(self, gemini_client: GeminiClient) -> None:
        self._gemini = gemini_client
        self.config = gemini_client.config
        self.last_call_metadata: dict[str, Any] = {}

    def generate_structured(
        self,
        *,
        prompt: str,
        system_prompt: str,
        schema: type[T],
        task_name: str,
        trace_id: str | None = None,
    ) -> T:
        from covenant_ai.llm.client import require_synthetic_eval_client

        require_synthetic_eval_client(self)
        try:
            return self._gemini.generate_structured(
                prompt=prompt,
                system_prompt=system_prompt,
                schema=schema,
                task_name=task_name,
                trace_id=trace_id,
            )
        finally:
            self.last_call_metadata = dict(self._gemini.last_call_metadata)


def validate_synthetic_cases_dir(cases_dir: Path | None) -> Path:
    """Ensure live_probe reads only from `eval/cases` synthetic fixtures."""
    resolved = (cases_dir or DEFAULT_CASES_DIR).resolve()
    canonical_default = DEFAULT_CASES_DIR.resolve()
    if resolved != canonical_default:
        raise ValueError(
            f"live_probe is strictly limited to synthetic eval cases under {canonical_default}, got {resolved}."
        )
    return resolved


def summary_to_dict(summary: EvalSuiteSummary) -> dict[str, Any]:
    """Serialize suite metrics into structured JSON for V2-vs-V3 comparisons."""
    return {
        "total_cases": summary.total_cases,
        "passed_cases": summary.passed_cases,
        "first_pass_rate_pct": round(summary.first_pass_rate_pct, 2),
        "retry_rate_pct": round(summary.retry_rate_pct, 2),
        "audit_clean_rate_pct": round(summary.audit_clean_rate_pct, 2),
        "fallback_rate_pct": round(summary.fallback_rate_pct, 2),
        "total_llm_calls": summary.total_llm_calls,
        "total_rate_limit_retries": summary.total_rate_limit_retries,
        "total_duration_ms": round(summary.total_duration_ms, 1),
        "rule_counts": summary.rule_counts,
        "results": [
            {
                "case_id": r.case_id,
                "industry": r.industry,
                "period": r.period,
                "intake_ok": r.intake_ok,
                "clarify_triggered": r.clarify_triggered,
                "first_pass": r.first_pass,
                "audit_retry_count": r.audit_retry_count,
                "audit_verdict": r.audit_verdict,
                "fallback_used": r.fallback_used,
                "llm_calls": r.llm_calls,
                "rate_limit_retries": r.rate_limit_retries,
                "failure_rules": list(r.failure_rules),
                "passed": r.passed,
                "duration_ms": r.duration_ms,
                "error": r.error,
            }
            for r in summary.results
        ],
    }


def run_live_synthetic_probe(
    *,
    api_key: str | None = None,
    config: LLMConfig | None = None,
    cases_dir: Path | None = None,
    case_ids: Sequence[str] | None = None,
    inter_case_sleep_s: float = 2.0,
    gemini_client: GeminiClient | None = None,
) -> EvalSuiteSummary:
    """Execute synthetic benchmark cases against live GeminiClient with 429 pacing."""
    safe_dir = validate_synthetic_cases_dir(cases_dir)
    if gemini_client is None:
        resolved_key = (api_key or _read_env_or_dotenv("GEMINI_API_KEY") or "").strip()
        if resolved_key in _PLACEHOLDER_API_KEYS:
            raise RuntimeError("GEMINI_API_KEY must be set in environment or .env to run live_probe.")
        eff_cfg = config or LLMConfig.from_env()
        gemini_client = GeminiClient(api_key=resolved_key, config=eff_cfg)

    wrapper = _SyntheticEvalGeminiWrapper(gemini_client)
    return run_eval_suite(
        safe_dir,
        llm_client=wrapper,
        case_ids=case_ids,
        inter_case_sleep_s=inter_case_sleep_s,
        allow_synthetic_remote=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Covenant AI evaluation metrics against synthetic fixtures using live Gemini."
    )
    parser.add_argument("--case", action="append", dest="cases", help="Specific synthetic case_id to run (repeatable)")
    parser.add_argument("--inter-case-sleep", type=float, default=2.0, help="Seconds to pause between cases (default: 2.0)")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional JSON metrics report path")
    args = parser.parse_args(argv)

    try:
        summary = run_live_synthetic_probe(
            case_ids=args.cases,
            inter_case_sleep_s=max(0.0, float(args.inter_case_sleep)),
        )
    except (RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(format_eval_markdown(summary))
    if args.json_out is not None:
        args.json_out.write_text(json.dumps(summary_to_dict(summary), indent=2), encoding="utf-8")
        print(f"\nWrote JSON probe scorecard to {args.json_out}")
    return 0


if __name__ == "__main__":
    from covenant_ai.eval.live_probe import main as run

    raise SystemExit(run())
