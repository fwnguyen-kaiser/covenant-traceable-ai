"""1:1 identity provisioning and legacy account activation bridging Django auth & public.users."""
from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg
from django.contrib.auth import authenticate
from django.contrib.auth.models import Permission, User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import connection, transaction
from psycopg.conninfo import conninfo_to_dict

from covenant_ai.app.admin import AdminIdentityService
from covenant_ai.app.authz import ActorContext, AuthorizationService
from covenant_ai.app.errors import ForbiddenActionError, ValidationAppError
from covenant_ai.app.runs import ensure_local_db_url
from covenant_ai.app.telemetry import emit_security_event

GENERIC_LOGIN_ERROR = "Invalid credentials or temporary sign-in limit reached."
LOGIN_WINDOW_SECONDS = 900
MAX_ACCOUNT_FAILED_ATTEMPTS = 8
MAX_IP_FAILED_ATTEMPTS = 25
LOGIN_LOCKOUT_SECONDS = 300


def _validate_account_password(password: str, *, email: str, user: User | None = None) -> None:
    candidate_user = user or User(username=email, email=email)
    try:
        validate_password(password, user=candidate_user)
    except DjangoValidationError as exc:
        raise ValidationAppError(
            "Password failed security policy validation: " + "; ".join(exc.messages),
            field_errors={"password": "; ".join(exc.messages)},
        ) from exc


def _client_ip(request: Any) -> str:
    meta = getattr(request, "META", {}) or {}
    return str(meta.get("REMOTE_ADDR") or "unknown").strip()[:64] or "unknown"


def _throttle_scopes(request: Any, email: str) -> list[tuple[str, str, int]]:
    clean_email = (email or "").strip().lower()
    scopes: list[tuple[str, str, int]] = []
    if clean_email:
        acct_digest = hashlib.sha256(clean_email.encode("utf-8")).hexdigest()[:32]
        scopes.append((f"account:{acct_digest}", "account", MAX_ACCOUNT_FAILED_ATTEMPTS))
    ip_addr = _client_ip(request)
    ip_digest = hashlib.sha256(ip_addr.encode("utf-8")).hexdigest()[:32]
    scopes.append((f"ip:{ip_digest}", "ip", MAX_IP_FAILED_ATTEMPTS))
    return scopes


def _throttle_limits() -> tuple[int, int, int, int]:
    def _env_int(name: str, default: int) -> int:
        raw = (os.getenv(name) or "").strip()
        try:
            val = int(raw) if raw else default
            return max(1, val)
        except ValueError:
            return default

    return (
        _env_int("COVENANT_LOGIN_WINDOW_SECONDS", LOGIN_WINDOW_SECONDS),
        _env_int("COVENANT_LOGIN_MAX_ACCOUNT_ATTEMPTS", MAX_ACCOUNT_FAILED_ATTEMPTS),
        _env_int("COVENANT_LOGIN_MAX_IP_ATTEMPTS", MAX_IP_FAILED_ATTEMPTS),
        _env_int("COVENANT_LOGIN_LOCKOUT_SECONDS", LOGIN_LOCKOUT_SECONDS),
    )


def check_login_throttle(request: Any, email: str, *, db_url: str | None = None) -> int | None:
    """Return remaining lockout seconds if account or source IP exceeded failed login threshold."""
    resolved_db = ensure_local_db_url(db_url)
    _, max_acct, max_ip, _ = _throttle_limits()
    scopes = [
        (k, st, max_acct if st == "account" else max_ip)
        for k, st, _ in _throttle_scopes(request, email)
    ]
    now = datetime.now(UTC)
    max_retry = 0
    with psycopg.connect(resolved_db, connect_timeout=5) as conn:
        for key, scope_type, _ in scopes:
            row = conn.execute(
                "SELECT locked_until, failed_count FROM auth_login_attempts WHERE scope_key = %s;",
                (key,),
            ).fetchone()
            if row and row[0] is not None and row[0] > now:
                rem = max(1, int((row[0] - now).total_seconds()))
                max_retry = max(max_retry, rem)
                emit_security_event(
                    "auth_login_throttled",
                    outcome="throttled",
                    correlation_id=getattr(request, "correlation_id", None),
                    scope_type=scope_type,
                    attempt_count=int(row[1] or 0),
                    retry_after_s=rem,
                )
    return max_retry or None


