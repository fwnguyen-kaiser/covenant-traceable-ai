"""Hybrid IB pitchbook narrative writer bound strictly to {{fact:...}} tokens."""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from covenant_ai.llm.client import LLMClient, require_local_client, require_synthetic_eval_client
from covenant_ai.llm.fact_pack import LockedFactPack, render_fact_placeholders
from covenant_ai.llm.fake import FakeLLMClient
from covenant_ai.llm.prompts import (
    EXPLAIN_SYSTEM_PROMPT,
    PROMPT_VERSION_EXPLAIN,
    build_explain_user_prompt,
    build_section_system_prompt,
    build_section_user_prompt,
)
from covenant_ai.llm.report_contract import SECTION_SPECS, SectionSpec, format_section_bullets
from covenant_ai.llm.schemas import NarrativeDraft, SectionTextDraft

if TYPE_CHECKING:
    from covenant_ai.graph.state import ValuationState

_CITATION_CODE_RE = re.compile(r"(?:\s*\[(?:R|I|L)\d{2}\]\s*)")


def _strip_internal_citation_codes(text: str) -> str:
    """Remove internal [Rxx]/[Ixx] verification tags cleanly after rendering client prose."""
    lines: list[str] = []
    for line in text.splitlines():
        cleaned = re.sub(r"^\s*(-\s+\*\*[^:]+:\*\*)\s*(?:\[(?:R|I|L)\d{2}\]\s*)+", r"\1 ", line)
        cleaned = _CITATION_CODE_RE.sub(" ", cleaned)
        cleaned = re.sub(r"\(\s*\)", "", cleaned)
        cleaned = re.sub(r"\s+([.,;:])", r"\1", cleaned)
        cleaned = re.sub(r" {2,}", " ", cleaned).rstrip()
        lines.append(cleaned)
    return "\n".join(lines)


def uses_legacy_explain_mock(client: LLMClient | None) -> bool:
    """Detect scriptable FakeLLMClient fixtures configured with legacy explain_narrative mocks."""
    cur: Any = client
    visited: set[int] = set()
    while cur is not None and id(cur) not in visited:
        visited.add(id(cur))
        if isinstance(cur, FakeLLMClient):
            resps = getattr(cur, "_responses", {})
            has_section = any(k.startswith("section_") for k in resps)
            return "explain_narrative" in resps and not has_section
        cur = getattr(cur, "_inner", None)
    return False


def _build_explain_user_prompt(
    fact_pack: LockedFactPack,
    state: ValuationState | dict[str, Any] | None = None,
    *,
    prior_findings: list[dict[str, Any]] | None = None,
) -> str:
    """Delegate cleanly to modular cache-ready prompt builder."""
    return build_explain_user_prompt(fact_pack, state, prior_findings=prior_findings)


def format_narrative_draft(draft: NarrativeDraft) -> str:
    """Format the 3 structured IB commentary sections before placeholder rendering."""
    return format_section_bullets({
        "valuation_positioning": draft.valuation_positioning,
        "peer_and_operational_takeaways": draft.peer_and_operational_takeaways,
        "key_risks_and_caveats": draft.key_risks_and_caveats,
    })


def parse_section_templates(raw_template: str) -> dict[str, str]:
    """Parse canonical Section 0 bullet lines back into {section_id: template_body}."""
    title_to_id = {spec.title: spec.section_id for spec in SECTION_SPECS}
    parsed: dict[str, str] = {}
    for line in raw_template.splitlines():
        m = re.match(r"^\s*-\s+\*\*(.+?):\*\*\s*(.+)$", line)
        if not m:
            continue
        sec_id = title_to_id.get(m.group(1).strip())
        if sec_id:
            parsed[sec_id] = m.group(2).strip()
    return parsed


def draft_section_claims(
    client: LLMClient,
    spec: SectionSpec,
    fact_pack: LockedFactPack,
    *,
    prior_findings: list[dict[str, Any]] | None = None,
    allow_synthetic_benchmark: bool = False,
    trace_id: str | None = None,
) -> list[str]:
    """Generate structured claims for a single fixed report section."""
    if allow_synthetic_benchmark:
        require_synthetic_eval_client(client)
    else:
        require_local_client(client)
    system_prompt = build_section_system_prompt(spec)
    user_prompt = build_section_user_prompt(spec, fact_pack, prior_findings=prior_findings)
    draft = client.generate_structured(
        prompt=user_prompt,
        system_prompt=system_prompt,
        schema=SectionTextDraft,
        task_name=f"section_{spec.section_id}",
        trace_id=trace_id,
    )
    return list(draft.claims)


def draft_hybrid_narrative(
    client: LLMClient,
    fact_pack: LockedFactPack,
    *,
    state: ValuationState | dict[str, Any] | None = None,
    prior_findings: list[dict[str, Any]] | None = None,
    failed_section_ids: set[str] | None = None,
    existing_sections: dict[str, str] | None = None,
    allow_synthetic_benchmark: bool = False,
    trace_id: str | None = None,
) -> tuple[str, str, list[str], str]:
    """Generate Hybrid IB narrative via per-section chaining (or legacy single-call mock) and render placeholders.

    Returns (raw_template_md, rendered_md, unknown_placeholder_keys, prompt_version).
    """
    if allow_synthetic_benchmark:
        require_synthetic_eval_client(client)
    else:
        require_local_client(client)
    if uses_legacy_explain_mock(client):
        prompt = _build_explain_user_prompt(fact_pack, state, prior_findings=prior_findings)
        draft = client.generate_structured(
            prompt=prompt,
            system_prompt=EXPLAIN_SYSTEM_PROMPT,
            schema=NarrativeDraft,
            task_name="explain_narrative",
            trace_id=trace_id,
        )
        raw_template = format_narrative_draft(draft)
        rendered_md, unknown_keys = render_fact_placeholders(raw_template, fact_pack)
        return raw_template, rendered_md, unknown_keys, PROMPT_VERSION_EXPLAIN

    preserved = dict(existing_sections or {})
    if failed_section_ids and preserved:
        specs_to_run = [s for s in SECTION_SPECS if s.section_id in failed_section_ids or s.section_id not in preserved]
    else:
        specs_to_run = list(SECTION_SPECS)

    cfg = getattr(client, "config", None)
    max_workers = max(1, min(int(getattr(cfg, "section_max_workers", 1)), len(specs_to_run) or 1))
    section_bodies: dict[str, str] = dict(preserved)

    if max_workers > 1 and len(specs_to_run) > 1:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                spec.section_id: pool.submit(
                    draft_section_claims,
                    client,
                    spec,
                    fact_pack,
                    prior_findings=prior_findings,
                    allow_synthetic_benchmark=allow_synthetic_benchmark,
                    trace_id=trace_id,
                )
                for spec in specs_to_run
            }
            for sec_id, fut in futures.items():
                section_bodies[sec_id] = " ".join(fut.result())
    else:
        for spec in specs_to_run:
            claims = draft_section_claims(
                client,
                spec,
                fact_pack,
                prior_findings=prior_findings,
                allow_synthetic_benchmark=allow_synthetic_benchmark,
                trace_id=trace_id,
            )
            section_bodies[spec.section_id] = " ".join(claims)

    raw_template = format_section_bullets(section_bodies)
    rendered_raw, unknown_keys = render_fact_placeholders(raw_template, fact_pack)
    rendered_md = _strip_internal_citation_codes(rendered_raw)
    return raw_template, rendered_md, unknown_keys, PROMPT_VERSION_EXPLAIN
