"""Operator recovery command to clear locked failed-login throttles."""
from __future__ import annotations

import os

from django.core.management.base import BaseCommand, CommandError

from covenant_ai.app.errors import ValidationAppError
from covenant_ai.app.runs import ensure_local_db_url
from deals.auth_service import unlock_login_throttle


class Command(BaseCommand):
    help = "Clear login throttle lockouts for a specific email account or all local scopes."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--email", help="Account email to unlock.")
        parser.add_argument("--all", action="store_true", dest="clear_all", help="Clear all login throttle records.")

    def handle(self, *args, **options) -> None:
        db_url = ensure_local_db_url(os.getenv("DATABASE_URL"))
        try:
            removed = unlock_login_throttle(
                email=options.get("email"),
                clear_all=bool(options.get("clear_all")),
                db_url=db_url,
            )
        except ValidationAppError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS(f"Cleared {removed} login throttle record(s)."))
