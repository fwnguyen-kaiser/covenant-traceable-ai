"""Generate strong local Django & HMAC signing secrets outside version control."""
from __future__ import annotations

import secrets
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError


def mint_local_secrets() -> tuple[str, str]:
    """Generate high-entropy URL-safe secrets (64+ chars) passing Django W009 and HMAC-SHA256."""
    django_secret = secrets.token_urlsafe(48)
    packet_hmac_key = secrets.token_urlsafe(48)
    return django_secret, packet_hmac_key


class Command(BaseCommand):
    help = "Generate local DJANGO_SECRET_KEY and COVENANT_PACKET_SIGNING_KEY values (never committed)."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--write-env",
            action="store_true",
            help="Write generated secrets to an existing or new local .env file cleanly.",
        )
        parser.add_argument(
            "--env-path",
            default=".env",
            help="Target .env path when --write-env is set (must not be tracked in Git).",
        )

    def handle(self, *args, **options) -> None:
        django_secret, packet_hmac_key = mint_local_secrets()
        if not options["write_env"]:
            self.stdout.write("Generated fresh local secrets (sessions signed under prior DJANGO_SECRET_KEY will expire on rotation):")
            self.stdout.write(f"DJANGO_SECRET_KEY={django_secret}")
            self.stdout.write(f"COVENANT_PACKET_SIGNING_KEY={packet_hmac_key}")
            return

        target = Path(options["env_path"]).resolve()
        if target.name == ".env.example":
            raise CommandError("Refusing to write real secrets into tracked .env.example.")
        existing_lines = target.read_text(encoding="utf-8").splitlines() if target.is_file() else []
        updated_lines: list[str] = []
        seen_dj = False
        seen_hmac = False
        for line in existing_lines:
            stripped = line.strip()
            if stripped.startswith("DJANGO_SECRET_KEY="):
                updated_lines.append(f"DJANGO_SECRET_KEY={django_secret}")
                seen_dj = True
            elif stripped.startswith("COVENANT_PACKET_SIGNING_KEY="):
                updated_lines.append(f"COVENANT_PACKET_SIGNING_KEY={packet_hmac_key}")
                seen_hmac = True
            else:
                updated_lines.append(line)
        if not seen_dj:
            updated_lines.append(f"DJANGO_SECRET_KEY={django_secret}")
        if not seen_hmac:
            updated_lines.append(f"COVENANT_PACKET_SIGNING_KEY={packet_hmac_key}")
        target.write_text("\n".join(updated_lines) + "\n", encoding="utf-8")
        self.stdout.write(
            self.style.SUCCESS(
                f"Wrote fresh 64+ char secrets to {target.name}. "
                "Existing sessions under the previous DJANGO_SECRET_KEY will require re-authentication."
            )
        )
