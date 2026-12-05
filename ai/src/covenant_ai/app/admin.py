"""Identity, user provisioning, legacy activation, and case assignment service."""
from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

import psycopg

from covenant_ai.app.authz import GLOBAL_ROLES, MEMBERSHIP_ROLES, ActorContext
from covenant_ai.app.errors import (
    CaseNotFoundError,
    ConflictAppError,
    NotFoundAppError,
    ValidationAppError,
)

# Per-event governance allowlist preventing case-scoped free-text leaks to global admins (S05).
AUDIT_LOG_DETAIL_ALLOWLIST: dict[str, frozenset[str]] = {
    "user_created": frozenset({"email", "role", "can_release_report"}),
    "user_provisioned": frozenset({"email", "role", "can_release_report"}),
    "legacy_user_activated": frozenset({"email"}),
    "user_updated": frozenset({"role", "is_active"}),
    "user_release_permission_changed": frozenset({"email", "can_release_report"}),
    "case_created": frozenset({"draft", "management_mode"}),
    "case_renamed": frozenset({"status"}),
    "case_archived": frozenset({"status"}),
    "case_restored": frozenset({"status"}),
    "case_hard_deleted": frozenset({"case_id"}),
    "case_member_assigned": frozenset({"user_id", "role"}),
    "case_member_revoked": frozenset({"user_id"}),
    "profile_version_created": frozenset({"version", "profile_id"}),
    "run_started": frozenset({"thread_id", "status"}),
    "run_recovered": frozenset({"status"}),
    "report_submitted": frozenset({"digest", "event_hash"}),
    "report_reviewed": frozenset({"digest", "event_hash", "has_comment"}),
    "report_changes_requested": frozenset({"digest", "event_hash", "has_comment"}),
    "report_released": frozenset({"digest", "event_hash", "audit_verdict", "warnings_acknowledged"}),
    "client_report_downloaded": frozenset({"digest", "client_artifact_hash", "format"}),
}


def project_audit_detail(action: str, detail: Any) -> dict[str, Any]:
    """Project global audit_logs detail cleanly via per-event allowlist (masks free-text comments/case data)."""
    if not isinstance(detail, dict):
        return {}
    allowed = AUDIT_LOG_DETAIL_ALLOWLIST.get(str(action))
    if not allowed:
        return {}
    projected: dict[str, Any] = {}
    for k in allowed:
        if k in detail:
            val = detail[k]
            if isinstance(val, (bool, int, float, type(None))):
                projected[k] = val
            else:
                projected[k] = str(val)[:200]
    return projected