def record_login_failure(request: Any, email: str, *, db_url: str | None = None) -> int | None:
    """Record a failed login across account & IP scopes; return lockout seconds if triggered."""
    resolved_db = ensure_local_db_url(db_url)
    win_s, max_acct, max_ip, lock_s = _throttle_limits()
    scopes = [
        (k, st, max_acct if st == "account" else max_ip)
        for k, st, _ in _throttle_scopes(request, email)
    ]
    now = datetime.now(UTC)
    window_cutoff = now - timedelta(seconds=win_s)
    lock_until: datetime | None = None
    triggered_retry = 0
    with psycopg.connect(resolved_db, connect_timeout=5) as conn:
        for key, scope_type, limit in scopes:
            row = conn.execute(
                """
                SELECT failed_count, first_failed_at, locked_until
                FROM auth_login_attempts
                WHERE scope_key = %s
                FOR UPDATE;
                """,
                (key,),
            ).fetchone()
            if row is None:
                new_cnt = 1
                first_at = now
                new_lock = now + timedelta(seconds=lock_s) if new_cnt >= limit else None
                conn.execute(
                    """
                    INSERT INTO auth_login_attempts (scope_key, scope_type, failed_count, first_failed_at, last_failed_at, locked_until)
                    VALUES (%s, %s, %s, %s, %s, %s);
                    """,
                    (key, scope_type, new_cnt, first_at, now, new_lock),
                )
            else:
                prev_cnt, first_at, cur_lock = int(row[0] or 0), row[1], row[2]
                expired = first_at is None or first_at < window_cutoff or (cur_lock is not None and cur_lock <= now)
                new_cnt = 1 if expired else prev_cnt + 1
                new_first = now if expired else first_at
                new_lock = cur_lock if (cur_lock is not None and cur_lock > now) else (
                    now + timedelta(seconds=lock_s) if new_cnt >= limit else None
                )
                conn.execute(
                    """
                    UPDATE auth_login_attempts
                    SET failed_count = %s, first_failed_at = %s, last_failed_at = %s, locked_until = %s
                    WHERE scope_key = %s;
                    """,
                    (new_cnt, new_first, now, new_lock, key),
                )
            if new_lock is not None and new_lock > now:
                triggered_retry = max(triggered_retry, max(1, int((new_lock - now).total_seconds())))
                lock_until = new_lock
        conn.commit()
    emit_security_event(
        "auth_login_failed",
        outcome="throttled" if lock_until is not None else "denied",
        correlation_id=getattr(request, "correlation_id", None),
        retry_after_s=triggered_retry or None,
    )
    return triggered_retry or None


def clear_login_failures(request: Any, email: str, *, db_url: str | None = None) -> None:
    """Clear per-account failed login counters after verified authentication."""
    resolved_db = ensure_local_db_url(db_url)
    acct_keys = [k for k, st, _ in _throttle_scopes(request, email) if st == "account"]
    if not acct_keys:
        return
    with psycopg.connect(resolved_db, connect_timeout=5) as conn:
        for k in acct_keys:
            conn.execute("DELETE FROM auth_login_attempts WHERE scope_key = %s;", (k,))
        conn.commit()


