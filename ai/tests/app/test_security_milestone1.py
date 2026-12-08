"""Milestone 1 regression tests for Work Packages A (S01, S03) and B1 (S02)."""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from covenant_ai.app.admin import AdminIdentityService, legacy_placeholder_hash
from covenant_ai.app.authz import ActorContext
from covenant_ai.app.cases import CaseService
from covenant_ai.app.chat import AgentChatService
from covenant_ai.app.errors import CaseNotFoundError, ConflictAppError, ForbiddenActionError, ValidationAppError
from covenant_ai.app.reviews import ReviewService
from covenant_ai.cli import run_cli
from covenant_ai.domain.intake import create_company_profile_from_intake
from covenant_ai.domain.models import InferenceSource
from covenant_ai.providers import postgres_repo as pg_repo
from covenant_ai.providers.postgres_repo import PostgresCaseRepository, compute_packet_hmac, packet_sha256_digest


def _sample_answers(name: str = "Milestone One Manufacturing Co") -> dict[str, object]:
    return {
        "company_name": name,
        "business_description": "Industrial control valve manufacturing.",
        "industry": "industrial_machinery",
        "geography": "US",
        "revenue": "25000000",
        "ebitda": "4800000",
        "ebitda_period": "FY",
        "cash": "0",
        "total_debt": None,
    }


_NEXT_DJ_ID = 900_000


def _provision_domain_user(
    admin_svc: AdminIdentityService,
    *,
    email: str,
    role: str,
    can_release_report: bool = False,
):
    global _NEXT_DJ_ID
    _NEXT_DJ_ID += 1
    uid = admin_svc.register_domain_user(
        email=email,
        role=role,
        django_user_id=_NEXT_DJ_ID + int(uuid4().int % 50_000),
        password_hash=legacy_placeholder_hash(),
        can_release_report=can_release_report,
    )
    return uid


def _actor(uid, email: str, role: str, *, can_release: bool = False) -> ActorContext:
    return ActorContext(
        user_id=uid,
        email=email,
        role=role,
        is_active=True,
        can_release_report=can_release,
        credentials_verified=True,
    )


def _insert_signed_completed_run(
    db_url: str,
    *,
    case_id,
    profile_id,
    owner_id,
    thread_id: str,
    company_name: str,
    key: bytes,
) -> tuple[str, str]:
    packet = {
        "company_profile": {"company_name": company_name, "industry": "industrial_machinery", "ebitda_period": "FY", "ebitda": "4800000", "cash": "0", "total_debt": None},
        "valuation": {"ev_low": "40000000", "ev_mid": "48000000", "ev_high": "56000000", "equity_mid": None, "multiples_used": {"TWIN": "10.0"}, "ebitda_period": "FY"},
        "selected_peers": ["TWIN"],
        "peer_screening_results": [],
        "failed_peers": {},
        "audit_verdict": "pass",
        "audit_findings": [],
        "audit_fallback_used": False,
        "explain_mode": "deterministic",
        "prompt_version": "EXPLAIN_V3",
        "inconsistencies": [],
        "explanation": f"### Indicative Valuation Report - {company_name}",
        "peer_review_rationale": {},
        "review_decisions": [],
        "intake_provenance": {},
        "sources": [],
        "lineage": {},
        "integrity_version": 2,
    }
    digest = packet_sha256_digest(packet)
    with psycopg.connect(db_url) as conn:
        row = conn.execute(
            """
            INSERT INTO analysis_runs (case_id, profile_id, thread_id, status, review_status, review_packet)
            VALUES (%s, %s, %s, 'completed', 'draft', %s::jsonb)
            RETURNING id;
            """,
            (str(case_id), str(profile_id), thread_id, json.dumps(packet)),
        ).fetchone()
        run_id = str(row[0])
        mac = compute_packet_hmac(run_id, digest, key)
        conn.execute("UPDATE analysis_runs SET packet_hmac = %s WHERE id = %s;", (mac, run_id))
        conn.commit()
    return run_id, digest


