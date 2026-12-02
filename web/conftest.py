"""Pytest bootstrap initializing Django settings against an isolated *_test database."""
from __future__ import annotations

import os
import secrets
import sys
from pathlib import Path

WEB_ROOT = Path(__file__).resolve().parent
AI_SRC = WEB_ROOT.parent / "ai" / "src"
for p in (str(WEB_ROOT), str(AI_SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)

from covenant_ai.providers.db_schema import _read_env_var, assert_test_db_url  # noqa: E402


def resolve_isolated_test_db_url() -> str:
    """Resolve explicit test DB URL and block accidental execution against dev databases."""
    explicit_test = os.getenv("COVENANT_TEST_DATABASE_URL") or _read_env_var("COVENANT_TEST_DATABASE_URL")
    candidate = explicit_test or os.getenv("DATABASE_URL")
    if not candidate:
        raise RuntimeError(
            "No isolated test database configured. Set COVENANT_TEST_DATABASE_URL or DATABASE_URL "
            "pointing to a dedicated local '*_test' database."
        )
    return assert_test_db_url(candidate)


os.environ["DATABASE_URL"] = resolve_isolated_test_db_url()
os.environ.setdefault("DJANGO_SECRET_KEY", f"pytest-ephemeral-{secrets.token_hex(24)}")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "covenant_web.settings")

import django  # noqa: E402

django.setup()
