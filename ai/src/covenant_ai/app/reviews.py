"""Shared review lifecycle, digest verification, and report release application service."""
from __future__ import annotations

import hmac
import json
import re
from typing import Any
from uuid import UUID

import psycopg

from covenant_ai.app.authz import ActorContext, AuthorizationService
from covenant_ai.app.client_reports import (
    CLIENT_RENDERER_VERSION,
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

from covenant_ai.providers.postgres_repo import (
    PostgresCaseRepository,
    compute_client_report_hmac,
    compute_review_event_hash,
    packet_sha256_digest,
    resolve_packet_signing_key,
    verify_client_report_hmac,
    verify_packet_record,
)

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



def compute_packet_digest(packet: dict[str, Any]) -> str:
    """Compute canonical SHA-256 digest matching PostgresCaseRepository.review_report."""
    return packet_sha256_digest(packet)


def _review_comment(approved: bool, comment: str | None) -> str:
    if type(approved) is not bool or (comment is not None and not isinstance(comment, str)):
        raise ValidationAppError("Provide a boolean decision and a text comment.")
    return (comment or "").strip()


def _require_binding(digest: str, version: int | None, content_hash: str | None) -> None:
    if (
        not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
        or type(version) is not int or version < 1
        or not isinstance(content_hash, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", content_hash)
    ):
        raise ValidationAppError("Load the client preview and confirm its packet digest, version and hash.")


def _review_events(conn, run_id) -> list[tuple]:
    return conn.execute(
        """
        SELECT e.stage, e.digest, e.actor_id, u.email, e.actor_type, e.actor_sid,
               e.comment, e.created_at, e.prev_event_hash, e.event_hash,
               e.client_version, e.client_content_hash, e.chain_seq
        FROM report_review_events e LEFT JOIN users u ON u.id=e.actor_id
        WHERE e.run_id=%s
        ORDER BY e.chain_seq NULLS FIRST, e.created_at, e.id
        """, (str(run_id),),
    ).fetchall()


def _bound_digest(digest: str, version: int, content_hash: str) -> str:
    return json.dumps([digest, version, content_hash], separators=(",", ":"))


def _verify_review_event_chain(ev_rows, run_id: str, *, unsigned_origin: bool = False) -> str:
    """Check original links and versioned links authenticating the exact client revision."""
    key = resolve_packet_signing_key()
    prev = "GENESIS"
    signed = False
    for row in ev_rows:
        stage, digest, actor, _, _, _, comment, _, parent, event = row[:10]
        if not event and prev == "GENESIS" and not any(row[10:]):
            continue
        if not event or parent != prev:
            return "broken"
        bound = event.startswith("v2:")
        if bound:
            if len(row) < 12 or not row[10] or not row[11]:
                return "broken"
            digest = _bound_digest(digest, row[10], row[11])
        elif prev.startswith("v2:"):
            return "broken"
        signature = event.removeprefix("v2:")
        keyed = signature.startswith("hmac-sha256:")
        if keyed and not key:
            return "unverified_missing_key"
        if not keyed and (signed or (key and not unsigned_origin)):
            return "broken"
        expected = compute_review_event_hash(
            prev_hash=prev, run_id=run_id, stage=stage, digest=digest,
            actor_id=actor, comment=comment, key=key if keyed else None,
        )
        if not hmac.compare_digest(signature, expected):
            return "broken"
        signed = signed or keyed
        prev = event
    if prev == "GENESIS":
        return "unhashed"
    return "verified_hmac_sha256" if signed else "verified_sha256_chain"


def _checked_events(conn, run_id, packet, mac):
    try:
        status = verify_packet_record(conn, run_id, packet, mac)
    except ValueError as exc:
        raise _fail_integrity(str(exc), reason_code="packet_verification_failed", run_id=run_id) from exc
    rows = _review_events(conn, run_id)
    chain = _verify_review_event_chain(rows, str(run_id), unsigned_origin=status == "digest_only_unkeyed")
    digest = compute_packet_digest(packet)
    if any(e[9] and e[1] != digest for e in rows):
        raise ConflictAppError("Review history refers to a different frozen packet.")
    if chain in {"broken", "unverified_missing_key"}:
        raise ConflictAppError("Review event audit chain verification failed. Check the signing key and history.")
    return rows


def _require_event(rows, stage, digest, version, content_hash, actor_id):
    if rows:
        last = rows[-1]
        if (last[0] == stage and last[1] == digest and last[2] == actor_id
                and str(last[9]).startswith("v2:") and last[10:12] == (version, content_hash)):
            return
    raise ConflictAppError("Client review evidence is incomplete or stale. Resubmit for fresh review.")


def _append_review_event(conn, rows, run_id, stage, digest, actor_id, version, content_hash, comment=None):
    seq = max(len(rows), max((row[12] or 0 for row in rows), default=0)) + 1
    prev = (rows[-1][9] if rows else None) or "GENESIS"
    event = "v2:" + compute_review_event_hash(
        prev_hash=prev, run_id=run_id, stage=stage,
        digest=_bound_digest(digest, version, content_hash), actor_id=actor_id,
        comment=comment, key=resolve_packet_signing_key(),
    )
    conn.execute(
        """
        INSERT INTO report_review_events (run_id, stage, digest, actor_id, actor_type, client_version,
            client_content_hash, comment, chain_seq, prev_event_hash, event_hash)
        VALUES (%s, %s, %s, %s, 'web_user', %s, %s, %s, %s, %s, %s)
        """, (str(run_id), stage, digest, str(actor_id), version, content_hash, comment, seq, prev, event),
    )
    return event


def _successor_receipt(approval, acknowledged):
    original = compute_packet_digest({"original_approval": list(approval)})
    return f"Successor of {original}" + (" (warnings acknowledged)" if acknowledged else "")


def _check_release_evidence(events, run_id, approval, row, digest, live_hash):
    version = row[0]
    if not approval or approval[0] != digest:
        raise ConflictAppError("Original approval is missing or stale.")
    actors = row[9:12]
    if None in actors or len(set(actors)) != 3:
        raise ConflictAppError("Client release requires three distinct actors.")
    for index, stage in enumerate(("released", "reviewed", "submitted")):
        _require_event(events[:len(events) - index], stage, digest, version, live_hash, actors[2 - index])
    if events[-1][6] in (_successor_receipt(approval, False), _successor_receipt(approval, True)):
        return  # The signed release event references the preserved original approval.
    if (approval[1], approval[2]) != (version, live_hash) or approval[3] != row[6]:
        raise ConflictAppError("The approval does not match the released client revision.")


def _requires_new_revision(row, events):
    if not row or row[2] != CLIENT_RENDERER_VERSION:
        return True
    # Enabling signing requires a new decision on a previously unsigned revision.
    return (row[6] is None and resolve_packet_signing_key() is not None and events
            and str(events[-1][9]).startswith("v2:sha256:")
            and events[-1][10:12] == (row[0], row[5]))


def _render_version(packet, row):
    disclosures = row[3].get("disclosures") if row and row[2] == CLIENT_RENDERER_VERSION else None
    return render_client_report_artifact(packet, disclosures)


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
        latest = ReviewService._latest_client_version(conn, run_id)
        report_obj, live_md, live_hash = _render_version(packet, latest)
        released = ReviewService._latest_released_client_version(conn, run_id)
        approval = conn.execute(
            "SELECT digest, client_version, client_content_hash, client_content_hmac FROM report_approvals WHERE run_id = %s;",
            (str(run_id),),
        ).fetchone()
        max_ver = ReviewService._max_client_version_number(conn, run_id)

        events = _review_events(conn, run_id)
        integrity_ok = True
        status = "draft"
        client_ver = max_ver + 1
        active_row = latest

        if latest is not None:
            same_binding = (
                str(latest[1]) == packet_digest
                and not _requires_new_revision(latest, events)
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
                        require_hmac=True,
                    )
                except ConflictAppError:
                    integrity_ok = False
            else:
                status = "outdated"
        elif review_status in {"submitted", "reviewed", "released"}:
            status = "unreviewed_legacy"

        released_matches = False
        if status == "released" and released is not None and approval is not None:
            try:
                hmac_state = ReviewService._verify_client_row_integrity(
                    released,
                    run_id=run_id,
                    packet_digest=packet_digest,
                    live_hash=live_hash,
                    require_hmac=True,
                )
                _check_release_evidence(events, run_id, approval, released, packet_digest, live_hash)
                released_matches = hmac_state != "unverified_missing_key"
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
            "resolutions": (latest[3].get("disclosures", {}) if latest
                            and latest[2] == CLIENT_RENDERER_VERSION else {}),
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
                SELECT r.id, c.management_mode, r.review_packet, r.packet_hmac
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
            _checked_events(conn, run_id, row[2], row[3])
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
        disclosures: dict[str, str] | None = None,
    ) -> tuple[int, str, str | None]:
        latest = ReviewService._latest_client_version(conn, run_id)
        if disclosures is None and latest and latest[2] == CLIENT_RENDERER_VERSION:
            disclosures = latest[3].get("disclosures")
        if disclosures is not None and not isinstance(disclosures, dict):
            raise ValidationAppError("Provide client disclosures keyed by the unresolved finding.")
        try:
            report_obj, content_md, content_hash = render_client_report_artifact(packet, disclosures)
        except ValueError as exc:
            raise ValidationAppError(str(exc)) from exc
        if report_obj.unresolved_disclosures:
            raise ConflictAppError("Explain each unresolved finding in the client preview before submission.")
        signing_key = resolve_packet_signing_key()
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
                json.dumps({**report_obj.model_dump(mode="json"), "disclosures": disclosures or {}}),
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
        events: list[tuple],
    ) -> tuple[int, str]:
        latest = ReviewService._latest_client_version(conn, run_id)
        if latest is None:
            raise ConflictAppError("Submit a client version before review.")
        report, _, live_hash = _render_version(packet, latest)
        if approved:
            _require_binding(packet_digest, client_version, client_content_hash)
            if report.unresolved_disclosures:
                raise ConflictAppError("Material disclosures remain unresolved.")
        if client_content_hash is not None and client_content_hash != live_hash:
            raise ConflictAppError("Client preview changed. Reload before review.")
        _require_event(events, "submitted", packet_digest, latest[0], live_hash, latest[9])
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
        events: list[tuple],
    ) -> tuple[int, str, str | None]:
        _require_binding(packet_digest, client_version, client_content_hash)
        latest = ReviewService._latest_client_version(conn, run_id)
        report, _, live_hash = _render_version(packet, latest)
        if report.unresolved_disclosures or client_content_hash != live_hash:
            raise ConflictAppError("Resolve disclosures and reload the client preview before release.")
        if latest is None or str(latest[7]) != "reviewed":
            raise ConflictAppError(
                "Release blocked: client report deliverable has not been reviewed for the current version."
            )
        client_ver = int(latest[0])
        if client_version is not None and client_version != client_ver:
            raise ConflictAppError("Client report version mismatch; reload preview before releasing.")
        _require_event(events, "reviewed", packet_digest, client_ver, live_hash, latest[10])
        _require_event(events[:-1], "submitted", packet_digest, client_ver, live_hash, latest[9])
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

    def _check_review_retry(self, events, latest, packet, run_id, digest, client_version,
                            client_content_hash, actor, clean_comment):
        _require_binding(digest, client_version, client_content_hash)
        _require_event(events, "reviewed", digest, client_version, client_content_hash, actor.user_id)
        _require_event(events[:-1], "submitted", digest, latest[0], latest[5], latest[9])
        if (latest[0] != client_version or latest[10] != actor.user_id
                or (events[-1][6] or "") != (clean_comment or "")):
            raise ConflictAppError("Review retry differs from the recorded decision.")
        self._verify_client_row_integrity(
            latest, run_id=run_id, packet_digest=digest, live_hash=_render_version(packet, latest)[2],
        )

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
            ev_rows = _review_events(conn, run_uuid)
            review_status = str(row[0]) if row else "draft"
            if packet.get("release_status") == "approved" and review_status != "released":
                review_status = "released"
            client_meta: dict[str, Any] | None = None
            try:
                described = self._describe_client_status(
                    conn,
                    run_id=run_uuid,
                    packet=packet,
                    packet_digest=packet["digest"],
                    review_status=review_status,
                )
                client_meta = {
                    k: v
                    for k, v in described.items()
                    if k not in {"report", "content_md", "resolutions"}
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
                "client_version": e[10],
                "client_content_hash": e[11],
            }
            for e in ev_rows
        ]
        chain_status = _verify_review_event_chain(
            ev_rows, str(run_id), unsigned_origin=packet.get("signature_status") == "digest_only_unkeyed"
        )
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
        disclosures: dict[str, str] | None = None,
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
            if not (m_role == "analyst" or (is_owner and m_role is None)):
                raise ForbiddenActionError("Submitter case permission is no longer valid.")
            if row[5] == "archived":
                raise ConflictAppError("Restore the case before submitting a report.")
            if str(row[0]) != "completed" or not row[2]:
                raise ConflictAppError("Only completed runs with a frozen report packet can be submitted.")
            current = self._latest_client_version(conn, run_id)
            needs_resubmission = row[1] in {"submitted", "reviewed"} and (
                _requires_new_revision(current, _review_events(conn, run_id))
            )
            if str(row[1]) not in {"draft", "changes_requested"} and not needs_resubmission:
                raise ConflictAppError(f"Cannot submit report from review_status={row[1]!r}.")
            digest = compute_packet_digest(row[2])
            if expected_digest is not None and expected_digest != digest:
                raise ConflictAppError("Packet changed. Reload and inspect the report before submitting.")
            events = _checked_events(conn, run_id, row[2], row[4])
            client_ver, client_hash, _ = self._upsert_submitted_client_version(
                conn,
                run_id=run_id,
                packet=row[2],
                packet_digest=digest,
                actor_id=actor.user_id,
                disclosures=disclosures,
            )
            ev_hash = _append_review_event(
                conn, events, run_id, "submitted", digest, actor.user_id, client_ver, client_hash, None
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
        clean_comment = _review_comment(approved, comment)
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
            if str(row[1]) != "submitted" and not (approved and row[1] == "reviewed"):
                raise ConflictAppError(f"Review requires submitted status (current: {row[1]!r}).")
            live_digest = compute_packet_digest(row[2])
            if live_digest != digest:
                raise ConflictAppError("Digest mismatch: viewed report differs from frozen snapshot.")
            events = _checked_events(conn, run_id, row[2], stored_hmac)

            latest = self._latest_client_version(conn, run_id)
            if approved and latest and latest[7] == "reviewed":
                self._check_review_retry(events, latest, row[2], run_id, digest,
                                         client_version, client_content_hash, actor, clean_comment)
                conn.commit()
                return self.get_frozen_packet(str(row[3]), actor=actor)

            client_ver, client_hash = self._advance_client_review(
                conn,
                run_id=run_id,
                packet=row[2],
                packet_digest=live_digest,
                actor_id=actor.user_id,
                approved=approved,
                client_version=client_version,
                client_content_hash=client_content_hash,
                events=events,
            )
            new_stage = "reviewed" if approved else "changes_requested"
            ev_hash = _append_review_event(
                conn, events, run_id, new_stage, live_digest, actor.user_id, client_ver, client_hash, clean_comment or None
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
            events = _checked_events(conn, run_id, row[2], stored_hmac)

            verdict = str(packet.get("audit_verdict") or "").lower()
            if verdict not in {"pass", "warn"}:
                raise ConflictAppError(
                    f"Release blocked: audit_verdict={verdict!r} is incomplete or failed."
                )

            _require_binding(digest, client_version, client_content_hash)
            cur_stage = str(row[1])
            if cur_stage == "released":
                _require_event(events, "released", live_digest, client_version, client_content_hash, actor.user_id)
                if verdict == "warn" and acknowledge_warnings is not True:
                    raise ValidationAppError("Acknowledge audit warnings to release.")
                status = self._describe_client_status(
                    conn, run_id=run_id, packet=packet, packet_digest=digest, review_status="released",
                )
                if not status["can_download"]:
                    raise ConflictAppError("Client revision requires fresh approval.")
                already_released_tid = thread_id
            elif cur_stage != "reviewed":
                raise ConflictAppError(f"Release requires reviewed status (current: {cur_stage!r}).")
            elif reviewed_by is None:
                raise ConflictAppError("Release requires a recorded reviewer sign-off.")

            if already_released_tid is None:
                findings = packet.get("audit_findings") or []
                if verdict == "warn" and acknowledge_warnings is not True:
                    raise ValidationAppError(
                        "Audit verdict is WARN; review audit findings and confirm acknowledgement before releasing.",
                        field_errors={"acknowledge_warnings": "Acknowledge audit warnings to release."},
                    )

                client_ver, client_hash, client_hmac = self._finalize_client_release(
                    conn,
                    events=events,
                    run_id=run_id,
                    packet=packet,
                    packet_digest=live_digest,
                    actor_id=actor.user_id,
                    client_version=client_version,
                    client_content_hash=client_content_hash,
                )
                rel_comment = f"Warnings acknowledged ({len(findings)} findings)" if verdict == "warn" else None
                ev_hash = _append_review_event(
                    conn, events, run_id, "released", live_digest, actor.user_id, client_ver, client_hash, rel_comment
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
                SELECT r.status, r.review_status, r.review_packet, r.thread_id, r.packet_hmac
                FROM analysis_runs r
                WHERE r.id = %s;
                """,
                (str(run_id),),
            ).fetchone()
            if row is None or not row[2]:
                raise RunNotFoundError("Frozen review packet not found.")
            _checked_events(conn, run_id, row[2], row[4])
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
            "resolutions": described["resolutions"],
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
        disclosures: dict[str, str] | None = None,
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
            if not (m_role == "analyst" or (is_owner and m_role is None)):
                raise ForbiddenActionError("Submitter case permission is no longer valid.")
            if row[4] == "archived":
                raise ConflictAppError("Restore the case before submitting a client report version.")
            if str(row[0]) != "completed" or str(row[1]) != "released":
                raise ConflictAppError("Use standard report submission for unreleased packets.")
            digest = compute_packet_digest(row[2])
            if expected_digest is not None and expected_digest != digest:
                raise ConflictAppError("Packet digest mismatch; reload report before submitting client version.")
            events = _checked_events(conn, run_id, row[2], row[3])
            latest = self._latest_client_version(conn, run_id)
            if latest and not _requires_new_revision(latest, events) and latest[7] in {"submitted", "reviewed", "released"}:
                raise ConflictAppError("This client revision is already in review or released.")
            approval = conn.execute(
                "SELECT digest FROM report_approvals WHERE run_id = %s;",
                (str(run_id),),
            ).fetchone()
            if approval is None or approval[0] != digest:
                raise ConflictAppError("Packet approval digest mismatch.")
            client_ver, client_hash, _ = self._upsert_submitted_client_version(
                conn,
                run_id=run_id,
                packet=row[2],
                packet_digest=digest,
                actor_id=actor.user_id,
                disclosures=disclosures,
            )
            _append_review_event(
                conn, events, run_id, "submitted", digest,
                actor.user_id, client_ver, client_hash, None,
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
        clean_comment = _review_comment(approved, comment)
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
            events = _checked_events(conn, run_id, row[2], row[4])

            latest = self._latest_client_version(conn, run_id)
            if approved and latest and latest[7] == "reviewed":
                self._check_review_retry(events, latest, row[2], run_id, digest,
                                         client_version, client_content_hash, actor, clean_comment)
                conn.commit()
                return self.get_client_report_preview(actor, run_id)

            client_ver, client_hash = self._advance_client_review(
                conn,
                run_id=run_id,
                packet=row[2],
                packet_digest=live_digest,
                actor_id=actor.user_id,
                approved=approved,
                client_version=client_version,
                client_content_hash=client_content_hash,
                events=events,
            )
            _append_review_event(
                conn, events, run_id, "reviewed" if approved else "changes_requested", live_digest,
                actor.user_id, client_ver, client_hash, clean_comment or None,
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
            events = _checked_events(conn, run_id, row[2], row[4])
            verdict = str(packet.get("audit_verdict") or "").lower()
            if verdict not in {"pass", "warn"}:
                raise ConflictAppError(f"Release blocked: audit_verdict={verdict!r} is incomplete or failed.")
            if verdict == "warn" and acknowledge_warnings is not True:
                raise ValidationAppError(
                    "Audit verdict is WARN; confirm warning acknowledgement before releasing client deliverable.",
                    field_errors={"acknowledge_warnings": "Acknowledge audit warnings to release."},
                )

            _require_binding(digest, client_version, client_content_hash)
            latest = self._latest_client_version(conn, run_id)
            if latest and latest[7] == "released":
                _require_event(events, "released", digest, client_version, client_content_hash, actor.user_id)
                status = self._describe_client_status(
                    conn, run_id=run_id, packet=packet, packet_digest=digest, review_status="released",
                )
                if not status["can_download"]:
                    raise ConflictAppError("Client revision requires fresh approval.")
                conn.commit()
                return self.get_client_report_preview(actor, run_id)

            client_ver, client_hash, client_hmac = self._finalize_client_release(
                conn,
                events=events,
                run_id=run_id,
                packet=packet,
                packet_digest=live_digest,
                actor_id=actor.user_id,
                client_version=client_version,
                client_content_hash=client_content_hash,
            )
            original = conn.execute(
                """SELECT digest, client_version, client_content_hash, client_content_hmac
                   FROM report_approvals WHERE run_id=%s FOR SHARE""", (str(run_id),),
            ).fetchone()
            if not original or original[0] != live_digest:
                raise ConflictAppError("Original approval is missing or differs from the frozen packet.")
            # A successor signs its own release event and retains the original approval.
            comment = _successor_receipt(original, verdict == "warn")
            _append_review_event(
                conn, events, run_id, "released", live_digest,
                actor.user_id, client_ver, client_hash, comment,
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

    def download_client_report(self, actor: ActorContext, run_id: UUID, *, client_version: int | None = None) -> dict[str, Any]:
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
            events = _checked_events(conn, run_id, packet, row[3])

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

            if type(client_version) is not int or released_crv[0] != client_version:
                raise ConflictAppError("Open the report screen to download the approved client revision.")
            report_obj, _, live_hash = _render_version(packet, released_crv)
            if report_obj.unresolved_disclosures:
                raise ConflictAppError("Client report has unresolved material warnings.")
            self._verify_client_row_integrity(
                released_crv,
                run_id=run_id,
                packet_digest=live_digest,
                live_hash=live_hash,
                require_hmac=True,
            )

            if actor.user_id in released_crv[8:11]:
                raise ForbiddenActionError("The submitter and reviewer cannot distribute this revision.")
            _check_release_evidence(events, run_id, approval, released_crv, live_digest, live_hash)
            c_ver = int(released_crv[0])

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