def test_a1_cli_cannot_read_or_export_web_managed_case_while_legacy_cli_still_works(tmp_path, monkeypatch):
    repo = PostgresCaseRepository()
    cases = CaseService(repo)
    reviews = ReviewService(repo)
    admin_svc = AdminIdentityService(repo.db_url)
    key = b"m1-a1-signing-key-32-bytes-min-01"
    monkeypatch.setenv("COVENANT_PACKET_SIGNING_KEY", key.decode("utf-8"))

    analyst_email = f"m1-analyst-{uuid4().hex[:8]}@local.test"
    analyst_id = _provision_domain_user(admin_svc, email=analyst_email, role="analyst")
    analyst = _actor(analyst_id, analyst_email, "analyst")
    admin = _actor(uuid4(), f"m1-adm-{uuid4().hex[:8]}@local.test", "admin")

    web_case = cases.create_case("Web Managed M1 Corp", intake_answers=_sample_answers("Web Managed M1 Corp"), management_mode="web_managed", actor=analyst)
    legacy_case = cases.create_case("Legacy CLI M1 Corp", intake_answers=_sample_answers("Legacy CLI M1 Corp"), management_mode="legacy_cli")

    web_tid = f"m1-web-{uuid4().hex[:8]}"
    leg_tid = f"m1-leg-{uuid4().hex[:8]}"
    try:
        _insert_signed_completed_run(
            repo.db_url,
            case_id=web_case.case_id,
            profile_id=web_case.latest_profile.profile_id,
            owner_id=analyst_id,
            thread_id=web_tid,
            company_name="Web Managed M1 Corp",
            key=key,
        )
        leg_run_id, leg_digest = _insert_signed_completed_run(
            repo.db_url,
            case_id=legacy_case.case_id,
            profile_id=legacy_case.latest_profile.profile_id,
            owner_id=None,
            thread_id=leg_tid,
            company_name="Legacy CLI M1 Corp",
            key=key,
        )

        # CLI read & export of web_managed run must fail and create zero output files
        bad_md = tmp_path / "forbidden.md"
        bad_json = tmp_path / "forbidden.json"
        rc = run_cli(["--review-report", web_tid, "--export-md", str(bad_md), "--export-json", str(bad_json)])
        assert rc == 1
        assert not bad_md.exists() and not bad_json.exists()

        # Assigned web actor CAN still read the web_managed packet
        web_pkt = reviews.get_frozen_packet(web_tid, actor=analyst)
        assert web_pkt["digest"]

        # CLI read & export of eligible legacy_cli run still succeeds and preserves digest
        ok_md = tmp_path / "legacy.md"
        ok_json = tmp_path / "legacy.json"
        assert run_cli(["--review-report", leg_tid, "--export-md", str(ok_md), "--export-json", str(ok_json)]) == 0
        assert ok_md.exists() and ok_json.exists()
        assert json.loads(ok_json.read_text(encoding="utf-8"))["digest"] == leg_digest

        # Unassigned non-admin analyst gets non-disclosure CaseNotFoundError; unassigned admin gets ForbiddenActionError
        unassigned_email = f"m1-other-{uuid4().hex[:8]}@local.test"
        other_id = _provision_domain_user(admin_svc, email=unassigned_email, role="analyst")
        with pytest.raises(CaseNotFoundError):
            reviews.get_frozen_packet(web_tid, actor=_actor(other_id, unassigned_email, "analyst"))
        with pytest.raises(ForbiddenActionError):
            reviews.get_frozen_packet(web_tid, actor=admin)
        assert admin_svc is not None and leg_run_id
    finally:
        with psycopg.connect(repo.db_url) as conn:
            conn.execute("DELETE FROM cases WHERE id IN (%s, %s);", (str(web_case.case_id), str(legacy_case.case_id)))
            conn.execute("DELETE FROM users WHERE email LIKE 'm1-%@local.test';")
            conn.commit()


