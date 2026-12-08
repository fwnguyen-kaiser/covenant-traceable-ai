"""Exercise public Django startup and middleware without a public listener or real secrets."""
import os
from pathlib import Path
import secrets
import subprocess
import sys

import pytest


WEB = Path(__file__).resolve().parents[3] / "web"


def public_python(script, **overrides):
    env = {**os.environ, "DJANGO_SETTINGS_MODULE": "covenant_web.settings", "DJANGO_DEBUG": "0",
           "COVENANT_PUBLIC_TLS": "1", "COVENANT_PUBLIC_HOST": "demo.example.test",
           "DJANGO_SECRET_KEY": secrets.token_urlsafe(48), "COVENANT_HSTS_SECONDS": "300",
           "COVENANT_HSTS_PRELOAD": "0", "COVENANT_HSTS_SUBDOMAINS": "0",
           "COVENANT_TRUST_HTTPS_PROXY": "0", **overrides}
    return subprocess.run([sys.executable, "-c", script], env=env, cwd=WEB,
                          capture_output=True, text=True)


def test_public_host_redirect_secure_cookies_and_hsts():
    result = public_python("""
import django
django.setup()
from django.conf import settings
from django.core.checks import run_checks
from django.core.exceptions import DisallowedHost
from django.http import HttpResponse
from django.middleware.security import SecurityMiddleware
from django.test import RequestFactory
middleware = SecurityMiddleware(lambda request: HttpResponse("ok"))
factory = RequestFactory(HTTP_HOST="demo.example.test")
response = middleware(factory.get("/login/", HTTP_X_FORWARDED_PROTO="https"))
assert response.status_code == 301 and response.url == "https://demo.example.test/login/"
response = middleware(factory.get("/login/", secure=True))
assert response.status_code == 200 and response["Strict-Transport-Security"] == "max-age=300"
assert settings.SESSION_COOKIE_SECURE and settings.CSRF_COOKIE_SECURE
try:
    factory.get("/", HTTP_HOST="unassigned.example.test").get_host()
except DisallowedHost:
    pass
else:
    raise AssertionError("Unassigned host accepted")
ids = {c.id for c in run_checks(include_deployment_checks=True)}
assert not ids.intersection({"security.W004", "security.W008", "security.W009", "security.W012", "security.W016"})
""")
    assert result.returncode == 0, result.stderr


def test_explicit_trusted_tls_proxy():
    result = public_python("""
import django
django.setup()
from django.test import RequestFactory
assert RequestFactory().get("/", HTTP_X_FORWARDED_PROTO="https").is_secure()
""", COVENANT_TRUST_HTTPS_PROXY="1")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("invalid", [
    {"DJANGO_SECRET_KEY": "a" * 64}, {"DJANGO_DEBUG": "1"},
    {"COVENANT_PUBLIC_HOST": "*"}, {"COVENANT_HSTS_PRELOAD": "1"},
])
def test_public_startup_rejects_unsafe_settings(invalid):
    result = public_python("import django; django.setup()", **invalid)
    assert result.returncode != 0 and "ImproperlyConfigured" in result.stderr
