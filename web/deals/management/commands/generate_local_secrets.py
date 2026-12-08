"""Create missing local secrets without printing or rotating them."""
from __future__ import annotations

import os
import secrets
import stat
import subprocess
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError


ROOT = Path(__file__).resolve().parents[4]


def _destination(path: str) -> Path:
    target = Path(path).absolute()
    if target.name != ".env" or target.resolve() != target or target.is_symlink():
        raise CommandError("Use a regular, untracked .env destination.")
    if target.exists() and (not target.is_file() or target.stat().st_nlink != 1):
        raise CommandError("Refusing a linked or nonregular destination.")
    if any((p / ".git").exists() for p in target.parents):
        result = subprocess.run(
            ["git", "-C", str(target.parent), "check-ignore", "-q", "--", ".env"],
            capture_output=True, check=False,
        )
        if result.returncode != 0:
            raise CommandError("Refusing a tracked or non-ignored destination.")
    return target


class Command(BaseCommand):
    requires_system_checks = []
    help = "Append a missing Django secret. Use --packet-key separately to enable packet signing."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--write-env", action="store_true")
        parser.add_argument("--env-path", default=str(ROOT / ".env"))
        parser.add_argument("--packet-key", action="store_true",
                            help="Set up only the packet signing key. Back it up before use.")

    def handle(self, *args, **options) -> None:
        if not options["write_env"]:
            self.stdout.write("No changes. Use --write-env to create a missing key.")
            return
        name = "COVENANT_PACKET_SIGNING_KEY" if options["packet_key"] else "DJANGO_SECRET_KEY"
        target = _destination(options["env_path"])
        if name in os.environ:
            self.stdout.write(f"Preserved {name} from the environment.")
            return
        lock = target.with_name(".env.setup-lock")
        try:
            lock.touch(exist_ok=False)
        except FileExistsError as exc:
            raise CommandError("Key setup is already locked. Check for another setup process.") from exc
        try:
            flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(target, flags, 0o600), "a+b") as stream:
                info = os.fstat(stream.fileno())
                if info.st_nlink != 1 or not stat.S_ISREG(info.st_mode):
                    raise CommandError("Refusing a linked or nonregular file.")
                stream.seek(0)
                data = stream.read()
                try:
                    lines = data.decode("utf-8-sig").splitlines()
                except UnicodeError:
                    raise CommandError("Expected a UTF-8 .env file.") from None
                for line in lines:
                    field, sep, _ = line.partition("=")
                    if sep and field.strip().removeprefix("export ").strip() == name:
                        self.stdout.write(f"Preserved {name}. Check any placeholder manually.")
                        return
                newline = b"\r\n" if b"\r\n" in data else b"\n"
                prefix = newline if data and not data.endswith(b"\n") else b""
                stream.write(prefix + f"{name}={secrets.token_urlsafe(48)}".encode() + newline)
            self.stdout.write(f"Created {name}. Keep a private backup.")
        finally:
            lock.unlink()
