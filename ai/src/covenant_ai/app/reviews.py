"""Shared review lifecycle, digest verification, and report release application service."""
from __future__ import annotations

import hmac
import json
from typing import Any
from uuid import UUID

import psycopg

from covenant_ai.app.authz import ActorContext, AuthorizationService
from covenant_ai.app.client_reports import (
    CLIENT_RENDERER_VERSION,
    build_client_valuation_report,
    content_sha256_hash,
    render_client_report_artifact,
    suggest_client_report_filename,
)
from covenant_ai.app.errors import (
    ConflictAppError,
    ForbiddenActionError,
    RunNotFoundError,
    ValidationAppError,
)
from covenant_ai.app.telemetry import emit_security_event
from covenant_ai.domain.evidence import inspect_v2_packet_remediation_warnings

MAX_REVIEW_COMMENT_LEN = 2000


def _fail_integrity(
    message: str,
    *,
    reason_code: str,
    run_id: UUID | str | None = None,
    digest: str | None = None,
) -> ConflictAppError:
    emit_security_event(
        "integrity_verification_failed",
        outcome="failed",
        run_id=str(run_id) if run_id else None,
        digest_prefix=str(digest)[:16] if digest else None,
        reason_code=reason_code,
    )
    return ConflictAppError(message)
from covenant_ai.providers.postgres_repo import (
    PostgresCaseRepository,
    compute_client_report_hmac,
    compute_review_event_hash,
    packet_sha256_digest,
    resolve_packet_signing_key,
    verify_client_report_hmac,
    verify_stored_packet_hmac,
)


def compute_packet_digest(packet: dict[str, Any]) -> str:
    """Compute canonical SHA-256 digest matching PostgresCaseRepository.review_report."""
    return packet_sha256_digest(packet)


def _next_review_event_link(
    conn: psycopg.Connection,
    *,
    run_id: UUID,
    stage: str,
    digest: str | None,
    actor_id: UUID | None,
    comment: str | None,
) -> tuple[int, str, str]:
    existing_rows = conn.execute(
        """
        SELECT stage, digest, actor_id, NULL, actor_type, actor_sid,
               comment, created_at, prev_event_hash, event_hash, chain_seq
        FROM report_review_events
        WHERE run_id = %s
        ORDER BY chain_seq ASC NULLS LAST, created_at ASC, id ASC;
        """,
        (str(run_id),),
    ).fetchall()
    chain_status = (
        _verify_review_event_chain([r[:10] for r in existing_rows], str(run_id))
        if existing_rows
        else "unhashed"
    )
    if chain_status in {"broken", "unverified_missing_key"}:
        raise ConflictAppError(
            "Review event audit chain verification failed: signing key unavailable or chain tampered."
        )
    prev_seq = max((int(r[10] or 0) for r in existing_rows), default=0)
    next_seq = max(prev_seq, len(existing_rows)) + 1
    prev_hash = str(existing_rows[-1][9]) if (existing_rows and existing_rows[-1][9]) else "GENESIS"
    key = resolve_packet_signing_key()
    ev_hash = compute_review_event_hash(
        prev_hash=prev_hash,
        run_id=run_id,
        stage=stage,
        digest=digest,
        actor_id=actor_id,
        comment=comment,
        key=key,
    )
    return next_seq, prev_hash, ev_hash


def _verify_review_event_chain(ev_rows: list[tuple[Any, ...]], run_id: str) -> str:
    """Verify hash-chain continuity and HMAC signatures across persisted review events."""
    key = resolve_packet_signing_key()
    expected_prev = "GENESIS"
    saw_hashed = False
    saw_hmac = False
    for e in ev_rows:
        stage, digest, actor_id, _, _, _, comment, _, prev_hash, ev_hash = e
        if not ev_hash:
            if saw_hashed:
                return "broken"
            continue
        saw_hashed = True
        if str(prev_hash or "") != expected_prev:
            return "broken"
        ev_hash_s = str(ev_hash)
        if ev_hash_s.startswith("hmac-sha256:"):
            if key is None:
                return "unverified_missing_key"
            saw_hmac = True
            expected_hash = compute_review_event_hash(
                prev_hash=expected_prev,
                run_id=run_id,
                stage=str(stage),
                digest=digest,
                actor_id=actor_id,
                comment=comment,
                key=key,
            )
        elif ev_hash_s.startswith("sha256:"):
            if key is not None:
                return "broken"
            expected_hash = compute_review_event_hash(
                prev_hash=expected_prev,
                run_id=run_id,
                stage=str(stage),
                digest=digest,
                actor_id=actor_id,
                comment=comment,
                key=None,
            )
        else:
            return "broken"
        if not hmac.compare_digest(ev_hash_s, expected_hash):
            return "broken"
        expected_prev = ev_hash_s
    if not saw_hashed:
        return "unhashed"
    return "verified_hmac_sha256" if saw_hmac else "verified_sha256_chain"


