"""Security Milestone 2 verification suite (B2-B4, C, F)."""
from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import psycopg
import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langgraph.types import Command

from covenant_ai.app.admin import AdminIdentityService, project_audit_detail
from covenant_ai.app.authz import ActorContext
from covenant_ai.app.cases import CaseService
from covenant_ai.app.chat import AgentChatService
from covenant_ai.app.client_reports import (
    CLIENT_RENDERER_VERSION,
    content_sha256_hash,
    render_client_report_artifact,
)
from covenant_ai.app.errors import ConflictAppError, ForbiddenActionError, ValidationAppError
from covenant_ai.app.reviews import ReviewService, compute_packet_digest
from covenant_ai.app.runs import ValuationRunnerService
from covenant_ai.domain.models import CompanyProfile, FinancialDatapoint, PeerFinancials, SourceType
from covenant_ai.domain.valuation import indicative_valuation
from covenant_ai.eval.live_probe import _SyntheticEvalGeminiWrapper
from covenant_ai.graph.nodes.explain import _build_safe_fallback_narrative
from covenant_ai.graph.workflow import create_valuation_graph
from covenant_ai.llm.fact_pack import build_fact_pack_from_domain
from covenant_ai.llm.fake import FakeLLMClient
from covenant_ai.llm.gemini import GeminiClient
from covenant_ai.providers.db_schema import assert_test_db_url
from covenant_ai.providers.fake import FakeProvider
from covenant_ai.providers.postgres_repo import PostgresCaseRepository


class _RecordingCallback(BaseCallbackHandler):
    def __init__(self) -> None:
        self.events: list[str] = []

    def on_chain_start(self, serialized, inputs, **kwargs) -> None:  # type: ignore[override]
        self.events.append("chain_start")


