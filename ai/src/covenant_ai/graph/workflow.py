"""Workflow assembly for the valuation agent StateGraph."""
from typing import Optional

from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from covenant_ai.domain.models import ExplainMode
from covenant_ai.graph.nodes import (
    compute_node,
    confirm_industry_node,
    insufficient_peers_node,
    intake_clarify_node,
    make_explain_node,
    make_fetch_data_node,
    make_intake_node,
    make_peer_candidates_node,
    make_peer_rank_node,
    make_self_audit_node,
    peer_review_node,
    quality_check_node,
    route_audit,
    route_intake,
    route_peer_candidates,
    route_quality_check,
    valuation_node,
)
from covenant_ai.graph.state import ValuationState
from covenant_ai.llm.client import (
    LLMClient,
    require_local_client,
    require_synthetic_eval_client,
    strip_config_callbacks,
    suppress_external_tracing,
)
from covenant_ai.providers.base import MarketDataProvider


class CaseGraph:
    """Guard new inputs before LangGraph writes its first checkpoint on an existing thread."""

    def __init__(self, graph: CompiledStateGraph):
        self._graph = graph

    def get_state(self, config, **kwargs):
        with suppress_external_tracing():
            return self._graph.get_state(strip_config_callbacks(config), **kwargs)

    async def aget_state(self, config, **kwargs):
        with suppress_external_tracing():
            return await self._graph.aget_state(strip_config_callbacks(config), **kwargs)

    def update_state(self, config, values, **kwargs):
        with suppress_external_tracing():
            return self._graph.update_state(strip_config_callbacks(config), values, **kwargs)

    def _check_start(self, value, config):
        if value is not None and not isinstance(value, Command) and self._graph.get_state(config).created_at:
            raise ValueError("Thread already exists. Resume the saved case or use a new thread.")

    def invoke(self, input, config=None, **kwargs):
        safe_cfg = strip_config_callbacks(config)
        with suppress_external_tracing():
            self._check_start(input, safe_cfg)
            return self._graph.invoke(input, safe_cfg, **kwargs)

    def stream(self, input, config=None, **kwargs):
        safe_cfg = strip_config_callbacks(config)
        with suppress_external_tracing():
            self._check_start(input, safe_cfg)
            stream = self._graph.stream(input, safe_cfg, **kwargs)
        try:
            while True:
                with suppress_external_tracing():
                    try:
                        step = next(stream)
                    except StopIteration:
                        return
                yield step
        finally:
            with suppress_external_tracing():
                stream.close()

    async def _acheck_start(self, value, config):
        if value is not None and not isinstance(value, Command) and (await self._graph.aget_state(config)).created_at:
            raise ValueError("Thread already exists. Resume the saved case or use a new thread.")

    async def ainvoke(self, input, config=None, **kwargs):
        safe_cfg = strip_config_callbacks(config)
        with suppress_external_tracing():
            await self._acheck_start(input, safe_cfg)
            return await self._graph.ainvoke(input, safe_cfg, **kwargs)

    async def astream(self, input, config=None, **kwargs):
        safe_cfg = strip_config_callbacks(config)
        with suppress_external_tracing():
            await self._acheck_start(input, safe_cfg)
            stream = self._graph.astream(input, safe_cfg, **kwargs)
        try:
            while True:
                with suppress_external_tracing():
                    try:
                        step = await anext(stream)
                    except StopAsyncIteration:
                        return
                yield step
        finally:
            with suppress_external_tracing():
                await stream.aclose()