def unlock_login_throttle(*, email: str | None = None, clear_all: bool = False, db_url: str | None = None) -> int:
    """Practical operator recovery helper to clear locked login counters."""
    resolved_db = ensure_local_db_url(db_url)
    with psycopg.connect(resolved_db, connect_timeout=5) as conn:
        if clear_all:
            cur = conn.execute("DELETE FROM auth_login_attempts;")
            deleted = cur.rowcount or 0
        elif email and email.strip():
            acct_digest = hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:32]
            cur = conn.execute("DELETE FROM auth_login_attempts WHERE scope_key = %s;", (f"account:{acct_digest}",))
            deleted = cur.rowcount or 0
        else:
            raise ValidationAppError("Provide email or clear_all=True.")
        conn.commit()
    emit_security_event("auth_login_unlocked", outcome="ok", reason_code="operator_unlock")
    return deleted


class _DjangoCursorResult:
    def __init__(self, cursor: Any) -> None:
        self._cur = cursor

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()


class _DjangoConnAdapter:
    """Expose psycopg-style .execute() over Django's atomic transaction connection."""

    def __init__(self, dj_conn: Any) -> None:
        self._dj_conn = dj_conn

    def execute(self, sql: str, params: Any = ()) -> _DjangoCursorResult:
        cur = self._dj_conn.cursor()
        cur.execute(sql, params)
        return _DjangoCursorResult(cur)


def _use_shared_django_conn(resolved_db: str) -> Any | None:
    """Return shared Django connection adapter when resolved_db matches Django's DB."""
    dj_name = str(connection.settings_dict.get("NAME") or "")
    target_name = str(conninfo_to_dict(resolved_db).get("dbname") or "")
    if dj_name and target_name and dj_name == target_name:
        return _DjangoConnAdapter(connection)
    return None


def _release_permission() -> Permission:
    return Permission.objects.get(content_type__app_label="deals", codename="release")


def provision_web_user(
    *,
    email: str,
    password: str,
    role: str = "analyst",
    can_release_report: bool = False,
    is_staff_admin: bool = False,
    actor_id: UUID | None = None,
    db_url: str | None = None,
) -> tuple[User, UUID]:
    """Create a Django User + verified public.users UUID linked 1:1 atomically."""
    clean_email = email.strip().lower()
    _validate_account_password(password, email=clean_email)
    resolved_db = ensure_local_db_url(db_url)
    admin_svc = AdminIdentityService(resolved_db)

    with transaction.atomic():
        dj_user = User.objects.create_user(
            username=clean_email,
            email=clean_email,
            password=password,
            is_staff=bool(is_staff_admin or role == "admin"),
            is_active=True,
        )
        if can_release_report:
            dj_user.user_permissions.add(_release_permission())
        shared_conn = _use_shared_django_conn(resolved_db)
        domain_uid = admin_svc.register_domain_user(
            email=clean_email,
            role=role,
            django_user_id=dj_user.id,
            password_hash=dj_user.password,
            actor_id=actor_id,
            is_active=True,
            can_release_report=can_release_report,
            conn=shared_conn,
        )
    return dj_user, domain_uid


def activate_legacy_domain_user(
    *,
    domain_user_id: UUID,
    email: str,
    new_password: str,
    actor_id: UUID | None = None,
    db_url: str | None = None,
) -> User:
    """Reset/verify credentials for a pre-migration public.users UUID row atomically."""
    clean_email = email.strip().lower()
    resolved_db = ensure_local_db_url(db_url)
    admin_svc = AdminIdentityService(resolved_db)

    with transaction.atomic():
        dj_user, _ = User.objects.get_or_create(
            username=clean_email,
            defaults={"email": clean_email, "is_active": True},
        )
        _validate_account_password(new_password, email=clean_email, user=dj_user)
        dj_user.set_password(new_password)
        dj_user.is_active = True
        dj_user.save()
        shared_conn = _use_shared_django_conn(resolved_db)
        admin_svc.activate_legacy_user(
            user_id=domain_user_id,
            django_user_id=dj_user.id,
            password_hash=dj_user.password,
            actor_id=actor_id,
            conn=shared_conn,
        )
    return dj_user