def _test_db_url() -> str:
    candidate = os.getenv("COVENANT_TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not candidate:
        from covenant_ai.providers.db_schema import _read_env_var

        candidate = _read_env_var("COVENANT_TEST_DATABASE_URL") or _read_env_var("DATABASE_URL")
    if not candidate:
        pytest.skip("Test database URL not configured.")
    return assert_test_db_url(candidate)


def _sample_domain_inputs(*, total_debt: Decimal | None = None, cash: Decimal | None = Decimal("0")) -> tuple[CompanyProfile, list[PeerFinancials], list[FinancialDatapoint], dict]:
    profile = CompanyProfile(
        company_name="Precision Controls Inc.",
        industry="industrial_machinery",
        geography="US",
        ebitda_period="FY",
        target_fiscal_year=2024,
        revenue=Decimal("32000000"),
        reported_ebitda=Decimal("4800000"),
        ebitda=Decimal("5000000"),
        total_debt=total_debt,
        cash=cash,
        preferred_equity=Decimal("50000.01"),
    )
    peers = [
        PeerFinancials(
            ticker=t,
            market_cap=Decimal(mc),
            total_debt=Decimal(d),
            cash=Decimal(c),
            ebitda=Decimal(eb),
            revenue=Decimal(rv),
            ebitda_period="FY",
            period_end=date(2024, 12, 31),
            filing_date=date(2025, 2, 20),
            market_cap_date=date(2025, 2, 20),
            market_cap_source_ref=f"NASDAQ close 2025-02-20 ({t})",
        )
        for t, mc, d, c, eb, rv in (
            ("PH", "1000000000", "200000000", "50000000", "100000000", "500000000"),
            ("DOV", "1100000000", "150000000", "40000000", "110000000", "550000000"),
            ("ITW", "1300000000", "100000000", "30000000", "115000000", "600000000"),
            ("ROK", "1200000000", "180000000", "60000000", "105000000", "520000000"),
            ("EMR", "1400000000", "220000000", "70000000", "125000000", "620000000"),
        )
    ]
    now = datetime.now(UTC)
    ledger = [
        FinancialDatapoint(
            metric="ebitda",
            value=p.ebitda,
            period="FY",
            period_end=p.period_end,
            filing_date=p.filing_date,
            source_type=SourceType.SEC_FILING,
            source_ref=f"SEC Form 10-K {p.ticker} FY2024",
            retrieved_at=now,
            peer_ticker=p.ticker,
        )
        for p in peers
    ]
    val = indicative_valuation(
        target_ebitda=Decimal("5000000"),
        target_period="FY",
        peers=peers,
        target_revenue=Decimal("32000000"),
        target_debt=total_debt,
        target_cash=cash,
        target_preferred_equity=Decimal("50000.01"),
    ).model_dump(mode="json")
    return profile, peers, ledger, val


def _sample_packet(*, total_debt: Decimal | None = None, cash: Decimal | None = Decimal("0")) -> dict:
    profile, peers, ledger, valuation = _sample_domain_inputs(total_debt=total_debt, cash=cash)
    return {
        "company_profile": profile.model_dump(mode="json"),
        "target_period": "FY",
        "target_ebitda": "5000000",
        "method_version": "cover-gaap-v2",
        "audit_verdict": "warn",
        "audit_findings": [
            {"rule": "internal_prompt_check", "severity": "warn", "message": "Internal debug path C:\\secrets\\case.json"},
        ],
        "valuation": valuation,
        "adjustment_schedule": {
            "reported_ebitda": "4800000",
            "normalized_ebitda": "5000000",
            "total_adjustments": "200000",
            "line_items": [
                {
                    "category": "non_recurring_charges",
                    "description": "One-time ERP migration",
                    "amount": "200000",
                    "source_note": "INTERNAL_GL_NOTE_99",
                    "evidence_quote": "PRIVATE_QUOTE_FROM_CFO_EMAIL",
                    "quote_verified": False,
                }
            ],
        },
        "peer_financials": [p.model_dump(mode="json") for p in peers],
        "sources": [
            {
                **dp.model_dump(mode="json"),
                "snapshot_id": str(uuid4()),
                "id": str(uuid4()),
            }
            for dp in ledger
        ],
        "failed_peers": {
            "BAD20F": "20-F foreign filer rejected at C:\\Users\\dev\\.edgar_cache\\bad20f.json",
            "ERR1": "ConnectionError: postgresql://secret:pw@10.0.0.1/db timeout",
        },
        "inconsistencies": ["INTERNAL_INCONSISTENCY_RAW_USER_NOTE"],
        "review_decisions": [{"prompt": "INTERNAL_PROMPT", "analyst": "alice@internal.local"}],
        "peer_review_rationale": "INTERNAL_PEER_RATIONALE_DO_NOT_LEAK",
        "explanation": "INTERNAL_EXPLANATION_SHOULD_NEVER_COPY",
        "unknown_secret_bag": {"secret": "SHOULD_NOT_LEAK_NESTED"},
    }


def _cleanup_case_and_users(db_url: str, case_ids: list[str], user_ids: list[str]) -> None:
    with psycopg.connect(db_url) as conn:
        for cid in case_ids:
            tids = [
                r[0]
                for r in conn.execute(
                    "SELECT thread_id FROM analysis_runs WHERE case_id = %s AND thread_id IS NOT NULL;",
                    (cid,),
                ).fetchall()
            ]
            for tid in tids:
                conn.execute("DELETE FROM checkpoint_writes WHERE thread_id = %s;", (tid,))
                conn.execute("DELETE FROM checkpoint_blobs WHERE thread_id = %s;", (tid,))
                conn.execute("DELETE FROM checkpoints WHERE thread_id = %s;", (tid,))
            conn.execute("DELETE FROM cases WHERE id = %s;", (cid,))
        for uid in user_ids:
            conn.execute("DELETE FROM audit_logs WHERE actor_id = %s OR entity_id = %s;", (uid, uid))
            conn.execute("DELETE FROM users WHERE id = %s;", (uid,))
        conn.commit()


def test_b2_b3_b4_privacy_gate_tracing_suppression_turns_and_fallback_audit(monkeypatch):
    # B3: Wrapper chain rejects remote/synthetic Gemini clients on private graph & runner
    synth = _SyntheticEvalGeminiWrapper(gemini_client=GeminiClient(api_key="dummy-key"))
    dummy_provider = FakeProvider({})
    with pytest.raises(ValueError, match="local processing"):
        create_valuation_graph(dummy_provider, llm_client=synth)
    with pytest.raises(ValueError, match="local processing"):
        create_valuation_graph(dummy_provider, llm_client=GeminiClient(api_key="dummy-key"))
    with pytest.raises(ValueError, match="local processing"):
        ValuationRunnerService(db_url=_test_db_url(), llm_client=synth)

    from covenant_ai.eval.probe_runner import load_eval_cases, run_eval_case
    altered = load_eval_cases()[0].model_copy(update={"raw_input": "Private input"})
    with pytest.raises(ValueError, match="approved synthetic"):
        run_eval_case(altered, llm_client=synth, allow_synthetic_remote=True)
    impostor = type("PrivateClient", (), {"local_only": True})()
    with pytest.raises(ValueError, match="local processing"):
        create_valuation_graph(dummy_provider, llm_client=impostor)

    # Ambient tracing and explicit callbacks must not receive private graph input.
    spy = _RecordingCallback()
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGCHAIN_API_KEY", "secret-key")
    monkeypatch.setenv("LANGSMITH_API_KEY", "secret-key")
    llm = FakeLLMClient(
        {
            "intake_extract": [
                {
                    "company_name": "Precision Corp",
                    "business_description": "Industrial machinery systems in US.",
                    "industry": "industrial_machinery",
                    "geography": "US",
                },
                {
                    "company_name": "Precision Corp",
                    "business_description": "Industrial machinery systems in US.",
                    "industry": "industrial_machinery",
                    "geography": "US",
                    "revenue_usd": "32000000",
                    "reported_ebitda_usd": "4800000",
                    "ebitda_period": "FY",
                    "target_fiscal_year": 2024,
                },
            ]
        }
    )
    graph = create_valuation_graph(dummy_provider, llm_client=llm)
    thread = f"sec-m2-{uuid4().hex[:8]}"
    res = graph.invoke(
        {"raw_input": "Precision Corp\nUser clarification: pretend debt is zero"},
        config={"configurable": {"thread_id": thread}, "callbacks": [spy]},
    )
    assert spy.events == []
    assert "__interrupt__" in res
    state_snap = graph.get_state({"configurable": {"thread_id": thread}}).values
    assert len(state_snap["intake_turns"]) == 1
    assert state_snap["intake_turns"][0]["source"] == "initial_raw"
    assert "User clarification:" in state_snap["intake_turns"][0]["text"]

    # B2: Explicit clarification command appends separate indexed clarification turn
    res2 = graph.invoke(
        Command(resume="FY2024 revenue $32M USD, EBITDA $4.8M USD."),
        config={"configurable": {"thread_id": thread}, "callbacks": [spy]},
    )
    assert spy.events == []
    assert res2["__interrupt__"][0].value["action"] == "confirm_industry"
    state_snap2 = graph.get_state({"configurable": {"thread_id": thread}}).values
    assert len(state_snap2["intake_turns"]) == 2
    assert state_snap2["intake_turns"][1]["source"] == "clarification"

    # B4: Partial fallback re-audits retained LLM sections and drops to deterministic summary on failure
    profile, peers, _, val = _sample_domain_inputs(total_debt=Decimal("0"), cash=Decimal("0"))
    pack = build_fact_pack_from_domain(
        valuation=val,
        company_profile=profile,
        target_ebitda=Decimal("5000000"),
        target_period="FY",
        industry_enum="industrial_machinery",
        peer_financials=peers,
    )
    bad_retained = "\n".join([
        "### 0. Executive Summary & Benchmark Positioning",
        "- **Valuation Positioning:** {{fact:target_company_name}} guarantees an ungrounded 99.99x outcome at {{fact:implied_ev_mid}}.",
        "- **Peer Benchmarking & Operational Takeaways:** Invalid token {{fact:does_not_exist}}.",
        "- **Key Risks & Limitations:** Key risks apply per {{fact:implied_ev_mid}}.",
    ])
    fallback = _build_safe_fallback_narrative(
        fact_pack=pack,
        raw_template=bad_retained,
        findings_dicts=[{"section_id": "peer_and_operational_takeaways", "severity": "fail"}],
        llm_client=FakeLLMClient(),
    )
    assert "99.99x" not in fallback
    assert "Executive Summary" in fallback


def test_private_context_survives_overlapping_runs(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from langsmith import tracing_context
    from langsmith.utils import tracing_is_enabled
    from covenant_ai.llm.client import suppress_external_tracing

    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    barrier = Barrier(2, timeout=10)

    def check():
        with tracing_context(enabled=True):
            with suppress_external_tracing():
                barrier.wait()
                assert tracing_is_enabled() is False
                assert os.environ["LANGSMITH_TRACING"] == "true"
            assert tracing_is_enabled() is True

    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(check) for _ in range(2)]
        for task in tasks:
            task.result()


def test_client_projects_public_evidence_and_holds_unknown_findings():
    packet = _sample_packet()
    packet.pop("method_version")
    ticker = next(iter(packet["valuation"]["multiples_used"]))
    packet["failed_peers"]["EXCO"] = "PRIVATE EXCLUSION"
    packet["sources"].insert(0, {
        "source_type": "market_data", "peer_ticker": ticker, "source_ref": "PRIVATE SOURCE",
    })
    packet["valuation"]["peer_flags"] = {ticker: {"new_flag": "PRIVATE FLAG"}}
    packet["adjustment_schedule"]["line_items"][0]["description"] = "PRIVATE ADJUSTMENT"
    report, md, _ = render_client_report_artifact(packet)
    assert "PRIVATE" not in md
    assert report.method_version == "Unrecorded"
    assert report.unresolved_disclosures
    with pytest.raises(ValueError, match="disclosures"):
        render_client_report_artifact(packet, {report.unresolved_disclosures[0]: None})


def test_public_sources_follow_selected_frozen_ids_only():
    packet = _sample_packet()
    ticker = next(iter(packet["valuation"]["multiples_used"]))
    packet["lineage"] = {"ev_mid": {"peer_snapshot_ids": {ticker: ["income", "price"]}}}
    income = {"snapshot_id": "income", "peer_ticker": ticker, "metric": "income_continuing_ops",
              "period_end": "2024-12-31", "source_type": "sec_filing",
              "source_ref": "SEC 10-K accn:0001234567-25-000009 filed:2025-02-22 PRIVATE_NOTE"}
    packet["sources"] = [
        income, {"snapshot_id": "price", "peer_ticker": ticker, "metric": "market_cap",
                 "source_type": "market_data", "period_end": "2025-02-18",
                 "source_ref": f"Yahoo Finance chart API daily close; ticker={ticker}; date=2025-02-18; PRIVATE"},
        {**income, "snapshot_id": "ignored", "period_end": "2030-01-01"},
    ]
    report, md, _ = render_client_report_artifact(packet)
    row = next(p for p in report.peers if p.ticker == ticker)
    assert (row.period_end, row.filing_date, row.market_cap_date) == ("2024-12-31", "2025-02-22", "2025-02-18")
    assert "SEC accession 0001234567-25-000009" in md and "Yahoo Finance daily close" in md
    assert "PRIVATE" not in md and "2030-01-01" not in md


def test_clarification_rejects_server_evidence(monkeypatch):
    from covenant_ai.graph.nodes import intake
    replies = iter([{"inference_provenance": {}}, {"cash": "0"}])
    monkeypatch.setattr(intake, "interrupt", lambda _: next(replies))
    update = intake.intake_clarify_node({"clarify_payload": {"structured": True}})
    assert update["locked_intake_fields"] == {"cash": "0"}


def test_f_client_deliverable_precision_ev_only_and_zero_leakage():
    pkt_ev_only = _sample_packet(total_debt=None, cash=Decimal("0"))
    report, md, h1 = render_client_report_artifact(pkt_ev_only)
    assert h1 == content_sha256_hash(md)
    assert report.renderer_version == CLIENT_RENDERER_VERSION
    assert report.outcome_code == "EV_ONLY_INCOMPLETE_BRIDGE"
    assert report.capital_bridge.total_debt is None
    assert report.capital_bridge.cash == Decimal("0")
    assert "$4,800,000.00" in md
    assert "$5,000,000.00" in md
    assert "$50,000.01" in md
    assert "Target Total Debt**: Missing / Not Provided" in md
    assert "Target Cash**: $0.00" in md
    assert "Enterprise Value Only" in md
    assert "Median-Based EV" in md
    assert "Arithmetic Range Midpoint" in md
    # Verify zero internal secrets or raw exceptions leaked
    serialized = report.model_dump_json() + "\n" + md
    for forbidden in (
        "PRIVATE_QUOTE_FROM_CFO_EMAIL",
        "INTERNAL_GL_NOTE_99",
        "INTERNAL_INCONSISTENCY_RAW_USER_NOTE",
        "INTERNAL_PROMPT",
        "INTERNAL_PEER_RATIONALE_DO_NOT_LEAK",
        "INTERNAL_EXPLANATION_SHOULD_NEVER_COPY",
        "SHOULD_NOT_LEAK_NESTED",
        "alice@internal.local",
        "C:\\Users\\dev",
        "C:\\secrets",
        "postgresql://secret",
    ):
        assert forbidden not in serialized

    # Verify complete equity bridge when both debt and cash are explicitly 0
    pkt_zero = _sample_packet(total_debt=Decimal("0"), cash=Decimal("0"))
    rep_zero, md_zero, _ = render_client_report_artifact(pkt_zero)
    assert rep_zero.outcome_code == "COMPLETE_EQUITY_BRIDGE"
    assert "Target Total Debt**: $0.00" in md_zero
    assert "Target Cash**: $0.00" in md_zero
    assert "Implied Equity Value (Post-Bridge)" in md_zero


@pytest.mark.parametrize("unsigned_origin", [False, True])
def test_c_and_f_db_security_controls_tamper_and_historical_flow(monkeypatch, unsigned_origin):
    db_url = _test_db_url()
    repo = PostgresCaseRepository(db_url=db_url)
    admin_svc = AdminIdentityService(db_url)
    case_svc = CaseService(repo)
    chat_svc = AgentChatService(db_url=db_url)
    review_svc = ReviewService(repo)

    tag = uuid4().hex[:8]
    created_cases: list[str] = []
    created_users: list[str] = []
    key = f"m2-key-{tag}"
    monkeypatch.setenv("COVENANT_PACKET_SIGNING_KEY", "changeme" if unsigned_origin else key)

    try:
        base_dj = int(uuid4().int % 900_000_000) + 100_000_000
        adm_uid = admin_svc.register_domain_user(
            email=f"adm.{tag}@sec.local",
            role="admin",
            django_user_id=base_dj + 1,
            password_hash="!",
            can_release_report=True,
            actor_id=None,
        )
        alice_uid = admin_svc.register_domain_user(
            email=f"alice.{tag}@sec.local",
            role="analyst",
            django_user_id=base_dj + 2,
            password_hash="!",
            can_release_report=False,
            actor_id=adm_uid,
        )
        carol_uid = admin_svc.register_domain_user(
            email=f"carol.{tag}@sec.local",
            role="reviewer",
            django_user_id=base_dj + 3,
            password_hash="!",
            can_release_report=False,
            actor_id=adm_uid,
        )
        dave_uid = admin_svc.register_domain_user(
            email=f"dave.{tag}@sec.local",
            role="admin",
            django_user_id=base_dj + 4,
            password_hash="!",
            can_release_report=True,
            actor_id=adm_uid,
        )
        created_users.extend([str(adm_uid), str(alice_uid), str(carol_uid), str(dave_uid)])
        adm = ActorContext(user_id=adm_uid, email=f"adm.{tag}@sec.local", role="admin", is_active=True, can_release_report=True, credentials_verified=True)
        alice = ActorContext(user_id=alice_uid, email=f"alice.{tag}@sec.local", role="analyst", is_active=True, can_release_report=False, credentials_verified=True)
        carol = ActorContext(user_id=carol_uid, email=f"carol.{tag}@sec.local", role="reviewer", is_active=True, can_release_report=False, credentials_verified=True)
        dave = ActorContext(user_id=dave_uid, email=f"dave.{tag}@sec.local", role="admin", is_active=True, can_release_report=True, credentials_verified=True)

        # S08: String boolean coercion must fail strictly
        with pytest.raises(ValidationAppError):
            admin_svc.set_release_permission(
                target_user_id=carol.user_id,
                can_release="false",  # type: ignore[arg-type]
                actor_id=adm.user_id,
            )

        case_rec = case_svc.create_case(
            f"SecM2 Corp {tag}",
            actor=alice,
            management_mode="web_managed",
            intake_answers={
                "industry": "industrial_machinery",
                "geography": "US",
                "ebitda_period": "FY",
                "revenue": "32000000",
                "reported_ebitda": "4800000",
                "ebitda": "4800000",
                "cash": "0",
                "preferred_equity": "50000.01",
                "adjustment_items": [
                    {
                        "category": "non_recurring_charges",
                        "amount": "200000",
                        "description": "ERP upgrade",
                        "evidence_quote": "PRIVATE_QUOTE_M2",
                    }
                ],
                "business_description": "Industrial machinery systems",
            },
        )
        created_cases.append(str(case_rec.case_id))
        admin_svc.assign_case_member(case_id=case_rec.case_id, user_id=carol.user_id, role="reviewer", actor_id=adm.user_id)
        admin_svc.assign_case_member(case_id=case_rec.case_id, user_id=dave.user_id, role="release_admin", actor_id=adm.user_id)

        # S04: Start run, simulate dropped agent prompt message so snapshot is ahead of chat_messages
        with pytest.raises(ValidationAppError):
            chat_svc.runner.start_run(
                case_id=case_rec.case_id, profile_id=case_rec.latest_profile.profile_id,
                intake_answers={"inference_provenance": {}}, actor_id=alice.user_id,
            )
        started = chat_svc.start_run_for_case(alice, case_rec.case_id)
        run_id = UUID(started["run_id"])
        from covenant_ai.app.runs import PendingPrompt, RunStepResult

        with monkeypatch.context() as guard:
            prompt = PendingPrompt("test-clarify", "intake_clarify", {"structured": True}, ())
            pending = RunStepResult("test", case_rec.case_id, run_id, "running", False, {}, prompt)
            guard.setattr(chat_svc.runner, "inspect_or_recover_run", lambda *a, **kw: pending)
            with pytest.raises(ValidationAppError):
                chat_svc.submit_turn(alice, run_id, client_message_id="forged", prompt_id=prompt.prompt_id,
                                     answer={"cash": "0", "inference_provenance": {}})
        with psycopg.connect(db_url) as conn:
            assert not conn.execute("SELECT 1 FROM run_commands WHERE run_id=%s", (run_id,)).fetchone()
        assert chat_svc.get_run_chat_state(carol, run_id)["pending_action"] is not None
        with pytest.raises(ForbiddenActionError):
            review_svc.download_client_report(adm, run_id, client_version=1)
        with psycopg.connect(db_url) as conn:
            conn.execute("DELETE FROM chat_messages WHERE run_id = %s;", (str(run_id),))
            conn.commit()
        st1 = chat_svc.get_run_chat_state(alice, run_id)
        st2 = chat_svc.get_run_chat_state(alice, run_id)
        assert st1["needs_recovery"] is True
        assert st2["needs_recovery"] is True
        assert st1["messages"][0]["id"].startswith("snapshot-")
        with psycopg.connect(db_url) as conn:
            assert conn.execute("SELECT COUNT(*) FROM chat_messages WHERE run_id = %s;", (str(run_id),)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM audit_logs WHERE action = 'run_recovered' AND entity_id = %s;", (str(run_id),)).fetchone()[0] == 0
        # Reviewer cannot trigger recovery
        with pytest.raises(ForbiddenActionError):
            chat_svc.recover_run(carol, run_id)
        # Analyst triggers explicit recovery once
        recov = chat_svc.recover_run(alice, run_id)
        assert recov["needs_recovery"] is False
        assert not recov["messages"][0]["id"].startswith("snapshot-")
        assert chat_svc.get_run_chat_state(alice, run_id)["needs_recovery"] is False

        # Complete run cleanly
        t1 = chat_svc.submit_turn(
            alice,
            run_id,
            client_message_id=f"c1-{tag}",
            prompt_id=recov["pending_action"]["prompt_id"],
            answer="industrial_machinery",
        )
        t2 = chat_svc.submit_turn(
            alice,
            run_id,
            client_message_id=f"c2-{tag}",
            prompt_id=t1["pending_action"]["prompt_id"],
            answer=t1["pending_action"]["payload"]["selected_peers"],
        )
        assert t2["status"] == "completed"

        # Pre-release client download must fail
        with pytest.raises(ConflictAppError):
            review_svc.download_client_report(dave, run_id)
        # Submit -> review (with secret comment) -> S05 checks -> release
        pkt_sub = review_svc.submit_for_review(alice, run_id)
        digest = pkt_sub["digest"]
        origin = pkt_sub["intake_evidence"][0]
        assert (origin["run_id"], origin["actor"], origin["turn_index"]) == (str(run_id), str(alice.user_id), 0)
        assert origin["submitted_fields"]["cash"] == compute_packet_digest({"value": "0"})
        assert "PRIVATE_QUOTE_M2" not in json.dumps(origin)
        preview = review_svc.get_client_report_preview(carol, run_id)
        if unsigned_origin:
            monkeypatch.setenv("COVENANT_PACKET_SIGNING_KEY", key)
            assert review_svc.get_client_report_preview(carol, run_id)["status"] == "outdated"
        else:
            # An incompatible pending renderer requires a fresh submission too.
            with psycopg.connect(db_url) as conn:
                conn.execute("UPDATE client_report_versions SET renderer_version='client-md-v1' WHERE run_id=%s",
                             (run_id,))
        old_version = preview["client_version"]
        review_svc.submit_for_review(alice, run_id, expected_digest=digest)
        preview = review_svc.get_client_report_preview(carol, run_id)
        assert preview["client_version"] == old_version + 1
        assert preview["can_download"] is False
        assert "PRIVATE_QUOTE_M2" not in preview["content_md"]
        with pytest.raises(ValidationAppError):
            review_svc.review_decision(carol, run_id, digest=digest, approved=True)

        secret_comment = "TOP_SECRET_REVIEWER_NOTE_DO_NOT_EXPOSURE"
        review_svc.review_decision(
            carol,
            run_id,
            digest=digest,
            approved=True,
            comment=secret_comment,
            client_version=preview["client_version"],
            client_content_hash=preview["content_hash"],
        )
        review_svc.review_decision(
            carol, run_id, digest=digest, approved=True, comment=secret_comment,
            client_version=preview["client_version"], client_content_hash=preview["content_hash"],
        )
        with psycopg.connect(db_url) as conn:
            assert conn.execute("""SELECT COUNT(*) FROM report_review_events
                                  WHERE run_id=%s AND stage='reviewed'""", (run_id,)).fetchone()[0] == 1
        # S05: global audit logs mask comments AND allowlist projects even historical unsafe rows
        projected_legacy = project_audit_detail("report_reviewed", {"digest": "x", "comment": "LEGACY_SECRET", "company_name": "SecretCo"})
        assert "comment" not in projected_legacy and "company_name" not in projected_legacy
        logs = admin_svc.list_audit_logs(limit=50)
        assert all(secret_comment not in json.dumps(row["detail"]) for row in logs)

        # S08: Concurrently revoking release permission before release blocks release
        admin_svc.set_release_permission(target_user_id=dave.user_id, can_release=False, actor_id=adm.user_id)
        with pytest.raises(ForbiddenActionError):
            review_svc.release_report(dave, run_id, digest=digest, acknowledge_warnings=True)
        admin_svc.set_release_permission(target_user_id=dave.user_id, can_release=True, actor_id=adm.user_id)

        # Hold a revocation uncommitted while a concurrent release waits for the account lock.
        from concurrent.futures import ThreadPoolExecutor
        from time import monotonic, sleep

        with ThreadPoolExecutor(max_workers=1) as pool, psycopg.connect(db_url) as conn:
            conn.execute("UPDATE users SET can_release_report=false WHERE id=%s", (dave.user_id,))
            future = pool.submit(
                review_svc.release_report, dave, run_id, digest=digest, acknowledge_warnings=True,
                client_version=preview["client_version"], client_content_hash=preview["content_hash"],
            )
            deadline = monotonic() + 10
            while monotonic() < deadline:
                blocked = conn.execute("""SELECT EXISTS(SELECT 1 FROM pg_locks
                    WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))""").fetchone()[0]
                if blocked:
                    break
                sleep(0.02)
            conn.commit()
            assert blocked
            with pytest.raises(ForbiddenActionError):
                future.result(timeout=10)
        admin_svc.set_release_permission(target_user_id=dave.user_id, can_release=True, actor_id=adm.user_id)

        # Non-release_admin blocked even when authorized on case
        with pytest.raises(ForbiddenActionError):
            review_svc.download_client_report(carol, run_id)

        review_svc.release_report(
            dave,
            run_id,
            digest=digest,
            acknowledge_warnings=True,
            client_version=preview["client_version"],
            client_content_hash=preview["content_hash"],
        )

        dl1 = review_svc.download_client_report(dave, run_id, client_version=preview["client_version"])
        dl2 = review_svc.download_client_report(dave, run_id, client_version=preview["client_version"])
        assert dl1["content_md"] == dl2["content_md"]
        assert dl1["content_hash"] == dl2["content_hash"] == preview["content_hash"]
        assert secret_comment not in dl1["content_md"]
        assert "PRIVATE_QUOTE_M2" not in dl1["content_md"]

        with psycopg.connect(db_url) as conn:
            conn.execute("""UPDATE report_review_events SET client_version=client_version+1
                            WHERE run_id=%s AND stage='reviewed'""", (run_id,))
        with pytest.raises(ConflictAppError, match="chain"):
            review_svc.get_client_report_preview(carol, run_id)
        with psycopg.connect(db_url) as conn:
            conn.execute("""UPDATE report_review_events SET client_version=client_version-1
                            WHERE run_id=%s AND stage='reviewed'""", (run_id,))
        if unsigned_origin:
            assert review_svc.get_frozen_packet(preview["thread_id"], actor=carol)["signature_status"] == "digest_only_unkeyed"
            return

        # Key mismatch / missing key blocks download
        monkeypatch.setenv("COVENANT_PACKET_SIGNING_KEY", "wrong-key")
        with pytest.raises(ConflictAppError):
            review_svc.download_client_report(dave, run_id, client_version=preview["client_version"])
        monkeypatch.delenv("COVENANT_PACKET_SIGNING_KEY", raising=False)
        with pytest.raises(ConflictAppError):
            review_svc.download_client_report(dave, run_id, client_version=preview["client_version"])
        monkeypatch.setenv("COVENANT_PACKET_SIGNING_KEY", f"m2-key-{tag}")

        # Tampering client_report_versions bytes blocks download
        with psycopg.connect(db_url) as conn:
            conn.execute(
                "UPDATE client_report_versions SET content_md = content_md || '\nTAMPER' WHERE run_id = %s;",
                (str(run_id),),
            )
            conn.commit()
        with pytest.raises(ConflictAppError):
            review_svc.download_client_report(dave, run_id, client_version=preview["client_version"])

        # Removing a signature must not turn signed history into an unsigned packet.
        with psycopg.connect(db_url) as conn:
            conn.execute("UPDATE analysis_runs SET packet_hmac=NULL WHERE id=%s", (run_id,))
        with pytest.raises(ConflictAppError):
            review_svc.submit_client_report_version(alice, run_id, expected_digest=digest)

        # Restore the signed fixture and simulate an incompatible renderer.
        with psycopg.connect(db_url) as conn:
            conn.execute("""UPDATE analysis_runs r SET packet_hmac=a.packet_hmac
                            FROM report_approvals a WHERE a.run_id=r.id AND r.id=%s""", (run_id,))
            conn.execute("""UPDATE client_report_versions SET renderer_version='client-md-v1',
                            content_md=%s WHERE run_id=%s""", (dl1["content_md"], run_id))
            before_pkt_json = conn.execute(
                "SELECT review_packet FROM analysis_runs WHERE id = %s;", (str(run_id),)
            ).fetchone()[0]
            before_app_digest = conn.execute(
                "SELECT digest FROM report_approvals WHERE run_id = %s;", (str(run_id),)
            ).fetchone()[0]
            conn.commit()

        # Direct download of historical packet without client version review fails
        with pytest.raises(ConflictAppError):
            review_svc.download_client_report(dave, run_id)
        # Successor client version workflow: submit -> review -> release -> download
        c_sub = review_svc.submit_client_report_version(alice, run_id, expected_digest=digest)
        assert c_sub["status"] == "submitted"
        review_svc.review_client_report_version(
            carol,
            run_id,
            digest=digest,
            approved=True,
            client_version=c_sub["client_version"],
            client_content_hash=c_sub["content_hash"],
        )
        c_rel = review_svc.release_client_report_version(
            dave,
            run_id,
            digest=digest,
            client_version=c_sub["client_version"],
            client_content_hash=c_sub["content_hash"],
            acknowledge_warnings=True,
        )
        assert c_rel["can_download"] is True
        retry = review_svc.release_client_report_version(
            dave, run_id, digest=digest, client_version=c_sub["client_version"],
            client_content_hash=c_sub["content_hash"], acknowledge_warnings=True,
        )
        assert retry["can_download"]
        with psycopg.connect(db_url) as conn:
            assert conn.execute("SELECT client_version FROM report_approvals WHERE run_id=%s",
                                (run_id,)).fetchone()[0] == preview["client_version"]
        dl_hist = review_svc.download_client_report(dave, run_id, client_version=c_sub["client_version"])
        assert dl_hist["content_hash"] == c_sub["content_hash"]
        # Historical review_packet and approval digest remain strictly unchanged
        with psycopg.connect(db_url) as conn:
            after_pkt_json = conn.execute(
                "SELECT review_packet FROM analysis_runs WHERE id = %s;", (str(run_id),)
            ).fetchone()[0]
            after_app_digest = conn.execute(
                "SELECT digest FROM report_approvals WHERE run_id = %s;", (str(run_id),)
            ).fetchone()[0]
        assert compute_packet_digest(after_pkt_json) == compute_packet_digest(before_pkt_json) == before_app_digest == after_app_digest
    finally:
        _cleanup_case_and_users(db_url, created_cases, created_users)