def _assemble_valuation_graph(
    provider: MarketDataProvider,
    checkpointer: Optional[BaseCheckpointSaver] = None,
    llm_client: Optional[LLMClient] = None,
    default_explain_mode: str | None = None,
    *,
    allow_synthetic_benchmark: bool = False,
):
    resolved_explain_mode = default_explain_mode or (
        ExplainMode.LLM_HYBRID.value if llm_client is not None else ExplainMode.DETERMINISTIC.value
    )
    builder = StateGraph(ValuationState)

    # Add nodes (keep standard 1-arg signature in private path for clean test monkeypatching)
    if allow_synthetic_benchmark:
        builder.add_node("intake", make_intake_node(llm_client, allow_synthetic_benchmark=True))
    else:
        builder.add_node("intake", make_intake_node(llm_client))
    builder.add_node("intake_clarify", intake_clarify_node)
    builder.add_node("confirm_industry", confirm_industry_node)
    builder.add_node("peer_candidates", make_peer_candidates_node(provider))
    builder.add_node("peer_rank", make_peer_rank_node(provider))
    builder.add_node("peer_review", peer_review_node)
    builder.add_node("fetch_data", make_fetch_data_node(provider))
    builder.add_node("compute", compute_node)
    builder.add_node("quality_check", quality_check_node)
    builder.add_node("insufficient_peers", insufficient_peers_node)
    builder.add_node("valuation", valuation_node)
    if allow_synthetic_benchmark:
        builder.add_node(
            "explain",
            make_explain_node(
                llm_client,
                default_explain_mode=resolved_explain_mode,
                allow_synthetic_benchmark=True,
            ),
        )
        builder.add_node(
            "self_audit",
            make_self_audit_node(llm_client, allow_synthetic_benchmark=True),
        )
    else:
        builder.add_node(
            "explain",
            make_explain_node(llm_client, default_explain_mode=resolved_explain_mode),
        )
        builder.add_node(
            "self_audit",
            make_self_audit_node(llm_client),
        )

    # Standard linear edges
    builder.add_edge(START, "intake")
    builder.add_conditional_edges(
        "intake",
        route_intake,
        {
            "intake_clarify": "intake_clarify",
            "confirm_industry": "confirm_industry",
        },
    )
    builder.add_edge("intake_clarify", "intake")
    builder.add_edge("confirm_industry", "peer_candidates")
    builder.add_conditional_edges(
        "peer_candidates",
        route_peer_candidates,
        {
            "peer_rank": "peer_rank",
            "insufficient_peers": "insufficient_peers",
        },
    )
    builder.add_edge("peer_rank", "peer_review")
    builder.add_edge("peer_review", "fetch_data")
    builder.add_edge("fetch_data", "compute")
    builder.add_edge("compute", "quality_check")

    # Conditional retry / failure / success edge
    builder.add_conditional_edges(
        "quality_check",
        route_quality_check,
        {
            "peer_rank": "peer_rank",
            "valuation": "valuation",
            "insufficient_peers": "insufficient_peers",
        },
    )

    builder.add_edge("insufficient_peers", END)
    builder.add_edge("valuation", "explain")
    builder.add_edge("explain", "self_audit")
    builder.add_conditional_edges(
        "self_audit",
        route_audit,
        {
            "explain": "explain",
            "end": END,
        },
    )

    if checkpointer is None:
        checkpointer = MemorySaver()

    return CaseGraph(builder.compile(checkpointer=checkpointer))


def create_valuation_graph(
    provider: MarketDataProvider,
    checkpointer: Optional[BaseCheckpointSaver] = None,
    llm_client: Optional[LLMClient] = None,
    default_explain_mode: str | None = None,
):
    """Assemble and compile the private valuation StateGraph enforcing local-only execution."""
    require_local_client(llm_client)
    return _assemble_valuation_graph(
        provider,
        checkpointer=checkpointer,
        llm_client=llm_client,
        default_explain_mode=default_explain_mode,
        allow_synthetic_benchmark=False,
    )


def _create_synthetic_eval_graph(
    provider: MarketDataProvider,
    checkpointer: Optional[BaseCheckpointSaver] = None,
    llm_client: Optional[LLMClient] = None,
    default_explain_mode: str | None = None,
):
    """Compile an isolated benchmark graph exclusively for synthetic eval fixtures."""
    require_synthetic_eval_client(llm_client)
    return _assemble_valuation_graph(
        provider,
        checkpointer=checkpointer,
        llm_client=llm_client,
        default_explain_mode=default_explain_mode,
        allow_synthetic_benchmark=True,
    )