def update_user_role_and_status(
    *,
    target_user_id: UUID,
    actor: ActorContext,
    role: str | None = None,
    is_active: bool | None = None,
    db_url: str | None = None,
) -> dict[str, Any]:
    """Update user role/active flag atomically across domain public.users and Django auth_user."""
    resolved_db = ensure_local_db_url(db_url)
    admin_svc = AdminIdentityService(resolved_db)
    with transaction.atomic():
        shared_conn = _use_shared_django_conn(resolved_db)
        updated = admin_svc.update_user_account(
            target_user_id=target_user_id,
            role=role,
            is_active=is_active,
            actor_id=actor.user_id,
            conn=shared_conn,
        )
        dj_id = updated.get("django_user_id")
        if dj_id is not None:
            dj_user = User.objects.select_for_update().filter(id=dj_id).first()
            if dj_user is not None:
                if is_active is not None:
                    dj_user.is_active = is_active
                if role is not None:
                    dj_user.is_staff = role == "admin"
                dj_user.save()
    return updated


def set_user_release_capability(
    *,
    target_user_id: UUID,
    can_release: bool,
    actor: ActorContext,
    db_url: str | None = None,
) -> None:
    """Explicit audited atomic grant/revocation for report.release (domain + Django perm)."""
    resolved_db = ensure_local_db_url(db_url)
    admin_svc = AdminIdentityService(resolved_db)
    with transaction.atomic():
        shared_conn = _use_shared_django_conn(resolved_db)
        dj_id = admin_svc.set_release_permission(
            target_user_id=target_user_id,
            can_release=can_release,
            actor_id=actor.user_id,
            conn=shared_conn,
        )
        if dj_id is not None:
            dj_user = User.objects.select_for_update().filter(id=dj_id).first()
            if dj_user is not None:
                perm = _release_permission()
                if can_release:
                    dj_user.user_permissions.add(perm)
                else:
                    dj_user.user_permissions.remove(perm)


def load_request_actor(django_user: Any, db_url: str | None = None) -> ActorContext:
    """Resolve live PostgreSQL ActorContext strictly from the authenticated Django session."""
    if not getattr(django_user, "is_authenticated", False):
        raise ForbiddenActionError("Authentication required.")
    resolved_db = ensure_local_db_url(db_url)
    authz = AuthorizationService(resolved_db)
    actor = authz.load_actor_by_django_user(int(django_user.id))
    if actor is None:
        raise ForbiddenActionError("Account lacks a verified domain identity.")
    actor.ensure_active()
    effective_release = actor.can_release_report and bool(django_user.has_perm("deals.release"))
    if effective_release != actor.can_release_report:
        actor = ActorContext(
            user_id=actor.user_id,
            email=actor.email,
            role=actor.role,
            is_active=actor.is_active,
            can_release_report=effective_release,
            credentials_verified=actor.credentials_verified,
            django_user_id=actor.django_user_id,
        )
    return actor


def authenticate_web_credentials(request: Any, username_or_email: str, password: str) -> User | None:
    user = authenticate(request, username=username_or_email.strip().lower(), password=password)
    if user is None:
        return None
    try:
        load_request_actor(user)
    except ForbiddenActionError:
        return None
    return user


def authenticate_with_throttle(
    request: Any,
    username_or_email: str,
    password: str,
    *,
    db_url: str | None = None,
) -> tuple[User | None, int | None]:
    """Authenticate credentials while enforcing shared DB login throttling across HTML & API."""
    resolved_db = ensure_local_db_url(db_url)
    clean_email = (username_or_email or "").strip().lower()
    retry_after = check_login_throttle(request, clean_email, db_url=resolved_db)
    if retry_after is not None:
        return None, retry_after
    user = authenticate_web_credentials(request, clean_email, password)
    if user is None:
        record_login_failure(request, clean_email, db_url=resolved_db)
        return None, None
    clear_login_failures(request, clean_email, db_url=resolved_db)
    return user, None
