"""Provider-agnostic LLM client protocol, workload-aware routing, and error taxonomy.

Architecture Decision (ADR):
- Centralize per-workload timeout budgets ('fast_interactive' for intake/audit vs.
  'writer_longform' for executive commentary) alongside 2-tier model selection.
- Preserve strict zero-implicit-remote guarantee: build_default_llm_client()
  always returns None and require_local_client() rejects non-local clients.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from collections.abc import Iterator, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T", bound=BaseModel)

WRITER_TASKS: frozenset[str] = frozenset({
    "explain_narrative",
    "narrative",
    "section_valuation_positioning",
    "section_peer_and_operational_takeaways",
    "section_key_risks_and_caveats",
})


class LLMWorkload(StrEnum):
    """Execution profile controlling model tier and HTTP timeout budgets."""

    FAST_INTERACTIVE = "fast_interactive"
    WRITER_LONGFORM = "writer_longform"


class LLMClientError(RuntimeError):
    """Normalized provider failure preserving retryability and workload context."""

    def __init__(
        self,
        message: str,
        *,
        task_name: str,
        model_name: str = "",
        category: str = "provider_error",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.task_name = task_name
        self.model_name = model_name
        self.category = category
        self.retryable = retryable


class LLMTimeoutError(LLMClientError):
    """Timeout waiting for structured model output."""

    def __init__(self, message: str, *, task_name: str, model_name: str = "") -> None:
        super().__init__(
            message,
            task_name=task_name,
            model_name=model_name,
            category="timeout",
            retryable=True,
        )


class LLMRateLimitError(LLMClientError):
    """Upstream quota or rate-limit rejection (retryable)."""

    def __init__(self, message: str, *, task_name: str, model_name: str = "") -> None:
        super().__init__(
            message,
            task_name=task_name,
            model_name=model_name,
            category="rate_limit",
            retryable=True,
        )


def _read_env_or_dotenv(name: str) -> str | None:
    """Resolve config env var cleanly from process env or workspace .env."""
    val = os.getenv(name)
    if val:
        return val
    # ai/src/covenant_ai/llm/client.py -> workspace root is parents[4]
    for root in (Path(__file__).resolve().parents[4], Path.cwd(), Path.cwd().parent):
        env_path = root / ".env"
        if not env_path.is_file():
            continue
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            if k.strip() == name:
                return v.strip().strip('"').strip("'")
    return None


DEFAULT_LLM_MODEL = "gemini-2.5-flash"
DEFAULT_TIMEOUT_S = 45.0


class LLMConfig(BaseModel):
    """Single-SDK 2-tier model and workload-timeout routing resolved from env variables."""

    fast_model: str = DEFAULT_LLM_MODEL
    writer_model: str = DEFAULT_LLM_MODEL
    temperature: float = 0.0
    timeout_s: float = DEFAULT_TIMEOUT_S
    fast_timeout_s: float = 25.0
    writer_timeout_s: float = 60.0
    max_retries: int = 1
    rate_limit_max_retries: int = Field(default=3, ge=0, le=6)
    rate_limit_backoff_s: float = Field(default=2.0, ge=0.0, le=30.0)
    section_max_workers: int = Field(default=1, ge=1, le=3)

    def resolve_workload(self, task_name: str) -> LLMWorkload:
        """Map task name to latency/output budget workload."""
        if task_name in WRITER_TASKS:
            return LLMWorkload.WRITER_LONGFORM
        return LLMWorkload.FAST_INTERACTIVE

    def resolve_model(self, task_name: str) -> str:
        """Select writer model for IB prose, fast model for intake and cross-version auditing."""
        return (
            self.writer_model
            if self.resolve_workload(task_name) == LLMWorkload.WRITER_LONGFORM
            else self.fast_model
        )

    def resolve_timeout_s(self, task_name: str) -> float:
        """Return explicit override timeout_s if customized, otherwise workload-specific bound."""
        if self.timeout_s != DEFAULT_TIMEOUT_S:
            return float(self.timeout_s)
        if self.resolve_workload(task_name) == LLMWorkload.WRITER_LONGFORM:
            return float(self.writer_timeout_s)
        return float(self.fast_timeout_s)

    @classmethod
    def from_env(cls) -> "LLMConfig":
        """Build routing config from env (COVENANT_LLM_MODEL forces single-model mode)."""
        workers_raw = (_read_env_or_dotenv("COVENANT_LLM_MAX_WORKERS") or "").strip()
        workers = 1
        if workers_raw.isdigit():
            workers = min(max(int(workers_raw), 1), 3)
        single = _read_env_or_dotenv("COVENANT_LLM_MODEL")
        if single:
            return cls(fast_model=single.strip(), writer_model=single.strip(), section_max_workers=workers)
        fast = (_read_env_or_dotenv("COVENANT_FAST_MODEL") or DEFAULT_LLM_MODEL).strip()
        writer = (_read_env_or_dotenv("COVENANT_WRITER_MODEL") or fast).strip()
        return cls(fast_model=fast, writer_model=writer, section_max_workers=workers)


class LLMInterceptor(Protocol):
    """Extension hook inserted before/after LLM calls (future AI security / MNPI redaction)."""

    def before_call(
        self,
        *,
        task_name: str,
        model_name: str,
        prompt: str,
        trace_id: str | None,
    ) -> str: ...

    def after_call(
        self,
        *,
        task_name: str,
        model_name: str,
        parsed: BaseModel,
        trace_id: str | None,
    ) -> BaseModel: ...


class LLMClient(Protocol):
    """Structural protocol satisfied by GeminiClient (live) and FakeLLMClient (tests)."""

    local_only: bool
    config: LLMConfig

    def generate_structured(
        self,
        *,
        prompt: str,
        system_prompt: str,
        schema: type[T],
        task_name: str,
        trace_id: str | None = None,
    ) -> T: ...


def apply_before_interceptors(
    interceptors: Sequence[LLMInterceptor],
    *,
    task_name: str,
    model_name: str,
    prompt: str,
    trace_id: str | None,
) -> str:
    """Run all registered before_call hooks in order."""
    current = prompt
    for hook in interceptors:
        current = hook.before_call(
            task_name=task_name,
            model_name=model_name,
            prompt=current,
            trace_id=trace_id,
        )
    return current


def apply_after_interceptors(
    interceptors: Sequence[LLMInterceptor],
    *,
    task_name: str,
    model_name: str,
    parsed: T,
    trace_id: str | None,
) -> T:
    """Run all registered after_call hooks in order."""
    current: BaseModel = parsed
    for hook in interceptors:
        current = hook.after_call(
            task_name=task_name,
            model_name=model_name,
            parsed=current,
            trace_id=trace_id,
        )
    return current  # type: ignore[return-value]


def build_default_llm_client(
    *,
    interceptors: Sequence[LLMInterceptor] = (),
) -> LLMClient | None:
    """The local-only workflow never constructs a remote model from credentials."""
    return None


_TRACE_ENV_VARS = (
    "LANGCHAIN_TRACING_V2",
    "LANGSMITH_TRACING",
    "LANGCHAIN_CALLBACKS_BACKGROUND",
    "LANGCHAIN_API_KEY",
    "LANGSMITH_API_KEY",
)


@contextmanager
def suppress_external_tracing() -> Iterator[None]:
    """Ensure private deal workflows never emit external trace exports or callbacks."""
    saved: dict[str, str | None] = {k: os.environ.get(k) for k in _TRACE_ENV_VARS}
    tok_v1 = tok_v2 = None
    tc_mod = None
    try:
        os.environ["LANGCHAIN_TRACING_V2"] = "false"
        os.environ["LANGSMITH_TRACING"] = "false"
        os.environ["LANGCHAIN_CALLBACKS_BACKGROUND"] = "false"
        os.environ.pop("LANGCHAIN_API_KEY", None)
        os.environ.pop("LANGSMITH_API_KEY", None)
        try:
            from langchain_core.tracers import context as tc_mod

            v2_var = getattr(tc_mod, "tracing_v2_callback_var", None)
            v1_var = getattr(tc_mod, "tracing_callback_var", None)
            tok_v2 = v2_var.set(None) if v2_var is not None else None
            tok_v1 = v1_var.set(None) if v1_var is not None else None
        except ImportError:
            tc_mod = None
            v2_var = v1_var = None
        yield
    finally:
        if tc_mod is not None:
            if tok_v1 is not None and v1_var is not None:
                v1_var.reset(tok_v1)
            if tok_v2 is not None and v2_var is not None:
                v2_var.reset(tok_v2)
        for k, prev in saved.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev


def strip_config_callbacks(config: dict[str, Any] | None) -> dict[str, Any]:
    """Strip external callbacks from LangGraph config while preserving configurable fields."""
    base = dict(config or {})
    base["callbacks"] = []
    return base


def _walk_client_chain(client: LLMClient | None) -> list[Any]:
    out: list[Any] = []
    visited: set[int] = set()
    stack: list[Any] = [client] if client is not None else []
    while stack:
        cur = stack.pop()
        if cur is None or id(cur) in visited:
            continue
        visited.add(id(cur))
        out.append(cur)
        for attr in ("_inner", "inner", "_gemini", "_client", "_showcase", "_intake"):
            child = getattr(cur, attr, None)
            if child is not None:
                stack.append(child)
    return out


def require_local_client(client: LLMClient | None) -> None:
    """Enforce that only genuine local-only adapters execute inside private deal workflows."""
    if client is None:
        return
    for item in _walk_client_chain(client):
        cls = type(item)
        if getattr(item, "synthetic_benchmark_only", False) is True:
            raise ValueError(
                "This workflow permits only local processing of deal data (synthetic benchmark client rejected)."
            )
        if cls.__name__ == "GeminiClient" or cls.__module__ == "covenant_ai.llm.gemini":
            raise ValueError(
                "This workflow permits only local processing of deal data (remote Gemini client rejected)."
            )
        if getattr(item, "local_only", False) is not True:
            raise ValueError("This workflow permits only local processing of deal data.")


def require_synthetic_eval_client(client: LLMClient | None) -> None:
    """Allow either local-only adapters OR explicitly marked synthetic benchmark wrappers."""
    if client is None:
        return
    if getattr(client, "synthetic_benchmark_only", False) is True:
        return
    inner = getattr(client, "_inner", None)
    if inner is not None and getattr(inner, "synthetic_benchmark_only", False) is True:
        return
    require_local_client(client)