class ReviewService:
    """Coordinates draft submission, peer/snapshot review, changes_requested, and release."""

    def __init__(self, repo: PostgresCaseRepository) -> None:
        self.repo = repo
        self.authz = AuthorizationService(repo.db_url)

    @staticmethod
    def _latest_client_version(conn: psycopg.Connection, run_id: UUID) -> tuple[Any, ...] | None:
        return conn.execute(
            """
            SELECT client_version, packet_digest, renderer_version, model_payload,
                   content_md, content_hash, content_hmac, status,
                   created_by, submitted_by, reviewed_by, released_by
            FROM client_report_versions
            WHERE run_id = %s
            ORDER BY client_version DESC
            LIMIT 1;
            """,
            (str(run_id),),
        ).fetchone()

    @staticmethod
    def _latest_released_client_version(conn: psycopg.Connection, run_id: UUID) -> tuple[Any, ...] | None:
        return conn.execute(
            """
            SELECT client_version, packet_digest, renderer_version, model_payload,
                   content_md, content_hash, content_hmac, status,
                   created_by, submitted_by, reviewed_by, released_by
            FROM client_report_versions
            WHERE run_id = %s AND status = 'released'
            ORDER BY client_version DESC
            LIMIT 1;
            """,
            (str(run_id),),
        ).fetchone()

    @staticmethod
    def _max_client_version_number(conn: psycopg.Connection, run_id: UUID) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(client_version), 0) FROM client_report_versions WHERE run_id = %s;",
            (str(run_id),),
        ).fetchone()
        return int(row[0] or 0) if row else 0

    @staticmethod
    def _verify_client_row_integrity(
        row: tuple[Any, ...],
        *,
        run_id: UUID,
        packet_digest: str,
        live_hash: str,
        require_hmac: bool = True,
    ) -> str:
        c_ver = int(row[0])
        if str(row[1]) != packet_digest or str(row[2]) != CLIENT_RENDERER_VERSION:
            raise ConflictAppError("Client report version is stale relative to current packet or renderer.")
        stored_hash = str(row[5])
        actual_hash = content_sha256_hash(str(row[4]))
        if not hmac.compare_digest(actual_hash, stored_hash):
            raise _fail_integrity(
                "Client report integrity check failed: stored bytes do not match hash.",
                reason_code="client_report_hash_mismatch",
                run_id=run_id,
                digest=packet_digest,
            )
        if not hmac.compare_digest(stored_hash, live_hash):
            raise _fail_integrity(
                "Client report integrity check failed: rendered artifact changed.",
                reason_code="client_report_render_drift",
                run_id=run_id,
                digest=packet_digest,
            )
        try:
            return verify_client_report_hmac(
                run_id,
                packet_digest,
                c_ver,
                stored_hash,
                row[6],
                require_verified=require_hmac,
            )
        except ValueError as exc:
            raise _fail_integrity(
                str(exc),
                reason_code="client_report_hmac_failed",
                run_id=run_id,
                digest=packet_digest,
            ) from exc

    @staticmethod
    def _describe_client_status(
        conn: psycopg.Connection,
        *,
        run_id: UUID,
        packet: dict[str, Any],
        packet_digest: str,
        review_status: str,
    ) -> dict[str, Any]:
        report_obj, live_md, live_hash = render_client_report_artifact(packet)
        latest = ReviewService._latest_client_version(conn, run_id)
        released = ReviewService._latest_released_client_version(conn, run_id)
        approval = conn.execute(
            "SELECT digest, client_version, client_content_hash, client_content_hmac FROM report_approvals WHERE run_id = %s;",
            (str(run_id),),
        ).fetchone()
        max_ver = ReviewService._max_client_version_number(conn, run_id)

        integrity_ok = True
        status = "draft"
        client_ver = max_ver + 1
        active_row = latest

        if latest is not None:
            same_binding = (
                str(latest[1]) == packet_digest
                and str(latest[2]) == CLIENT_RENDERER_VERSION
                and str(latest[5]) == live_hash
            )
            if same_binding:
                client_ver = int(latest[0])
                status = str(latest[7])
                try:
                    ReviewService._verify_client_row_integrity(
                        latest,
                        run_id=run_id,
                        packet_digest=packet_digest,
                        live_hash=live_hash,
                        require_hmac=False,
                    )
                except ConflictAppError:
                    integrity_ok = False
            elif review_status == "released":
                status = "outdated"
        elif review_status == "released":
            status = "unreviewed_legacy"

        released_matches = False
        if released is not None and approval is not None:
            try:
                hmac_state = ReviewService._verify_client_row_integrity(
                    released,
                    run_id=run_id,
                    packet_digest=packet_digest,
                    live_hash=live_hash,
                    require_hmac=True,
                )
                app_ver = approval[1]
                app_hash = approval[2]
                app_hmac = approval[3]
                if (
                    hmac_state != "unverified_missing_key"
                    and str(approval[0]) == packet_digest
                    and app_ver is not None
                    and int(app_ver) == int(released[0])
                    and str(app_hash or "") == str(released[5])
                ):
                    verify_client_report_hmac(
                        run_id,
                        packet_digest,
                        int(released[0]),
                        str(released[5]),
                        app_hmac,
                        require_verified=True,
                    )
                    released_matches = True
            except (ConflictAppError, ValueError):
                released_matches = False

        needs_client_review = review_status == "released" and not released_matches
        return {
            "client_version": client_ver,
            "renderer_version": CLIENT_RENDERER_VERSION,
            "content_hash": live_hash,
            "status": status,
            "integrity_ok": integrity_ok,
            "needs_client_review": needs_client_review,
            "can_download": bool(review_status == "released" and released_matches and integrity_ok),
            "submitted_by": str(active_row[9]) if active_row and active_row[9] else None,
            "reviewed_by": str(active_row[10]) if active_row and active_row[10] else None,
            "released_by": str(active_row[11]) if active_row and active_row[11] else None,
            "report": report_obj,
            "content_md": live_md,
        }

    def get_frozen_packet_internal(self, thread_id: str) -> dict[str, Any]:
        """Load canonical frozen packet strictly for trusted internal service finalization."""
        try:
            pkt = self.repo.review_report(thread_id)
        except ValueError as exc:
            if "integrity" in str(exc).lower() or "hmac" in str(exc).lower():
                raise ConflictAppError(str(exc)) from exc
            raise
        return self._enrich_review_metadata(pkt)

    def get_legacy_cli_packet(self, thread_id: str) -> dict[str, Any]:
        """Load frozen packet strictly for legacy_cli runs; reject web_managed ownership crossings."""
        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            row = conn.execute(
                """
                SELECT c.management_mode
                FROM analysis_runs r
                JOIN cases c ON c.id = r.case_id
                WHERE r.thread_id = %s;
                """,
                (thread_id,),
            ).fetchone()
        if row is None:
            raise RunNotFoundError("No run found for thread.")
        if str(row[0]) == "web_managed":
            raise ForbiddenActionError(
                "Web-managed cases require authenticated web access instead of local CLI report access."
            )
        return self.get_frozen_packet_internal(thread_id)

    def get_frozen_packet(
        self,
        thread_id: str,
        *,
        actor: ActorContext,
    ) -> dict[str, Any]:
        """Load canonical frozen packet after enforcing case membership RBAC."""
        case_id = self.authz.resolve_case_id_for_thread(thread_id)
        self.authz.require_can_view_case(actor, case_id)
        return self.get_frozen_packet_internal(thread_id)

    def get_frozen_packet_by_run(
        self,
        run_id: UUID,
        *,
        actor: ActorContext,
    ) -> dict[str, Any]:
        case_id = self.authz.resolve_case_id_for_run(run_id)
        self.authz.require_can_view_case(actor, case_id)
        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            row = conn.execute("SELECT thread_id FROM analysis_runs WHERE id = %s;", (str(run_id),)).fetchone()
        if row is None or not row[0]:
            raise RunNotFoundError("Analysis run not found.")
        return self.get_frozen_packet(str(row[0]), actor=actor)

    def approve_legacy_windows_sid(self, thread_id: str, digest: str) -> dict[str, Any]:
        """Legacy local CLI sign-off bound strictly to legacy_cli management_mode."""
        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            row = conn.execute(
                """
                SELECT r.id, c.management_mode
                FROM analysis_runs r
                JOIN cases c ON c.id = r.case_id
                WHERE r.thread_id = %s;
                """,
                (thread_id,),
            ).fetchone()
            if row is None:
                raise RunNotFoundError("No run found for thread.")
            run_id = UUID(str(row[0]))
            if str(row[1]) == "web_managed":
                raise ForbiddenActionError(
                    "Web-managed cases require authenticated web reviewer/admin sign-off instead of local CLI SID."
                )
            ev_rows = conn.execute(
                """
                SELECT stage, digest, actor_id, NULL, actor_type, actor_sid,
                       comment, created_at, prev_event_hash, event_hash
                FROM report_review_events
                WHERE run_id = %s
                ORDER BY chain_seq ASC NULLS LAST, created_at ASC, id ASC;
                """,
                (str(run_id),),
            ).fetchall()
            if ev_rows and _verify_review_event_chain(ev_rows, str(run_id)) in {"broken", "unverified_missing_key"}:
                raise ConflictAppError(
                    "Review event audit chain verification failed: signing key unavailable or chain tampered."
                )
        try:
            return self.repo.review_report(thread_id, digest)
        except ValueError as exc:
            msg = str(exc).lower()
            if "integrity" in msg or "hmac" in msg or "signing key" in msg:
                raise ConflictAppError(str(exc)) from exc
            raise

    @staticmethod
    def _upsert_submitted_client_version(
        conn: psycopg.Connection,
        *,
        run_id: UUID,
        packet: dict[str, Any],
        packet_digest: str,
        actor_id: UUID,
        require_fresh: bool = False,
    ) -> tuple[int, str, str | None]:
        report_obj, content_md, content_hash = render_client_report_artifact(packet)
        latest = ReviewService._latest_client_version(conn, run_id)
        signing_key = resolve_packet_signing_key()
        if (
            not require_fresh
            and latest is not None
            and str(latest[1]) == packet_digest
            and str(latest[2]) == CLIENT_RENDERER_VERSION
            and str(latest[5]) == content_hash
            and str(latest[7]) in {"draft", "submitted"}
        ):
            client_ver = int(latest[0])
            c_hmac = (
                compute_client_report_hmac(run_id, packet_digest, client_ver, content_hash, signing_key)
                if signing_key is not None
                else None
            )
            conn.execute(
                """
                UPDATE client_report_versions
                SET status = 'submitted',
                    submitted_by = %s,
                    submitted_at = CURRENT_TIMESTAMP,
                    content_hmac = %s
                WHERE run_id = %s AND client_version = %s;
                """,
                (str(actor_id), c_hmac, str(run_id), client_ver),
            )
            return client_ver, content_hash, c_hmac

        if latest is not None and str(latest[7]) in {"draft", "submitted", "reviewed"}:
            conn.execute(
                """
                UPDATE client_report_versions
                SET status = 'superseded'
                WHERE run_id = %s AND client_version = %s;
                """,
                (str(run_id), int(latest[0])),
            )

        next_ver = ReviewService._max_client_version_number(conn, run_id) + 1
        c_hmac = (
            compute_client_report_hmac(run_id, packet_digest, next_ver, content_hash, signing_key)
            if signing_key is not None
            else None
        )
        conn.execute(
            """
            INSERT INTO client_report_versions (
                run_id, client_version, packet_digest, renderer_version,
                model_payload, content_md, content_hash, content_hmac,
                status, created_by, submitted_by, submitted_at
            ) VALUES (
                %s, %s, %s, %s,
                %s::jsonb, %s, %s, %s,
                'submitted', %s, %s, CURRENT_TIMESTAMP
            );
            """,
            (
                str(run_id),
                next_ver,
                packet_digest,
                CLIENT_RENDERER_VERSION,
                json.dumps(report_obj.model_dump(mode="json")),
                content_md,
                content_hash,
                c_hmac,
                str(actor_id),
                str(actor_id),
            ),
        )
        return next_ver, content_hash, c_hmac

    @staticmethod
    def _advance_client_review(
        conn: psycopg.Connection,
        *,
        run_id: UUID,
        packet: dict[str, Any],
        packet_digest: str,
        actor_id: UUID,
        approved: bool,
        client_version: int | None,
        client_content_hash: str | None,
        fallback_submitter_id: UUID | None = None,
    ) -> tuple[int, str]:
        report_obj, live_md, live_hash = render_client_report_artifact(packet)
        if client_content_hash is not None and not hmac.compare_digest(client_content_hash, live_hash):
            raise ConflictAppError(
                "Client report preview changed or is out of date; reload preview before recording a review decision."
            )
        latest = ReviewService._latest_client_version(conn, run_id)
        signing_key = resolve_packet_signing_key()
        if latest is None:
            if fallback_submitter_id is None:
                raise ConflictAppError("No submitted client report version exists for review.")
            if client_version is not None and client_version != 1:
                raise ConflictAppError("Client report version mismatch against unrecorded legacy submission.")
            client_ver = ReviewService._max_client_version_number(conn, run_id) + 1
            c_hmac = (
                compute_client_report_hmac(run_id, packet_digest, client_ver, live_hash, signing_key)
                if signing_key is not None
                else None
            )
            new_stage = "reviewed" if approved else "changes_requested"
            conn.execute(
                """
                INSERT INTO client_report_versions (
                    run_id, client_version, packet_digest, renderer_version,
                    model_payload, content_md, content_hash, content_hmac,
                    status, created_by, submitted_by, submitted_at, reviewed_by, reviewed_at
                ) VALUES (
                    %s, %s, %s, %s,
                    %s::jsonb, %s, %s, %s,
                    %s, %s, %s, CURRENT_TIMESTAMP, %s, CURRENT_TIMESTAMP
                );
                """,
                (
                    str(run_id),
                    client_ver,
                    packet_digest,
                    CLIENT_RENDERER_VERSION,
                    json.dumps(report_obj.model_dump(mode="json")),
                    live_md,
                    live_hash,
                    c_hmac,
                    new_stage,
                    str(fallback_submitter_id),
                    str(fallback_submitter_id),
                    str(actor_id),
                ),
            )
            return client_ver, live_hash

        client_ver = int(latest[0])
        if client_version is not None and client_version != client_ver:
            raise ConflictAppError("Client report version mismatch; reload preview before reviewing.")
        if str(latest[7]) != "submitted":
            raise ConflictAppError(f"Client report version must be in submitted status (current: {latest[7]!r}).")
        for uid_val in (latest[8], latest[9]):
            if uid_val is not None and UUID(str(uid_val)) == actor_id:
                raise ForbiddenActionError(
                    "Maker-checker policy: client report submitter cannot review their own submission."
                )
        ReviewService._verify_client_row_integrity(
            latest,
            run_id=run_id,
            packet_digest=packet_digest,
            live_hash=live_hash,
            require_hmac=True,
        )
        new_stage = "reviewed" if approved else "changes_requested"
        conn.execute(
            """
            UPDATE client_report_versions
            SET status = %s, reviewed_by = %s, reviewed_at = CURRENT_TIMESTAMP
            WHERE run_id = %s AND client_version = %s;
            """,
            (new_stage, str(actor_id), str(run_id), client_ver),
        )
        return client_ver, live_hash

    @staticmethod
    def _finalize_client_release(
        conn: psycopg.Connection,
        *,
        run_id: UUID,
        packet: dict[str, Any],
        packet_digest: str,
        actor_id: UUID,
        client_version: int | None,
        client_content_hash: str | None,
    ) -> tuple[int, str, str | None]:
        _, _, live_hash = render_client_report_artifact(packet)
        if client_content_hash is not None and not hmac.compare_digest(client_content_hash, live_hash):
            raise ConflictAppError(
                "Client report preview changed or is out of date; reload preview before releasing."
            )
        latest = ReviewService._latest_client_version(conn, run_id)
        if latest is None or str(latest[7]) != "reviewed":
            raise ConflictAppError(
                "Release blocked: client report deliverable has not been reviewed for the current version."
            )
        client_ver = int(latest[0])
        if client_version is not None and client_version != client_ver:
            raise ConflictAppError("Client report version mismatch; reload preview before releasing.")
        if latest[10] is None:
            raise ConflictAppError("Release requires a recorded client report reviewer sign-off.")
        for uid_val in (latest[8], latest[9], latest[10]):
            if uid_val is not None and UUID(str(uid_val)) == actor_id:
                raise ForbiddenActionError(
                    "Maker-checker policy: release_admin must be distinct from client report creator, submitter, and reviewer."
                )
        ReviewService._verify_client_row_integrity(
            latest,
            run_id=run_id,
            packet_digest=packet_digest,
            live_hash=live_hash,
            require_hmac=True,
        )
        signing_key = resolve_packet_signing_key()
        client_hmac = (
            compute_client_report_hmac(run_id, packet_digest, client_ver, live_hash, signing_key)
            if signing_key is not None
            else None
        )
        conn.execute(
            """
            UPDATE client_report_versions
            SET status = 'superseded'
            WHERE run_id = %s AND status = 'released' AND client_version <> %s;
            """,
            (str(run_id), client_ver),
        )
        conn.execute(
            """
            UPDATE client_report_versions
            SET status = 'released', released_by = %s, released_at = CURRENT_TIMESTAMP, content_hmac = %s
            WHERE run_id = %s AND client_version = %s;
            """,
            (str(actor_id), client_hmac, str(run_id), client_ver),
        )
        return client_ver, live_hash, client_hmac

    def _enrich_review_metadata(self, packet: dict[str, Any]) -> dict[str, Any]:
        run_id = packet.get("run_id")
        if not run_id:
            return packet
        run_uuid = UUID(str(run_id))
        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            row = conn.execute(
                "SELECT review_status, review_comment FROM analysis_runs WHERE id = %s;",
                (str(run_id),),
            ).fetchone()
            ev_rows = conn.execute(
                """
                SELECT e.stage, e.digest, e.actor_id, u.email, e.actor_type, e.actor_sid,
                       e.comment, e.created_at, e.prev_event_hash, e.event_hash
                FROM report_review_events e
                LEFT JOIN users u ON u.id = e.actor_id
                WHERE e.run_id = %s
                ORDER BY e.chain_seq ASC NULLS LAST, e.created_at ASC, e.id ASC;
                """,
                (str(run_id),),
            ).fetchall()
            review_status = str(row[0]) if row else "draft"
            if packet.get("release_status") == "approved" and review_status != "released":
                review_status = "released"
            client_meta: dict[str, Any] | None = None
            try:
                described = self._describe_client_status(
                    conn,
                    run_id=run_uuid,
                    packet=packet,
                    packet_digest=compute_packet_digest(packet),
                    review_status=review_status,
                )
                client_meta = {
                    k: v
                    for k, v in described.items()
                    if k not in {"report", "content_md"}
                }
            except ValueError:
                client_meta = None
        events = [
            {
                "stage": str(e[0]),
                "digest": e[1],
                "actor_id": str(e[2]) if e[2] else None,
                "actor_email": str(e[3]) if e[3] else None,
                "actor_type": str(e[4]),
                "actor_sid": e[5],
                "comment": e[6],
                "created_at": e[7].isoformat(),
                "event_hash": e[9],
            }
            for e in ev_rows
        ]
        chain_status = _verify_review_event_chain(ev_rows, str(run_id))
        if chain_status == "broken":
            raise _fail_integrity(
                "Review event audit chain verification failed (possible DB tampering).",
                reason_code="review_chain_broken",
                run_id=run_id,
            )
        out = {
            **packet,
            "review_status": review_status,
            "review_comment": row[1] if row else None,
            "review_chain_status": chain_status,
            "review_events": events,
        }
        if client_meta is not None:
            out["client_report"] = client_meta
        return out

    def submit_for_review(
        self, actor: ActorContext, run_id: UUID, *, expected_digest: str | None = None,
    ) -> dict[str, Any]:
        """Analyst submits a completed frozen draft snapshot to reviewer queue."""
        case_id = self.authz.resolve_case_id_for_run(run_id)
        self.authz.require_can_submit_report(actor, case_id)

        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            u_live = conn.execute(
                "SELECT is_active, credentials_verified FROM users WHERE id = %s FOR SHARE;",
                (str(actor.user_id),),
            ).fetchone()
            if u_live is None or not bool(u_live[0]) or not bool(u_live[1]):
                raise ForbiddenActionError("User account is locked or unverified.")
            row = conn.execute(
                "SELECT r.status, r.review_status, r.review_packet, r.thread_id, r.packet_hmac, c.status, c.owner_id "
                "FROM analysis_runs r JOIN cases c ON c.id=r.case_id WHERE r.id=%s "
                "FOR UPDATE OF r FOR SHARE OF c;",
                (str(run_id),),
            ).fetchone()
            if row is None:
                raise RunNotFoundError("Analysis run not found.")
            m_live = conn.execute(
                "SELECT role FROM case_memberships WHERE case_id = %s AND user_id = %s FOR SHARE;",
                (str(case_id), str(actor.user_id)),
            ).fetchone()
            is_owner = row[6] is not None and UUID(str(row[6])) == actor.user_id
            m_role = str(m_live[0]) if m_live else None
            if (not is_owner and m_role is None) or m_role in {"reviewer", "release_admin"}:
                raise ForbiddenActionError("Submitter case permission is no longer valid.")
            if row[5] == "archived":
                raise ConflictAppError("Restore the case before submitting a report.")
            if str(row[0]) != "completed" or not row[2]:
                raise ConflictAppError("Only completed runs with a frozen report packet can be submitted.")
            if str(row[1]) not in {"draft", "changes_requested"}:
                raise ConflictAppError(f"Cannot submit report from review_status={row[1]!r}.")
            digest = compute_packet_digest(row[2])
            if expected_digest is not None and expected_digest != digest:
                raise ConflictAppError("Packet changed. Reload and inspect the report before submitting.")
            try:
                verify_stored_packet_hmac(run_id, digest, row[4], require_verified=True)
            except ValueError as exc:
                raise ConflictAppError(str(exc)) from exc
            client_ver, client_hash, _ = self._upsert_submitted_client_version(
                conn,
                run_id=run_id,
                packet=row[2],
                packet_digest=digest,
                actor_id=actor.user_id,
                require_fresh=(str(row[1]) == "changes_requested"),
            )
            chain_seq, prev_hash, ev_hash = _next_review_event_link(
                conn, run_id=run_id, stage="submitted", digest=digest, actor_id=actor.user_id, comment=None
            )
            conn.execute(
                """
                UPDATE analysis_runs
                SET review_status = 'submitted', submitted_at = CURRENT_TIMESTAMP, submitted_by = %s
                WHERE id = %s;
                """,
                (str(actor.user_id), str(run_id)),
            )
            conn.execute(
                """
                INSERT INTO report_review_events (
                    run_id, stage, digest, client_version, client_content_hash,
                    chain_seq, prev_event_hash, event_hash, actor_id, actor_type
                ) VALUES (%s, 'submitted', %s, %s, %s, %s, %s, %s, %s, 'web_user');
                """,
                (str(run_id), digest, client_ver, client_hash, chain_seq, prev_hash, ev_hash, str(actor.user_id)),
            )
            conn.execute(
                """
                INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                VALUES (%s, 'report_submitted', 'analysis_runs', %s, %s::jsonb);
                """,
                (
                    str(actor.user_id),
                    str(run_id),
                    json.dumps(
                        {
                            "digest": digest,
                            "client_version": client_ver,
                            "client_content_hash": client_hash,
                            "event_hash": ev_hash,
                        }
                    ),
                ),
            )
            conn.commit()
        return self.get_frozen_packet(str(row[3]), actor=actor)

    def review_decision(
        self,
        actor: ActorContext,
        run_id: UUID,
        *,
        digest: str,
        approved: bool,
        comment: str | None = None,
        client_version: int | None = None,
        client_content_hash: str | None = None,
    ) -> dict[str, Any]:
        """Reviewer approves ('reviewed') or returns ('changes_requested') exact digest."""
        case_id = self.authz.resolve_case_id_for_run(run_id)
        self.authz.require_can_review_report(actor, case_id)
        clean_comment = (comment or "").strip()
        if len(clean_comment) > MAX_REVIEW_COMMENT_LEN:
            raise ValidationAppError(
                f"Review comment must be at most {MAX_REVIEW_COMMENT_LEN} characters.",
                field_errors={"comment": f"Maximum {MAX_REVIEW_COMMENT_LEN} characters allowed."},
            )
        if not approved and not clean_comment:
            raise ValidationAppError(
                "A reason comment is required when requesting changes.",
                field_errors={"comment": "Provide a clear reason for requested changes."},
            )

        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            u_live = conn.execute(
                "SELECT is_active, credentials_verified FROM users WHERE id = %s FOR SHARE;",
                (str(actor.user_id),),
            ).fetchone()
            if u_live is None or not bool(u_live[0]) or not bool(u_live[1]):
                raise ForbiddenActionError("Reviewer account is locked or unverified.")
            m_live = conn.execute(
                "SELECT role FROM case_memberships WHERE case_id = %s AND user_id = %s FOR SHARE;",
                (str(case_id), str(actor.user_id)),
            ).fetchone()
            if m_live is None or str(m_live[0]) != "reviewer":
                raise ForbiddenActionError("Assigned reviewer membership is no longer valid.")
            row = conn.execute(
                """
                SELECT r.status, r.review_status, r.review_packet, r.thread_id,
                       c.owner_id, r.submitted_by, r.packet_hmac, c.status
                FROM analysis_runs r
                JOIN cases c ON c.id = r.case_id
                WHERE r.id = %s FOR UPDATE OF r FOR SHARE OF c;
                """,
                (str(run_id),),
            ).fetchone()
            if row is None or not row[2]:
                raise RunNotFoundError("Frozen review packet not found.")
            c_owner_id, submitted_by, stored_hmac = row[4], row[5], row[6]
            if row[7] == "archived":
                raise ConflictAppError("Restore the case before reviewing a report.")
            if c_owner_id is not None and UUID(str(c_owner_id)) == actor.user_id:
                raise ForbiddenActionError("Maker-checker policy: case owner cannot review their own case.")
            if submitted_by is not None and UUID(str(submitted_by)) == actor.user_id:
                raise ForbiddenActionError("Maker-checker policy: report submitter cannot review their own submission.")
            if str(row[1]) != "submitted":
                raise ConflictAppError(f"Review requires submitted status (current: {row[1]!r}).")
            live_digest = compute_packet_digest(row[2])
            if live_digest != digest:
                raise ConflictAppError("Digest mismatch: viewed report differs from frozen snapshot.")
            try:
                verify_stored_packet_hmac(run_id, live_digest, stored_hmac, require_verified=True)
            except ValueError as exc:
                raise ConflictAppError(str(exc)) from exc

            client_ver, client_hash = self._advance_client_review(
                conn,
                run_id=run_id,
                packet=row[2],
                packet_digest=live_digest,
                actor_id=actor.user_id,
                approved=approved,
                client_version=client_version,
                client_content_hash=client_content_hash,
                fallback_submitter_id=UUID(str(submitted_by)) if submitted_by is not None else None,
            )
            new_stage = "reviewed" if approved else "changes_requested"
            chain_seq, prev_hash, ev_hash = _next_review_event_link(
                conn,
                run_id=run_id,
                stage=new_stage,
                digest=live_digest,
                actor_id=actor.user_id,
                comment=clean_comment or None,
            )
            conn.execute(
                """
                UPDATE analysis_runs
                SET review_status = %s, reviewed_at = CURRENT_TIMESTAMP, reviewed_by = %s,
                    review_comment = %s
                WHERE id = %s;
                """,
                (new_stage, str(actor.user_id), clean_comment or None, str(run_id)),
            )
            conn.execute(
                """
                INSERT INTO report_review_events (
                    run_id, stage, digest, client_version, client_content_hash,
                    chain_seq, prev_event_hash, event_hash, actor_id, actor_type, comment
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'web_user', %s);
                """,
                (
                    str(run_id),
                    new_stage,
                    live_digest,
                    client_ver,
                    client_hash,
                    chain_seq,
                    prev_hash,
                    ev_hash,
                    str(actor.user_id),
                    clean_comment or None,
                ),
            )
            conn.execute(
                """
                INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                VALUES (%s, %s, 'analysis_runs', %s, %s::jsonb);
                """,
                (
                    str(actor.user_id),
                    f"report_{new_stage}",
                    str(run_id),
                    json.dumps(
                        {
                            "digest": live_digest,
                            "client_version": client_ver,
                            "client_content_hash": client_hash,
                            "has_comment": bool(clean_comment),
                            "event_hash": ev_hash,
                        }
                    ),
                ),
            )
            conn.commit()
        return self.get_frozen_packet(str(row[3]), actor=actor)

    def release_report(
        self,
        actor: ActorContext,
        run_id: UUID,
        *,
        digest: str,
        acknowledge_warnings: bool = False,
        client_version: int | None = None,
        client_content_hash: str | None = None,
    ) -> dict[str, Any]:
        """Idempotently release a reviewed digest for client export under report.release."""
        case_id = self.authz.resolve_case_id_for_run(run_id)
        self.authz.require_can_release_report(actor, case_id)

        already_released_tid: str | None = None
        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            u_live = conn.execute(
                "SELECT is_active, credentials_verified, can_release_report FROM users WHERE id = %s FOR SHARE;",
                (str(actor.user_id),),
            ).fetchone()
            if u_live is None or not bool(u_live[0]) or not bool(u_live[1]):
                raise ForbiddenActionError("Release account is locked or unverified.")
            if not bool(u_live[2]):
                raise ForbiddenActionError("Account lacks active report.release permission.")
            m_live = conn.execute(
                "SELECT role FROM case_memberships WHERE case_id = %s AND user_id = %s FOR SHARE;",
                (str(case_id), str(actor.user_id)),
            ).fetchone()
            if m_live is None or str(m_live[0]) != "release_admin":
                raise ForbiddenActionError("Assigned release_admin membership is no longer valid.")
            row = conn.execute(
                """
                SELECT r.status, r.review_status, r.review_packet, r.thread_id,
                       c.owner_id, r.submitted_by, r.reviewed_by, r.packet_hmac, c.status
                FROM analysis_runs r
                JOIN cases c ON c.id = r.case_id
                WHERE r.id = %s FOR UPDATE OF r FOR SHARE OF c;
                """,
                (str(run_id),),
            ).fetchone()
            if row is None or not row[2]:
                raise RunNotFoundError("Frozen review packet not found.")
            packet = row[2]
            thread_id = str(row[3])
            c_owner_id, submitted_by, reviewed_by, stored_hmac = row[4], row[5], row[6], row[7]
            if row[8] == "archived" and row[1] != "released":
                raise ConflictAppError("Restore the case before releasing a report.")
            forbidden_actors = {
                UUID(str(uid)) for uid in (c_owner_id, submitted_by, reviewed_by) if uid is not None
            }
            if actor.user_id in forbidden_actors:
                raise ForbiddenActionError(
                    "Maker-checker policy: release_admin must be distinct from case owner, submitter, and reviewer."
                )
            live_digest = compute_packet_digest(packet)
            if live_digest != digest:
                raise ConflictAppError("Digest mismatch: release must target the exact reviewed digest.")
            try:
                verify_stored_packet_hmac(run_id, live_digest, stored_hmac, require_verified=True)
            except ValueError as exc:
                raise ConflictAppError(str(exc)) from exc

            verdict = str(packet.get("audit_verdict") or "").lower()
            if verdict not in {"pass", "warn"}:
                raise ConflictAppError(
                    f"Release blocked: audit_verdict={verdict!r} is incomplete or failed."
                )

            cur_stage = str(row[1])
            if cur_stage == "released":
                existing_app = conn.execute(
                    "SELECT digest, client_version, client_content_hash FROM report_approvals WHERE run_id = %s;",
                    (str(run_id),),
                ).fetchone()
                if (
                    existing_app
                    and existing_app[0] == live_digest
                    and (client_version is None or existing_app[1] == client_version)
                    and (client_content_hash is None or existing_app[2] == client_content_hash)
                ):
                    already_released_tid = thread_id
                else:
                    raise ConflictAppError("Run was already released under a different state.")
            elif cur_stage != "reviewed":
                raise ConflictAppError(f"Release requires reviewed status (current: {cur_stage!r}).")
            elif reviewed_by is None:
                raise ConflictAppError("Release requires a recorded reviewer sign-off.")

            if already_released_tid is None:
                findings = packet.get("audit_findings") or []
                if verdict == "warn" and not acknowledge_warnings:
                    raise ValidationAppError(
                        "Audit verdict is WARN; review audit findings and confirm acknowledgement before releasing.",
                        field_errors={"acknowledge_warnings": "Acknowledge audit warnings to release."},
                    )

                client_ver, client_hash, client_hmac = self._finalize_client_release(
                    conn,
                    run_id=run_id,
                    packet=packet,
                    packet_digest=live_digest,
                    actor_id=actor.user_id,
                    client_version=client_version,
                    client_content_hash=client_content_hash,
                )
                rel_comment = f"Warnings acknowledged ({len(findings)} findings)" if verdict == "warn" else None
                chain_seq, prev_hash, ev_hash = _next_review_event_link(
                    conn,
                    run_id=run_id,
                    stage="released",
                    digest=live_digest,
                    actor_id=actor.user_id,
                    comment=rel_comment,
                )
                conn.execute(
                    """
                    UPDATE analysis_runs
                    SET review_status = 'released', released_at = CURRENT_TIMESTAMP, released_by = %s
                    WHERE id = %s;
                    """,
                    (str(actor.user_id), str(run_id)),
                )
                conn.execute(
                    """
                    INSERT INTO report_approvals (
                        run_id, digest, packet_hmac, client_version, client_content_hash, client_content_hmac,
                        reviewer_sid, actor_id, actor_type
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'web_user')
                    ON CONFLICT (run_id) DO NOTHING;
                    """,
                    (
                        str(run_id),
                        live_digest,
                        stored_hmac,
                        client_ver,
                        client_hash,
                        client_hmac,
                        f"web:{actor.user_id}",
                        str(actor.user_id),
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO report_review_events (
                        run_id, stage, digest, client_version, client_content_hash,
                        chain_seq, prev_event_hash, event_hash, actor_id, actor_type, comment
                    ) VALUES (%s, 'released', %s, %s, %s, %s, %s, %s, %s, 'web_user', %s);
                    """,
                    (
                        str(run_id),
                        live_digest,
                        client_ver,
                        client_hash,
                        chain_seq,
                        prev_hash,
                        ev_hash,
                        str(actor.user_id),
                        rel_comment,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                    VALUES (%s, 'report_released', 'analysis_runs', %s, %s::jsonb);
                    """,
                    (
                        str(actor.user_id),
                        str(run_id),
                        json.dumps(
                            {
                                "digest": live_digest,
                                "client_version": client_ver,
                                "client_content_hash": client_hash,
                                "event_hash": ev_hash,
                                "audit_verdict": verdict,
                                "warnings_acknowledged": bool(acknowledge_warnings),
                            }
                        ),
                    ),
                )
                conn.commit()
        return self.get_frozen_packet(already_released_tid or thread_id, actor=actor)

    def get_client_report_preview(self, actor: ActorContext, run_id: UUID) -> dict[str, Any]:
        """Read-only preview of deterministic ClientValuationReport and binding metadata."""
        case_id = self.authz.resolve_case_id_for_run(run_id)
        self.authz.require_can_view_case(actor, case_id)

        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            row = conn.execute(
                """
                SELECT r.status, r.review_status, r.review_packet, r.thread_id
                FROM analysis_runs r
                WHERE r.id = %s;
                """,
                (str(run_id),),
            ).fetchone()
            if row is None or not row[2]:
                raise RunNotFoundError("Frozen review packet not found.")
            ev_rows = conn.execute(
                """
                SELECT stage, digest, actor_id, NULL, actor_type, actor_sid,
                       comment, created_at, prev_event_hash, event_hash
                FROM report_review_events
                WHERE run_id = %s
                ORDER BY chain_seq ASC NULLS LAST, created_at ASC, id ASC;
                """,
                (str(run_id),),
            ).fetchall()
            chain_status = _verify_review_event_chain(ev_rows, str(run_id)) if ev_rows else "unhashed"
            if chain_status == "broken":
                raise ConflictAppError("Review event audit chain verification failed.")
            packet = row[2]
            digest = compute_packet_digest(packet)
            described = self._describe_client_status(
                conn,
                run_id=run_id,
                packet=packet,
                packet_digest=digest,
                review_status=str(row[1]),
            )

        return {
            "run_id": str(run_id),
            "thread_id": str(row[3]),
            "packet_digest": digest,
            "client_version": described["client_version"],
            "renderer_version": described["renderer_version"],
            "content_hash": described["content_hash"],
            "content_md": described["content_md"],
            "status": described["status"],
            "integrity_ok": described["integrity_ok"],
            "needs_client_review": described["needs_client_review"],
            "can_download": described["can_download"],
            "submitted_by": described["submitted_by"],
            "reviewed_by": described["reviewed_by"],
            "released_by": described["released_by"],
            "review_status": str(row[1]),
            "audit_verdict": str(packet.get("audit_verdict") or ""),
            "report": described["report"].model_dump(mode="json"),
        }

    def submit_client_report_version(
        self,
        actor: ActorContext,
        run_id: UUID,
        *,
        expected_digest: str | None = None,
    ) -> dict[str, Any]:
        """Submit a successor client report artifact on a historically released packet without mutating the packet."""
        case_id = self.authz.resolve_case_id_for_run(run_id)
        self.authz.require_can_submit_report(actor, case_id)

        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            u_live = conn.execute(
                "SELECT is_active, credentials_verified FROM users WHERE id = %s FOR SHARE;",
                (str(actor.user_id),),
            ).fetchone()
            if u_live is None or not bool(u_live[0]) or not bool(u_live[1]):
                raise ForbiddenActionError("User account is locked or unverified.")
            row = conn.execute(
                """
                SELECT r.status, r.review_status, r.review_packet, r.packet_hmac, c.status, c.owner_id
                FROM analysis_runs r
                JOIN cases c ON c.id = r.case_id
                WHERE r.id = %s FOR UPDATE OF r FOR SHARE OF c;
                """,
                (str(run_id),),
            ).fetchone()
            if row is None or not row[2]:
                raise RunNotFoundError("Frozen review packet not found.")
            m_live = conn.execute(
                "SELECT role FROM case_memberships WHERE case_id = %s AND user_id = %s FOR SHARE;",
                (str(case_id), str(actor.user_id)),
            ).fetchone()
            is_owner = row[5] is not None and UUID(str(row[5])) == actor.user_id
            m_role = str(m_live[0]) if m_live else None
            if (not is_owner and m_role is None) or m_role in {"reviewer", "release_admin"}:
                raise ForbiddenActionError("Submitter case permission is no longer valid.")
            if row[4] == "archived":
                raise ConflictAppError("Restore the case before submitting a client report version.")
            if str(row[0]) != "completed" or str(row[1]) != "released":
                raise ConflictAppError("Use standard report submission for unreleased packets.")
            digest = compute_packet_digest(row[2])
            if expected_digest is not None and expected_digest != digest:
                raise ConflictAppError("Packet digest mismatch; reload report before submitting client version.")
            if row[3]:
                try:
                    verify_stored_packet_hmac(run_id, digest, row[3], require_verified=True)
                except ValueError as exc:
                    raise ConflictAppError(str(exc)) from exc
            approval = conn.execute(
                "SELECT digest FROM report_approvals WHERE run_id = %s;",
                (str(run_id),),
            ).fetchone()
            if approval is not None and approval[0] != digest:
                raise ConflictAppError("Packet approval digest mismatch.")
            client_ver, client_hash, _ = self._upsert_submitted_client_version(
                conn,
                run_id=run_id,
                packet=row[2],
                packet_digest=digest,
                actor_id=actor.user_id,
                require_fresh=True,
            )
            conn.execute(
                """
                INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                VALUES (%s, 'client_report_submitted', 'analysis_runs', %s, %s::jsonb);
                """,
                (
                    str(actor.user_id),
                    str(run_id),
                    json.dumps(
                        {
                            "digest": digest,
                            "client_version": client_ver,
                            "client_content_hash": client_hash,
                        }
                    ),
                ),
            )
            conn.commit()
        return self.get_client_report_preview(actor, run_id)

    def review_client_report_version(
        self,
        actor: ActorContext,
        run_id: UUID,
        *,
        digest: str,
        approved: bool,
        comment: str | None = None,
        client_version: int | None = None,
        client_content_hash: str | None = None,
    ) -> dict[str, Any]:
        """Reviewer approves or rejects a successor client report version on a released packet."""
        case_id = self.authz.resolve_case_id_for_run(run_id)
        self.authz.require_can_review_report(actor, case_id)
        clean_comment = (comment or "").strip()
        if len(clean_comment) > MAX_REVIEW_COMMENT_LEN:
            raise ValidationAppError(
                f"Review comment must be at most {MAX_REVIEW_COMMENT_LEN} characters.",
                field_errors={"comment": f"Maximum {MAX_REVIEW_COMMENT_LEN} characters allowed."},
            )
        if not approved and not clean_comment:
            raise ValidationAppError(
                "A reason comment is required when requesting changes.",
                field_errors={"comment": "Provide a clear reason for requested changes."},
            )

        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            u_live = conn.execute(
                "SELECT is_active, credentials_verified FROM users WHERE id = %s FOR SHARE;",
                (str(actor.user_id),),
            ).fetchone()
            if u_live is None or not bool(u_live[0]) or not bool(u_live[1]):
                raise ForbiddenActionError("Reviewer account is locked or unverified.")
            m_live = conn.execute(
                "SELECT role FROM case_memberships WHERE case_id = %s AND user_id = %s FOR SHARE;",
                (str(case_id), str(actor.user_id)),
            ).fetchone()
            if m_live is None or str(m_live[0]) != "reviewer":
                raise ForbiddenActionError("Assigned reviewer membership is no longer valid.")
            row = conn.execute(
                """
                SELECT r.status, r.review_status, r.review_packet, c.owner_id, r.packet_hmac, c.status
                FROM analysis_runs r
                JOIN cases c ON c.id = r.case_id
                WHERE r.id = %s FOR UPDATE OF r FOR SHARE OF c;
                """,
                (str(run_id),),
            ).fetchone()
            if row is None or not row[2]:
                raise RunNotFoundError("Frozen review packet not found.")
            if row[5] == "archived":
                raise ConflictAppError("Restore the case before reviewing a client report version.")
            if str(row[1]) != "released":
                raise ConflictAppError("Use standard report review for unreleased packets.")
            if row[3] is not None and UUID(str(row[3])) == actor.user_id:
                raise ForbiddenActionError("Maker-checker policy: case owner cannot review their own case.")
            live_digest = compute_packet_digest(row[2])
            if live_digest != digest:
                raise ConflictAppError("Digest mismatch: viewed report differs from frozen snapshot.")
            if row[4]:
                try:
                    verify_stored_packet_hmac(run_id, live_digest, row[4], require_verified=True)
                except ValueError as exc:
                    raise ConflictAppError(str(exc)) from exc

            client_ver, client_hash = self._advance_client_review(
                conn,
                run_id=run_id,
                packet=row[2],
                packet_digest=live_digest,
                actor_id=actor.user_id,
                approved=approved,
                client_version=client_version,
                client_content_hash=client_content_hash,
                fallback_submitter_id=None,
            )
            action = "client_report_reviewed" if approved else "client_report_changes_requested"
            conn.execute(
                """
                INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                VALUES (%s, %s, 'analysis_runs', %s, %s::jsonb);
                """,
                (
                    str(actor.user_id),
                    action,
                    str(run_id),
                    json.dumps(
                        {
                            "digest": live_digest,
                            "client_version": client_ver,
                            "client_content_hash": client_hash,
                            "has_comment": bool(clean_comment),
                        }
                    ),
                ),
            )
            conn.commit()
        return self.get_client_report_preview(actor, run_id)

    def release_client_report_version(
        self,
        actor: ActorContext,
        run_id: UUID,
        *,
        digest: str,
        client_version: int | None = None,
        client_content_hash: str | None = None,
        acknowledge_warnings: bool = False,
    ) -> dict[str, Any]:
        """Release a reviewed successor client report version without mutating historical packet digest."""
        case_id = self.authz.resolve_case_id_for_run(run_id)
        self.authz.require_can_release_report(actor, case_id)

        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            u_live = conn.execute(
                "SELECT is_active, credentials_verified, can_release_report FROM users WHERE id = %s FOR SHARE;",
                (str(actor.user_id),),
            ).fetchone()
            if u_live is None or not bool(u_live[0]) or not bool(u_live[1]) or not bool(u_live[2]):
                raise ForbiddenActionError("Release account is locked, unverified, or lacks report.release permission.")
            m_live = conn.execute(
                "SELECT role FROM case_memberships WHERE case_id = %s AND user_id = %s FOR SHARE;",
                (str(case_id), str(actor.user_id)),
            ).fetchone()
            if m_live is None or str(m_live[0]) != "release_admin":
                raise ForbiddenActionError("Assigned release_admin membership is no longer valid.")
            row = conn.execute(
                """
                SELECT r.status, r.review_status, r.review_packet, c.owner_id, r.packet_hmac, c.status
                FROM analysis_runs r
                JOIN cases c ON c.id = r.case_id
                WHERE r.id = %s FOR UPDATE OF r FOR SHARE OF c;
                """,
                (str(run_id),),
            ).fetchone()
            if row is None or not row[2]:
                raise RunNotFoundError("Frozen review packet not found.")
            if row[5] == "archived":
                raise ConflictAppError("Restore the case before releasing a client report version.")
            if str(row[1]) != "released":
                raise ConflictAppError("Use standard report release for unreleased packets.")
            if row[3] is not None and UUID(str(row[3])) == actor.user_id:
                raise ForbiddenActionError("Maker-checker policy: case owner cannot release their own case.")
            packet = row[2]
            live_digest = compute_packet_digest(packet)
            if live_digest != digest:
                raise ConflictAppError("Digest mismatch: release must target the exact packet digest.")
            if row[4]:
                try:
                    verify_stored_packet_hmac(run_id, live_digest, row[4], require_verified=True)
                except ValueError as exc:
                    raise ConflictAppError(str(exc)) from exc
            verdict = str(packet.get("audit_verdict") or "").lower()
            if verdict not in {"pass", "warn"}:
                raise ConflictAppError(f"Release blocked: audit_verdict={verdict!r} is incomplete or failed.")
            if verdict == "warn" and not acknowledge_warnings:
                raise ValidationAppError(
                    "Audit verdict is WARN; confirm warning acknowledgement before releasing client deliverable.",
                    field_errors={"acknowledge_warnings": "Acknowledge audit warnings to release."},
                )

            client_ver, client_hash, client_hmac = self._finalize_client_release(
                conn,
                run_id=run_id,
                packet=packet,
                packet_digest=live_digest,
                actor_id=actor.user_id,
                client_version=client_version,
                client_content_hash=client_content_hash,
            )
            existing_app = conn.execute(
                "SELECT digest FROM report_approvals WHERE run_id = %s FOR UPDATE;",
                (str(run_id),),
            ).fetchone()
            if existing_app is None:
                conn.execute(
                    """
                    INSERT INTO report_approvals (
                        run_id, digest, packet_hmac, client_version, client_content_hash, client_content_hmac,
                        reviewer_sid, actor_id, actor_type
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'web_user');
                    """,
                    (
                        str(run_id),
                        live_digest,
                        row[4],
                        client_ver,
                        client_hash,
                        client_hmac,
                        f"web:{actor.user_id}",
                        str(actor.user_id),
                    ),
                )
            else:
                if existing_app[0] != live_digest:
                    raise ConflictAppError("Existing approval digest does not match packet digest.")
                conn.execute(
                    """
                    UPDATE report_approvals
                    SET client_version = %s, client_content_hash = %s, client_content_hmac = %s
                    WHERE run_id = %s;
                    """,
                    (client_ver, client_hash, client_hmac, str(run_id)),
                )
            conn.execute(
                """
                INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                VALUES (%s, 'client_report_released', 'analysis_runs', %s, %s::jsonb);
                """,
                (
                    str(actor.user_id),
                    str(run_id),
                    json.dumps(
                        {
                            "digest": live_digest,
                            "client_version": client_ver,
                            "client_content_hash": client_hash,
                            "warnings_acknowledged": bool(acknowledge_warnings),
                        }
                    ),
                ),
            )
            conn.commit()
        return self.get_client_report_preview(actor, run_id)

    def download_client_report(self, actor: ActorContext, run_id: UUID) -> dict[str, Any]:
        """Deliver verified released client Markdown strictly to authorized release_admin."""
        actor.ensure_active()
        if not actor.can_release_report:
            raise ForbiddenActionError("Account lacks active report.release permission.")
        case_id = self.authz.resolve_case_id_for_run(run_id)
        self.authz.require_can_release_report(actor, case_id)

        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            u_live = conn.execute(
                "SELECT is_active, credentials_verified, can_release_report FROM users WHERE id = %s FOR SHARE;",
                (str(actor.user_id),),
            ).fetchone()
            if u_live is None or not bool(u_live[0]) or not bool(u_live[1]) or not bool(u_live[2]):
                raise ForbiddenActionError("Release account is locked, unverified, or lacks report.release permission.")
            m_live = conn.execute(
                "SELECT role FROM case_memberships WHERE case_id = %s AND user_id = %s FOR SHARE;",
                (str(case_id), str(actor.user_id)),
            ).fetchone()
            if m_live is None or str(m_live[0]) != "release_admin":
                raise ForbiddenActionError("Assigned release_admin membership is required to download client report.")

            row = conn.execute(
                """
                SELECT r.status, r.review_status, r.review_packet, r.packet_hmac
                FROM analysis_runs r
                WHERE r.id = %s FOR SHARE OF r;
                """,
                (str(run_id),),
            ).fetchone()
            if row is None or not row[2]:
                raise RunNotFoundError("Frozen review packet not found.")
            if str(row[0]) != "completed" or str(row[1]) != "released":
                raise ConflictAppError("Client report can only be downloaded after report release.")

            packet = row[2]
            live_digest = compute_packet_digest(packet)
            if row[3]:
                try:
                    verify_stored_packet_hmac(run_id, live_digest, row[3], require_verified=True)
                except ValueError as exc:
                    raise _fail_integrity(
                        str(exc),
                        reason_code="packet_hmac_failed",
                        run_id=run_id,
                        digest=live_digest,
                    ) from exc

            ev_rows = conn.execute(
                """
                SELECT stage, digest, actor_id, NULL, actor_type, actor_sid,
                       comment, created_at, prev_event_hash, event_hash
                FROM report_review_events
                WHERE run_id = %s
                ORDER BY chain_seq ASC NULLS LAST, created_at ASC, id ASC;
                """,
                (str(run_id),),
            ).fetchall()
            chain_status = _verify_review_event_chain(ev_rows, str(run_id)) if ev_rows else "unhashed"
            if chain_status in {"broken", "unverified_missing_key"}:
                raise ConflictAppError("Review event audit chain verification failed.")

            approval = conn.execute(
                "SELECT digest, client_version, client_content_hash, client_content_hmac FROM report_approvals WHERE run_id = %s;",
                (str(run_id),),
            ).fetchone()
            if approval is None or str(approval[0]) != live_digest:
                raise ConflictAppError("Approved release record does not match packet digest.")

            released_crv = self._latest_released_client_version(conn, run_id)
            if released_crv is None:
                raise ConflictAppError(
                    "No approved client report deliverable version exists for this packet; submit and review a client version first."
                )

            report_obj, _, live_hash = render_client_report_artifact(packet)
            self._verify_client_row_integrity(
                released_crv,
                run_id=run_id,
                packet_digest=live_digest,
                live_hash=live_hash,
                require_hmac=True,
            )

            sub_uid = released_crv[9]
            rev_uid = released_crv[10]
            rel_uid = released_crv[11]
            if rev_uid is None or rel_uid is None:
                raise ConflictAppError("Client report deliverable is missing required reviewer/releaser approvals.")
            if UUID(str(rev_uid)) == UUID(str(rel_uid)):
                raise ConflictAppError("Client report maker-checker verification failed (reviewer matches releaser).")
            if sub_uid is not None and UUID(str(sub_uid)) == UUID(str(rev_uid)):
                raise ConflictAppError("Client report maker-checker verification failed (submitter matches reviewer).")

            c_ver = int(released_crv[0])
            if approval[1] != c_ver or str(approval[2] or "") != live_hash:
                raise ConflictAppError("Approved client report version or byte hash mismatch; fresh client review required.")
            try:
                verify_client_report_hmac(
                    run_id,
                    live_digest,
                    c_ver,
                    live_hash,
                    approval[3],
                    require_verified=True,
                )
            except ValueError as exc:
                raise ConflictAppError(str(exc)) from exc

            conn.execute(
                """
                INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                VALUES (%s, 'client_report_downloaded', 'analysis_runs', %s, %s::jsonb);
                """,
                (
                    str(actor.user_id),
                    str(run_id),
                    json.dumps(
                        {
                            "digest": live_digest,
                            "client_version": c_ver,
                            "content_hash": live_hash,
                        }
                    ),
                ),
            )
            conn.commit()

        return {
            "filename": suggest_client_report_filename(report_obj, run_id),
            "content_md": str(released_crv[4]),
            "content_hash": live_hash,
            "client_version": c_ver,
            "renderer_version": CLIENT_RENDERER_VERSION,
        }

    def list_reviewer_queue(self, actor: ActorContext) -> list[dict[str, Any]]:
        """List completed/submitted runs for cases assigned to this reviewer."""
        actor.ensure_active()
        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            rows = conn.execute(
                """
                SELECT r.id, r.case_id, c.company_name, p.version, r.thread_id,
                       r.review_status, r.review_packet, r.submitted_at, r.reviewed_at
                FROM analysis_runs r
                JOIN cases c ON c.id = r.case_id
                LEFT JOIN company_profiles p ON p.id = r.profile_id
                JOIN case_memberships m ON m.case_id = c.id AND m.user_id = %s
                WHERE m.role = 'reviewer'
                  AND r.status = 'completed'
                  AND r.review_packet IS NOT NULL
                ORDER BY r.submitted_at DESC NULLS LAST, r.started_at DESC;
                """,
                (str(actor.user_id),),
            ).fetchall()
        return [
            {
                "run_id": str(r[0]),
                "case_id": str(r[1]),
                "company_name": ((r[6] or {}).get("company_profile") or {}).get("company_name") or str(r[2]),
                "profile_version": int(r[3]) if r[3] is not None else None,
                "thread_id": str(r[4]),
                "review_status": str(r[5]),
                "audit_verdict": str((r[6] or {}).get("audit_verdict") or ""),
                "digest": compute_packet_digest(r[6]),
                "submitted_at": r[7].isoformat() if r[7] else None,
                "reviewed_at": r[8].isoformat() if r[8] else None,
            }
            for r in rows
        ]

    def list_release_queue(self, actor: ActorContext) -> list[dict[str, Any]]:
        """List runs ready for release or released on cases assigned to this release_admin."""
        actor.ensure_active()
        if not actor.can_release_report:
            raise ForbiddenActionError("Account lacks report.release permission.")
        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            rows = conn.execute(
                """
                SELECT r.id, r.case_id, c.company_name, p.version, r.thread_id,
                       r.review_status, r.review_packet, r.reviewed_at, r.released_at
                FROM analysis_runs r
                JOIN cases c ON c.id = r.case_id
                LEFT JOIN company_profiles p ON p.id = r.profile_id
                JOIN case_memberships m ON m.case_id = c.id AND m.user_id = %s
                WHERE m.role = 'release_admin'
                  AND r.status = 'completed'
                  AND r.review_status IN ('reviewed', 'released')
                  AND r.review_packet IS NOT NULL
                ORDER BY r.reviewed_at DESC NULLS LAST, r.started_at DESC;
                """,
                (str(actor.user_id),),
            ).fetchall()
        return [
            {
                "run_id": str(r[0]),
                "case_id": str(r[1]),
                "company_name": ((r[6] or {}).get("company_profile") or {}).get("company_name") or str(r[2]),
                "profile_version": int(r[3]) if r[3] is not None else None,
                "thread_id": str(r[4]),
                "review_status": str(r[5]),
                "audit_verdict": str((r[6] or {}).get("audit_verdict") or ""),
                "digest": compute_packet_digest(r[6]),
                "reviewed_at": r[7].isoformat() if r[7] else None,
                "released_at": r[8].isoformat() if r[8] else None,
            }
            for r in rows
        ]

    def get_v2_remediation_notices(
        self,
        thread_id: str,
        *,
        actor: ActorContext | None = None,
    ) -> list[str]:
        """Return non-mutating remediation warnings for a stored cover-gaap-v2 packet."""
        pkt = self.get_frozen_packet(thread_id, actor=actor)
        return inspect_v2_packet_remediation_warnings(pkt)