def test_a2_signed_workflow_fails_closed_when_key_missing_or_wrong(monkeypatch):
    repo = PostgresCaseRepository()
    cases = CaseService(repo)
    reviews = ReviewService(repo)
    admin_svc = AdminIdentityService(repo.db_url)
    orig_key = b"m1-a2-original-key-32-bytes-0001"
    wrong_key = b"m1-a2-wrong-key-32-bytes-9999999"

    monkeypatch.setenv("COVENANT_PACKET_SIGNING_KEY", orig_key.decode("utf-8"))
    monkeypatch.setattr(pg_repo, "resolve_packet_signing_key", lambda: orig_key)
    monkeypatch.setattr("covenant_ai.app.reviews.resolve_packet_signing_key", lambda: orig_key)

    suffix = uuid4().hex[:8]
    a_id = _provision_domain_user(admin_svc, email=f"m1a-{suffix}@local.test", role="analyst")
    r_id = _provision_domain_user(admin_svc, email=f"m1r-{suffix}@local.test", role="reviewer")
    rel_id = _provision_domain_user(admin_svc, email=f"m1rel-{suffix}@local.test", role="reviewer", can_release_report=True)
    adm_id = _provision_domain_user(admin_svc, email=f"m1adm-{suffix}@local.test", role="admin")

    analyst = _actor(a_id, f"m1a-{suffix}@local.test", "analyst")
    reviewer = _actor(r_id, f"m1r-{suffix}@local.test", "reviewer")
    releaser = _actor(rel_id, f"m1rel-{suffix}@local.test", "reviewer", can_release=True)

    c = cases.create_case("Signed Key Failure Co", intake_answers=_sample_answers("Signed Key Failure Co"), management_mode="web_managed", actor=analyst)
    admin_svc.assign_case_member(case_id=c.case_id, user_id=r_id, role="reviewer", actor_id=adm_id)
    admin_svc.assign_case_member(case_id=c.case_id, user_id=rel_id, role="release_admin", actor_id=adm_id)

    leg_case = cases.create_case("Signed Legacy Failure Co", intake_answers=_sample_answers("Signed Legacy Failure Co"), management_mode="legacy_cli")
    web_tid = f"m1-sig-web-{suffix}"
    leg_tid = f"m1-sig-leg-{suffix}"
    try:
        web_run_id, orig_digest = _insert_signed_completed_run(
            repo.db_url,
            case_id=c.case_id,
            profile_id=c.latest_profile.profile_id,
            owner_id=a_id,
            thread_id=web_tid,
            company_name="Signed Key Failure Co",
            key=orig_key,
        )
        leg_run_id, leg_digest = _insert_signed_completed_run(
            repo.db_url,
            case_id=leg_case.case_id,
            profile_id=leg_case.latest_profile.profile_id,
            owner_id=None,
            thread_id=leg_tid,
            company_name="Signed Legacy Failure Co",
            key=orig_key,
        )

        # Submit with original key -> succeeds once
        submitted = reviews.submit_for_review(analyst, UUID_or := __import__("uuid").UUID(web_run_id), expected_digest=orig_digest)
        assert submitted["review_status"] == "submitted"

        # 1. Remove signing key: read gives diagnostic unverified_missing_key, writes MUST fail closed
        monkeypatch.setattr(pg_repo, "resolve_packet_signing_key", lambda: None)
        monkeypatch.setattr("covenant_ai.app.reviews.resolve_packet_signing_key", lambda: None)

        diag_pkt = reviews.get_frozen_packet(web_tid, actor=reviewer)
        assert diag_pkt["signature_status"] == "unverified_missing_key"
        assert diag_pkt["review_chain_status"] == "unverified_missing_key"

        with pytest.raises(ConflictAppError, match="signing key"):
            reviews.review_decision(reviewer, UUID_or, digest=orig_digest, approved=True, comment="LGTM")
        with pytest.raises(ConflictAppError, match="signing key"):
            reviews.approve_legacy_windows_sid(leg_tid, leg_digest)
        with pytest.raises(ValueError, match="signing key"):
            repo.review_report(leg_tid, leg_digest)

        # 2. Wrong signing key: read AND writes MUST fail closed with zero state change
        monkeypatch.setattr(pg_repo, "resolve_packet_signing_key", lambda: wrong_key)
        monkeypatch.setattr("covenant_ai.app.reviews.resolve_packet_signing_key", lambda: wrong_key)
        with pytest.raises(ConflictAppError, match="mismatch"):
            reviews.get_frozen_packet(web_tid, actor=reviewer)
        with pytest.raises(ConflictAppError, match="mismatch"):
            reviews.review_decision(reviewer, UUID_or, digest=orig_digest, approved=True, comment="LGTM")

        with psycopg.connect(repo.db_url) as conn:
            st = conn.execute("SELECT review_status FROM analysis_runs WHERE id = %s;", (web_run_id,)).fetchone()[0]
            ev_cnt = conn.execute("SELECT count(*) FROM report_review_events WHERE run_id = %s;", (web_run_id,)).fetchone()[0]
            app_cnt = conn.execute("SELECT count(*) FROM report_approvals WHERE run_id IN (%s, %s);", (web_run_id, leg_run_id)).fetchone()[0]
        assert st == "submitted" and ev_cnt == 1 and app_cnt == 0

        # 3. Restore original key: review, release, and legacy sign-off succeed once cleanly with identical digest
        monkeypatch.setattr(pg_repo, "resolve_packet_signing_key", lambda: orig_key)
        monkeypatch.setattr("covenant_ai.app.reviews.resolve_packet_signing_key", lambda: orig_key)
        preview = reviews.get_client_report_preview(reviewer, UUID_or)
        binding = {"client_version": preview["client_version"], "client_content_hash": preview["content_hash"]}
        reviewed = reviews.review_decision(reviewer, UUID_or, **binding, digest=orig_digest, approved=True, comment="Verified key")
        assert reviewed["review_status"] == "reviewed"
        released = reviews.release_report(releaser, UUID_or, digest=orig_digest, **binding)
        assert released["review_status"] == "released" and released["digest"] == orig_digest

        monkeypatch.setattr(pg_repo, "authorized_windows_reviewer", lambda: "S-1-5-21-M1-TEST")
        leg_approved = reviews.approve_legacy_windows_sid(leg_tid, leg_digest)
        assert leg_approved["release_status"] == "approved" and leg_approved["digest"] == leg_digest
    finally:
        with psycopg.connect(repo.db_url) as conn:
            conn.execute("DELETE FROM cases WHERE id IN (%s, %s);", (str(c.case_id), str(leg_case.case_id)))
            conn.execute("DELETE FROM users WHERE email LIKE %s;", (f"m1%-{suffix}@local.test",))
            conn.commit()


