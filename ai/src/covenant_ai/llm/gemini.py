"""Live Google GenAI SDK adapter with workload timeouts, retries, and error classification."""
from __future__ import annotations

import random
import re
import time
from collections.abc import Sequence
from typing import Any, TypeVar

from google import genai
from google.genai import types
from pydantic import BaseModel

from covenant_ai.llm.client import (
    LLMClientError,
    LLMConfig,
    LLMInterceptor,
    LLMRateLimitError,
    LLMTimeoutError,
    apply_after_interceptors,
    apply_before_interceptors,
)

T = TypeVar("T", bound=BaseModel)


_RETRY_IN_RE = re.compile(r"retry\s+(?:in|after)\s+(\d+(?:\.\d+)?)\s*s", re.IGNORECASE)


def _compute_retry_delay_s(classified: LLMClientError, *, retry_idx: int, base_backoff_s: float) -> float:
    """Compute bounded retry delay: longer jittered exponential backoff on HTTP 429."""
    if isinstance(classified, LLMRateLimitError):
        m = _RETRY_IN_RE.search(str(classified))
        if m:
            hinted = min(float(m.group(1)), 45.0)
            return max(hinted, 0.5)
        expo = base_backoff_s * (2 ** max(0, retry_idx - 1))
        return min(expo + random.uniform(0.0, min(0.5, base_backoff_s * 0.25)), 45.0)
    return min(0.25 * retry_idx, 1.0)


def _classify_gemini_error(exc: Exception, *, task_name: str, model_name: str) -> LLMClientError:
    """Normalize SDK or transport failures cleanly into retryable vs fatal taxonomy."""
    if isinstance(exc, LLMClientError):
        return exc
    msg = str(exc) or type(exc).__name__
    lower = msg.lower()
    if isinstance(exc, TimeoutError) or "timeout" in lower or "timed out" in lower or "deadline" in lower:
        return LLMTimeoutError(f"Gemini timed out on {task_name}: {msg}", task_name=task_name, model_name=model_name)
    if "429" in lower or "rate limit" in lower or "resource_exhausted" in lower or "quota" in lower:
        return LLMRateLimitError(f"Gemini rate-limited on {task_name}: {msg}", task_name=task_name, model_name=model_name)
    transient = any(code in lower for code in ("500", "502", "503", "504", "unavailable", "connection reset"))
    return LLMClientError(
        f"Gemini error on {task_name}: {msg}",
        task_name=task_name,
        model_name=model_name,
        category="provider_transient" if transient else "provider_error",
        retryable=transient,
    )


class GeminiClient:
    """Explicit opt-in remote Google GenAI SDK client (`local_only = False`).

    CONFIDENTIALITY NOTICE: This adapter transmits prompt text to external Google
    Gemini API servers and is intentionally rejected by `require_local_client()`.
    Never pass confidential M&A client data without explicit compliance approval.
    """

    local_only: bool = False

    def __init__(
        self,
        *,
        api_key: str,
        config: LLMConfig | None = None,
        interceptors: Sequence[LLMInterceptor] = (),
        client: Any = None,
    ) -> None:
        self.config = config or LLMConfig.from_env()
        self.interceptors = tuple(interceptors)
        self.last_call_metadata: dict[str, Any] = {}
        if client is not None:
            self._client = client
        else:
            timeout_ms = max(1000, int(round(self.config.timeout_s * 1000)))
            self._client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(timeout=timeout_ms),
            )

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
        workload = self.config.resolve_workload(task_name)
        call_timeout_s = self.config.resolve_timeout_s(task_name)
        call_timeout_ms = max(1000, int(round(call_timeout_s * 1000)))

        prepared_prompt = apply_before_interceptors(
            self.interceptors,
            task_name=task_name,
            model_name=model_name,
            prompt=prompt,
            trace_id=trace_id,
        )

        gen_config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=self.config.temperature,
            response_mime_type="application/json",
            response_schema=schema,
            http_options=types.HttpOptions(timeout=call_timeout_ms),
        )

        general_attempts = max(1, 1 + max(0, int(self.config.max_retries)))
        max_attempts = (
            max(general_attempts, 1 + max(0, int(self.config.rate_limit_max_retries)))
            if self.config.max_retries > 0
            else 1
        )
        response: Any = None
        last_err: Exception | None = None
        rate_limit_retries = 0
        started = time.perf_counter()
        attempt_used = 0
        for attempt in range(1, max_attempts + 1):
            attempt_used = attempt
            try:
                response = self._client.models.generate_content(
                    model=model_name,
                    contents=prepared_prompt,
                    config=gen_config,
                )
                break
            except Exception as exc:
                classified = _classify_gemini_error(exc, task_name=task_name, model_name=model_name)
                last_err = classified
                allowed = max_attempts if isinstance(classified, LLMRateLimitError) else general_attempts
                if not classified.retryable or attempt >= allowed:
                    raise classified from exc
                if isinstance(classified, LLMRateLimitError):
                    rate_limit_retries += 1
                delay_s = _compute_retry_delay_s(
                    classified,
                    retry_idx=attempt,
                    base_backoff_s=float(self.config.rate_limit_backoff_s),
                )
                time.sleep(delay_s)

        if response is None and last_err is not None:
            raise last_err

        self.last_call_metadata = {
            "task_name": task_name,
            "workload": workload.value,
            "model_name": model_name,
            "timeout_ms": call_timeout_ms,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "attempts": attempt_used,
            "rate_limit_retries": rate_limit_retries,
        }

        parsed = getattr(response, "parsed", None)
        if isinstance(parsed, schema):
            result = parsed
        elif isinstance(parsed, BaseModel):
            result = schema.model_validate(parsed.model_dump())
        elif isinstance(parsed, dict):
            result = schema.model_validate(parsed)
        else:
            raw_text = getattr(response, "text", None)
            if not raw_text:
                raise ValueError(f"Gemini returned empty structured payload for task {task_name!r}")
            result = schema.model_validate_json(raw_text)

        return apply_after_interceptors(
            self.interceptors,
            task_name=task_name,
            model_name=model_name,
            parsed=result,
            trace_id=trace_id,
        )
