"""HTTP security headers, private cache control, report-only CSP, and shared admin login throttling."""
from __future__ import annotations

import os
from typing import Callable

from django.conf import settings
from django.http import HttpRequest, HttpResponse

from covenant_ai.app.runs import ensure_local_db_url
from covenant_ai.app.telemetry import new_correlation_id
from deals.auth_service import (
    GENERIC_LOGIN_ERROR,
    check_login_throttle,
    clear_login_failures,
    record_login_failure,
)

CSP_REPORT_ONLY_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'; "
    "form-action 'self'; "
    "report-uri /api/csp-report"
)


class SecurityHeadersAndRateLimitMiddleware:
    """Attach correlation ID, cache controls, report-only CSP, and shared django-admin throttle."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        correlation_id = new_correlation_id()
        request.correlation_id = correlation_id  # type: ignore[attr-defined]

        is_django_admin_login = (
            request.method == "POST" and request.path.rstrip("/") == "/django-admin/login"
        )
        admin_username = ""
        db_url = ""
        if is_django_admin_login:
            db_url = ensure_local_db_url(os.getenv("DATABASE_URL"))
            admin_username = str(request.POST.get("username") or "").strip().lower()
            retry_after = check_login_throttle(request, admin_username, db_url=db_url)
            if retry_after is not None:
                resp = HttpResponse(GENERIC_LOGIN_ERROR, status=429)
                resp["Retry-After"] = str(retry_after)
                self._apply_headers(request, resp, correlation_id)
                return resp

        response = self.get_response(request)

        if is_django_admin_login:
            if getattr(request, "user", None) is not None and request.user.is_authenticated:
                clear_login_failures(request, admin_username, db_url=db_url)
            else:
                record_login_failure(request, admin_username, db_url=db_url)

        self._apply_headers(request, response, correlation_id)
        return response

    @staticmethod
    def _apply_headers(request: HttpRequest, response: HttpResponse, correlation_id: str) -> None:
        response.setdefault("X-Correlation-Id", correlation_id)
        static_prefix = getattr(settings, "STATIC_URL", "/static/")
        if not request.path.startswith(static_prefix):
            response.setdefault("Cache-Control", "private, no-store, no-cache, must-revalidate")
            response.setdefault("Pragma", "no-cache")
            response.setdefault("Expires", "0")
            response.setdefault("Content-Security-Policy-Report-Only", CSP_REPORT_ONLY_POLICY)