def test_b1_public_intake_rejects_server_metadata_across_all_paths_and_revalidates_edits():
    repo = PostgresCaseRepository()
    cases = CaseService(repo)
    chat = AgentChatService(repo.db_url, auto_migrate=False)

    admin_svc = AdminIdentityService(repo.db_url)
    suffix = uuid4().hex[:8]
    email = f"m1b1-{suffix}@local.test"
    uid = _provision_domain_user(admin_svc, email=email, role="analyst")
    actor = _actor(uid, email, "analyst")

    case = cases.create_case(
        "B1 Intake Guard Co",
        intake_answers=_sample_answers("B1 Intake Guard Co"),
        management_mode="web_managed",
        actor=actor,
    )
    try:
        # 1. Create case rejects top-level server provenance & unknown fields
        with pytest.raises(ValidationAppError) as exc_create:
            cases.create_case(
                "Bad Create Co",
                intake_answers={
                    **_sample_answers("Bad Create Co"),
                    "inference_provenance": {"industry": {"field_name": "industry", "value": "it_services", "confidence": 1.0, "quote_verified": True}},
                    "workflow_status": "released",
                },
                management_mode="web_managed",
                actor=actor,
            )
        assert "inference_provenance" in exc_create.value.field_errors
        assert "workflow_status" in exc_create.value.field_errors

        # 2. Profile update rejects nested server flags inside adjustment_items
        with pytest.raises(ValidationAppError) as exc_upd:
            cases.add_profile_version(
                case.case_id,
                {
                    "adjustment_items": [
                        {
                            "category": "owner_compensation",
                            "description": "Excess owner pay",
                            "amount": "200000",
                            "quote_verified": True,
                            "confidence": 0.99,
                            "inference_source": "llm_inferred",
                        }
                    ]
                },
                partial_update=True,
                expected_version=1,
                actor=actor,
            )
        assert "adjustment_items[0].quote_verified" in exc_upd.value.field_errors
        assert "adjustment_items[0].confidence" in exc_upd.value.field_errors
        assert "adjustment_items[0].inference_source" in exc_upd.value.field_errors

        # 3. Run overrides rejects server-owned fields before creating a run
        with pytest.raises(ValidationAppError) as exc_ovr:
            chat.start_run_for_case(
                actor,
                case.case_id,
                intake_overrides={**_sample_answers("B1 Intake Guard Co"), "inconsistencies": ["Injected note"], "quote_verified": True},
            )
        assert "inconsistencies" in exc_ovr.value.field_errors
        assert "quote_verified" in exc_ovr.value.field_errors
        assert cases.list_runs(case.case_id, actor=actor) == []

        # 4. Raw user evidence_quote on adjustment_items is stored strictly as user material (never verified LLM quote)
        v2 = cases.add_profile_version(
            case.case_id,
            {
                "adjustment_items": [
                    {
                        "category": "owner_compensation",
                        "description": "Excess founder salary",
                        "amount": "200000",
                        "evidence_quote": "Owner paid $200k above market",
                    }
                ]
            },
            partial_update=True,
            expected_version=1,
            actor=actor,
        )
        assert len(v2.profile.adjustment_schedule.line_items) == 1
        item = v2.profile.adjustment_schedule.line_items[0]
        assert item.inference_source == InferenceSource.USER_EXPLICIT
        assert item.quote_verified is None
        assert v2.profile.cash == Decimal("0") and v2.profile.total_debt is None

        # 5. Simulate inherited v2 server LLM provenance + inconsistency, then partial edit overrides revenue_model
        with psycopg.connect(repo.db_url) as conn:
            ext = conn.execute("SELECT extra FROM company_profiles WHERE id = %s;", (str(v2.profile_id),)).fetchone()[0]
            ext["intake_answers"]["revenue_model"] = "recurring_subscription"
            ext["intake_answers"]["inference_provenance"] = {
                "revenue_model": {
                    "field_name": "revenue_model",
                    "value": "recurring_subscription",
                    "confidence": 0.9,
                    "evidence_quote": "old subscription quote",
                    "quote_verified": True,
                    "source": "llm_inferred",
                }
            }
            ext["intake_answers"]["inconsistencies"] = ["Inferred field 'revenue_model'='recurring_subscription' stale note"]
            conn.execute("UPDATE company_profiles SET extra = %s::jsonb WHERE id = %s;", (json.dumps(ext), str(v2.profile_id)))
            conn.commit()

        v3 = cases.add_profile_version(
            case.case_id,
            {"revenue_model": "one_off_sales"},
            partial_update=True,
            expected_version=2,
            actor=actor,
        )
        assert v3.profile.revenue_model == "one_off_sales"
        assert "revenue_model" not in v3.profile.inference_provenance
        assert not any("revenue_model" in inc for inc in v3.profile.inconsistencies)

        # 6. Untrusted direct domain parser rejects injected provenance
        with pytest.raises(ValueError, match="Server-owned"):
            create_company_profile_from_intake(
                {**_sample_answers("Direct"), "inference_provenance": {"industry": {"field_name": "industry", "value": "it_services"}}},
                trusted_server_metadata=False,
            )
    finally:
        with psycopg.connect(repo.db_url) as conn:
            conn.execute("DELETE FROM cases WHERE id = %s;", (str(case.case_id),))
            conn.execute("DELETE FROM users WHERE email = %s;", (email,))
            conn.commit()
