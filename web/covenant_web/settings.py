"""Local-first Django settings aligned with Covenant PostgreSQL invariants."""
from __future__ import annotations

import hashlib
import os
import re
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
AI_SRC_DIR = BASE_DIR.parent / "ai" / "src"
if str(AI_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(AI_SRC_DIR))

from django.core.exceptions import ImproperlyConfigured  # noqa: E402
from psycopg.conninfo import conninfo_to_dict  # noqa: E402
from covenant_ai.app.runs import ensure_local_db_url  # noqa: E402
from covenant_ai.providers.db_schema import _read_env_var  # noqa: E402

_INSECURE_SECRET_SHA256 = frozenset({
    hashlib.sha256(s.encode("utf-8")).hexdigest()
    for s in (
        "change-me",
        "changeme",
        "dev-key",
        "secret",
        "your_django_secret_key_here",
        "<generate-strong-random-secret-min-32-chars>",
        "covenant-local-dev-secret" + "-change-in-prod-2026",
    )
})


def _resolve_required_secret_key() -> str:
    raw = (_read_env_var("DJANGO_SECRET_KEY") or "").strip()
    raw_hash = hashlib.sha256(raw.lower().encode("utf-8")).hexdigest()
    if not raw or raw_hash in _INSECURE_SECRET_SHA256 or len(raw) < 32:
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY must be set to a strong non-placeholder secret (at least 32 chars; "
            "run 'python web/manage.py generate_local_secrets --write-env' for a missing key) "
            "in the environment or workspace .env."
        )
    return raw


SECRET_KEY = _resolve_required_secret_key()
DEBUG = (_read_env_var("DJANGO_DEBUG") or "0") == "1"
_IS_TEST_RUNTIME = "pytest" in sys.modules or (len(sys.argv) > 1 and sys.argv[1] == "test")
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]"] + (["testserver"] if _IS_TEST_RUNTIME else [])

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "deals.apps.DealsConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "covenant_web.middleware.SecurityHeadersAndRateLimitMiddleware",
]

ROOT_URLCONF = "covenant_web.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "deals" / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "covenant_web.wsgi.application"


def _build_db_config() -> dict[str, object]:
    url = ensure_local_db_url(os.getenv("DATABASE_URL"))
    parsed = conninfo_to_dict(url)
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": parsed.get("dbname") or "covenant_ai",
        "USER": parsed.get("user") or "covenant_user",
        "PASSWORD": parsed.get("password") or "",
        "HOST": parsed.get("host") or parsed.get("hostaddr") or "localhost",
        "PORT": parsed.get("port") or "5432",
    }


DATABASES = {"default": _build_db_config()}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "deals" / "static"]

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/login/"

SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
PUBLIC_TLS_ENABLED = (_read_env_var("COVENANT_PUBLIC_TLS") or "0") == "1"
SESSION_COOKIE_SECURE = PUBLIC_TLS_ENABLED or ((_read_env_var("DJANGO_SECURE_COOKIES") or "0") == "1")
CSRF_COOKIE_SECURE = SESSION_COOKIE_SECURE
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
DATA_UPLOAD_MAX_MEMORY_SIZE = 512 * 1024

if PUBLIC_TLS_ENABLED:
    public_host = (_read_env_var("COVENANT_PUBLIC_HOST") or "").strip().lower()
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if len(public_host) > 253 or not re.fullmatch(rf"{label}(?:\.{label})+", public_host):
        raise ImproperlyConfigured("Set COVENANT_PUBLIC_HOST to the exact DNS name served by HTTPS.")
    if DEBUG:
        raise ImproperlyConfigured("Public HTTPS requires DJANGO_DEBUG=0.")
    if len(SECRET_KEY) < 50 or len(set(SECRET_KEY)) < 5 or SECRET_KEY.startswith("django-insecure-"):
        raise ImproperlyConfigured("Public HTTPS requires a strong, separately provisioned DJANGO_SECRET_KEY.")
    ALLOWED_HOSTS = [public_host]
    SECURE_SSL_REDIRECT = True
    try:
        SECURE_HSTS_SECONDS = int(_read_env_var("COVENANT_HSTS_SECONDS") or "300")
    except ValueError as exc:
        raise ImproperlyConfigured("COVENANT_HSTS_SECONDS must be an integer.") from exc
    if not 1 <= SECURE_HSTS_SECONDS <= 63072000:
        raise ImproperlyConfigured("COVENANT_HSTS_SECONDS must be between 1 and 63072000.")
    SECURE_HSTS_INCLUDE_SUBDOMAINS = (_read_env_var("COVENANT_HSTS_SUBDOMAINS") or "0") == "1"
    SECURE_HSTS_PRELOAD = (_read_env_var("COVENANT_HSTS_PRELOAD") or "0") == "1"
    if SECURE_HSTS_PRELOAD and (SECURE_HSTS_SECONDS < 31536000 or not SECURE_HSTS_INCLUDE_SUBDOMAINS):
        raise ImproperlyConfigured("HSTS preload requires a year or more and coverage of all subdomains.")
    if (_read_env_var("COVENANT_TRUST_HTTPS_PROXY") or "0") == "1":
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