class AdminIdentityService:
    """Server-side administrative service separating general admin CRUD from release grants."""

    def __init__(self, db_url: str) -> None:
        self.db_url = db_url

    @contextmanager
    def _conn_scope(self, conn: Any | None = None) -> Iterator[Any]:
        if conn is not None:
            yield conn
        else:
            with psycopg.connect(self.db_url, connect_timeout=5) as owned:
                yield owned
                owned.commit()

    def list_users(self, actor: ActorContext) -> list[dict[str, Any]]:
        actor.ensure_active()
        with psycopg.connect(self.db_url, connect_timeout=5) as conn:
            rows = conn.execute(
                """
                SELECT id, email, role, is_active, can_release_report, credentials_verified, django_user_id, created_at
                FROM users
                ORDER BY created_at ASC, email ASC;
                """
            ).fetchall()
        return [
            {
                "user_id": str(r[0]),
                "email": str(r[1]),
                "role": str(r[2]),
                "is_active": bool(r[3]),
                "can_release_report": bool(r[4]),
                "credentials_verified": bool(r[5]),
                "has_django_account": r[6] is not None,
                "created_at": r[7].isoformat(),
            }
            for r in rows
        ]

    def register_domain_user(
        self,
        *,
        email: str,
        role: str,
        django_user_id: int,
        password_hash: str,
        actor_id: UUID | None = None,
        is_active: bool = True,
        can_release_report: bool = False,
        conn: Any | None = None,
    ) -> UUID:
        """Create a verified domain user linked 1:1 to an auth_user row."""
        clean_email = (email or "").strip().lower()
        clean_role = (role or "").strip().lower()
        if not clean_email or "@" not in clean_email:
            raise ValidationAppError("Valid email is required.", field_errors={"email": "Valid email required."})
        if clean_role not in GLOBAL_ROLES:
            raise ValidationAppError("Unsupported role.", field_errors={"role": "Choose analyst, reviewer, or admin."})
        if not isinstance(is_active, bool) or not isinstance(can_release_report, bool):
            raise ValidationAppError("is_active and can_release_report must be booleans.")

        with self._conn_scope(conn) as db:
            existing = db.execute("SELECT id FROM users WHERE LOWER(email) = %s;", (clean_email,)).fetchone()
            if existing is not None:
                raise ConflictAppError(f"User with email {clean_email!r} already exists.")
            row = db.execute(
                """
                INSERT INTO users (
                    email, password_hash, role, is_active, can_release_report,
                    credentials_verified, django_user_id
                ) VALUES (%s, %s, %s, %s, %s, TRUE, %s)
                RETURNING id;
                """,
                (clean_email, password_hash, clean_role, is_active, can_release_report, django_user_id),
            ).fetchone()
            uid = UUID(str(row[0]))
            db.execute(
                """
                INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                VALUES (%s, 'user_created', 'users', %s, %s::jsonb);
                """,
                (
                    str(actor_id) if actor_id else None,
                    str(uid),
                    json.dumps({"email": clean_email, "role": clean_role, "can_release_report": can_release_report}),
                ),
            )
        return uid

    def activate_legacy_user(
        self,
        *,
        user_id: UUID,
        django_user_id: int,
        password_hash: str,
        actor_id: UUID | None = None,
        conn: Any | None = None,
    ) -> None:
        """Bind a verified Django credential to a pre-existing legacy public.users UUID."""
        with self._conn_scope(conn) as db:
            row = db.execute("SELECT id, email FROM users WHERE id = %s FOR UPDATE;", (str(user_id),)).fetchone()
            if row is None:
                raise NotFoundAppError("User not found.")
            db.execute(
                """
                UPDATE users
                SET django_user_id = %s, password_hash = %s, credentials_verified = TRUE
                WHERE id = %s;
                """,
                (django_user_id, password_hash, str(user_id)),
            )
            db.execute(
                """
                INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                VALUES (%s, 'legacy_user_activated', 'users', %s, %s::jsonb);
                """,
                (str(actor_id) if actor_id else None, str(user_id), json.dumps({"email": row[1]})),
            )

    def update_user_account(
        self,
        *,
        target_user_id: UUID,
        role: str | None = None,
        is_active: bool | None = None,
        actor_id: UUID,
        conn: Any | None = None,
    ) -> dict[str, Any]:
        """Update basic role/lock status without ever touching can_release_report."""
        if role is not None and (not isinstance(role, str) or role not in GLOBAL_ROLES):
            raise ValidationAppError("Invalid role.", field_errors={"role": "Choose analyst, reviewer, or admin."})
        if is_active is not None and not isinstance(is_active, bool):
            raise ValidationAppError("is_active must be a strict JSON boolean.", field_errors={"is_active": "Boolean required."})

        with self._conn_scope(conn) as db:
            row = db.execute(
                "SELECT id, role, is_active, can_release_report, django_user_id FROM users WHERE id = %s FOR UPDATE;",
                (str(target_user_id),),
            ).fetchone()
            if row is None:
                raise NotFoundAppError("User not found.")
            new_role = role if role is not None else str(row[1])
            new_active = is_active if is_active is not None else bool(row[2])
            db.execute(
                "UPDATE users SET role = %s, is_active = %s WHERE id = %s;",
                (new_role, new_active, str(target_user_id)),
            )
            db.execute(
                """
                INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                VALUES (%s, 'user_updated', 'users', %s, %s::jsonb);
                """,
                (
                    str(actor_id),
                    str(target_user_id),
                    json.dumps({"role": new_role, "is_active": new_active}),
                ),
            )
        return {
            "user_id": str(target_user_id),
            "role": new_role,
            "is_active": new_active,
            "can_release_report": bool(row[3]),
            "django_user_id": row[4],
        }

    def set_release_permission(
        self,
        *,
        target_user_id: UUID,
        can_release: bool,
        actor_id: UUID,
        conn: Any | None = None,
    ) -> Any:
        """Dedicated audited grant/revocation for report.release capability."""
        if not isinstance(can_release, bool):
            raise ValidationAppError("can_release_report must be a boolean.")
        with self._conn_scope(conn) as db:
            row = db.execute(
                "SELECT id, email, django_user_id FROM users WHERE id = %s FOR UPDATE;",
                (str(target_user_id),),
            ).fetchone()
            if row is None:
                raise NotFoundAppError("User not found.")
            db.execute(
                "UPDATE users SET can_release_report = %s WHERE id = %s;",
                (can_release, str(target_user_id)),
            )
            db.execute(
                """
                INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                VALUES (%s, 'user_release_permission_changed', 'users', %s, %s::jsonb);
                """,
                (
                    str(actor_id),
                    str(target_user_id),
                    json.dumps({"email": row[1], "can_release_report": can_release}),
                ),
            )
            return row[2]

    def list_admin_cases(self, *, only_unowned: bool = False) -> list[dict[str, Any]]:
        """Expose governance metadata (never deal numbers or narratives) for admin assignments."""
        with psycopg.connect(self.db_url, connect_timeout=5) as conn:
            where = "WHERE c.owner_id IS NULL" if only_unowned else ""
            rows = conn.execute(
                f"""
                SELECT c.id, c.company_name, c.status, c.management_mode, c.owner_id,
                       u.email, c.created_at, c.updated_at
                FROM cases c
                LEFT JOIN users u ON u.id = c.owner_id
                {where}
                ORDER BY c.created_at DESC;
                """
            ).fetchall()
            memberships = conn.execute(
                """
                SELECT m.case_id, m.user_id, usr.email, m.role
                FROM case_memberships m
                JOIN users usr ON usr.id = m.user_id
                ORDER BY usr.email ASC;
                """
            ).fetchall()
        by_case: dict[str, list[dict[str, str]]] = {}
        for cid, uid, email, role in memberships:
            by_case.setdefault(str(cid), []).append(
                {"user_id": str(uid), "email": str(email), "role": str(role)}
            )
        return [
            {
                "case_id": str(r[0]),
                "company_name": str(r[1]),
                "status": str(r[2]),
                "management_mode": str(r[3]),
                "owner_id": str(r[4]) if r[4] else None,
                "owner_email": str(r[5]) if r[5] else None,
                "created_at": r[6].isoformat(),
                "updated_at": r[7].isoformat(),
                "members": by_case.get(str(r[0]), []),
            }
            for r in rows
        ]

    def assign_case_member(
        self,
        *,
        case_id: UUID,
        user_id: UUID,
        role: str,
        actor_id: UUID,
        set_owner_if_unowned: bool = False,
    ) -> None:
        if not isinstance(role, str) or role not in MEMBERSHIP_ROLES:
            raise ValidationAppError("Invalid membership role.", field_errors={"role": "Choose analyst, reviewer, or release_admin."})
        if not isinstance(set_owner_if_unowned, bool):
            raise ValidationAppError(
                "set_owner_if_unowned must be a strict JSON boolean.",
                field_errors={"set_owner_if_unowned": "Boolean required."},
            )
        with psycopg.connect(self.db_url, connect_timeout=5) as conn:
            c_row = conn.execute("SELECT owner_id FROM cases WHERE id = %s FOR UPDATE;", (str(case_id),)).fetchone()
            if c_row is None:
                raise CaseNotFoundError("Case not found.")
            u_row = conn.execute(
                "SELECT is_active, can_release_report, credentials_verified FROM users WHERE id = %s;",
                (str(user_id),),
            ).fetchone()
            if u_row is None:
                raise NotFoundAppError("Assignee user not found.")
            if not bool(u_row[0]) or not bool(u_row[2]):
                raise ValidationAppError("Assignee user must be active with verified credentials.")
            if role == "release_admin" and not bool(u_row[1]):
                raise ValidationAppError("User must hold report.release before release_admin assignment.")

            # Enforce strict maker-checker separation across case creator/owner and prior run actors.
            if c_row[0] is not None and UUID(str(c_row[0])) == user_id and role in {"reviewer", "release_admin"}:
                raise ConflictAppError(
                    "Maker-checker policy forbids assigning the case owner as reviewer or release_admin."
                )
            run_actors = conn.execute(
                """
                SELECT bool_or(submitted_by = %s) AS was_submitter,
                       bool_or(reviewed_by = %s) AS was_reviewer,
                       bool_or(released_by = %s) AS was_releaser
                FROM analysis_runs
                WHERE case_id = %s;
                """,
                (str(user_id), str(user_id), str(user_id), str(case_id)),
            ).fetchone()
            if run_actors is not None:
                was_submitter, was_reviewer, was_releaser = (bool(x) for x in run_actors)
                if role in {"reviewer", "release_admin"} and was_submitter:
                    raise ConflictAppError("Maker-checker conflict: report submitter cannot serve as reviewer or releaser.")
                if role in {"analyst", "release_admin"} and was_reviewer:
                    raise ConflictAppError("Maker-checker conflict: prior reviewer cannot serve as analyst or releaser.")
                if role in {"analyst", "reviewer"} and was_releaser:
                    raise ConflictAppError("Maker-checker conflict: prior releaser cannot serve as analyst or reviewer.")

            conn.execute(
                """
                INSERT INTO case_memberships (case_id, user_id, role, assigned_by)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (case_id, user_id) DO UPDATE SET
                    role = EXCLUDED.role,
                    assigned_by = EXCLUDED.assigned_by;
                """,
                (str(case_id), str(user_id), role, str(actor_id)),
            )
            if set_owner_if_unowned and c_row[0] is None and role == "analyst":
                conn.execute("UPDATE cases SET owner_id = %s WHERE id = %s;", (str(user_id), str(case_id)))
            conn.execute(
                """
                INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                VALUES (%s, 'case_member_assigned', 'cases', %s, %s::jsonb);
                """,
                (str(actor_id), str(case_id), json.dumps({"user_id": str(user_id), "role": role})),
            )
            conn.commit()

    def revoke_case_member(self, *, case_id: UUID, user_id: UUID, actor_id: UUID) -> None:
        with psycopg.connect(self.db_url, connect_timeout=5) as conn:
            conn.execute(
                "DELETE FROM case_memberships WHERE case_id = %s AND user_id = %s;",
                (str(case_id), str(user_id)),
            )
            conn.execute(
                """
                INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                VALUES (%s, 'case_member_revoked', 'cases', %s, %s::jsonb);
                """,
                (str(actor_id), str(case_id), json.dumps({"user_id": str(user_id)})),
            )
            conn.commit()

    def list_audit_logs(
        self,
        *,
        action: str | None = None,
        entity_type: str | None = None,
        entity_id: UUID | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if action:
            clauses.append("l.action = %s")
            params.append(action)
        if entity_type:
            clauses.append("l.entity_type = %s")
            params.append(entity_type)
        if entity_id:
            clauses.append("l.entity_id = %s")
            params.append(str(entity_id))
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(min(max(int(limit), 1), 200))

        with psycopg.connect(self.db_url, connect_timeout=5) as conn:
            rows = conn.execute(
                f"""
                SELECT l.id, l.actor_id, u.email, l.action, l.entity_type, l.entity_id, l.detail, l.created_at
                FROM audit_logs l
                LEFT JOIN users u ON u.id = l.actor_id
                {where_sql}
                ORDER BY l.created_at DESC
                LIMIT %s;
                """,
                tuple(params),
            ).fetchall()
        return [
            {
                "id": str(r[0]),
                "actor_id": str(r[1]) if r[1] else None,
                "actor_email": str(r[2]) if r[2] else None,
                "action": str(r[3]),
                "entity_type": str(r[4]),
                "entity_id": str(r[5]) if r[5] else None,
                "detail": project_audit_detail(str(r[3]), r[6]),
                "created_at": r[7].isoformat(),
            }
            for r in rows
        ]


def legacy_placeholder_hash() -> str:
    """Generate an unusable placeholder hash for external domain users."""
    return "!" + hashlib.sha256(secrets.token_bytes(32)).hexdigest()
