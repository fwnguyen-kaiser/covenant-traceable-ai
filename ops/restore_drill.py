"""Restore a synthetic signed Covenant case into a fresh, isolated PostgreSQL container."""
from contextlib import contextmanager
import json
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time
from uuid import uuid4

from covenant_ai.providers.postgres_repo import (
    compute_packet_hmac, packet_sha256_digest, verify_stored_packet_hmac,
)

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def isolated_postgres(image):
    container = subprocess.check_output([
        "docker", "run", "-d", "--rm", "--network=none", "--tmpfs", "/var/lib/postgresql/data",
        "-e", "POSTGRES_HOST_AUTH_METHOD=trust", image, "postgres", "-c", "listen_addresses=",
    ], text=True).strip()
    if not re.fullmatch(r"[0-9a-f]{64}", container):
        raise RuntimeError("Docker did not return a new container ID.")
    try:
        # The entrypoint also starts a temporary server. Wait for the final postgres process.
        for _ in range(120):
            ready = subprocess.run(["docker", "exec", container, "sh", "-c",
                                    'test "$(cat /proc/1/comm)" = postgres && pg_isready -U postgres'],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if ready.returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("The isolated PostgreSQL server failed to start.")
        yield container
    finally:
        subprocess.run(["docker", "stop", container], check=True, stdout=subprocess.DEVNULL)


def sql(container, statement):
    return subprocess.check_output(
        ["docker", "exec", "-i", container, "psql", "-XqAt", "-U", "postgres", "-v", "ON_ERROR_STOP=1"],
        input=statement, text=True, encoding="utf-8",
    ).strip()


def main():
    image = subprocess.check_output(["docker", "compose", "--env-file", ".env.example", "-f",
                                     "docker-compose.yml", "config", "--images", "postgres"],
                                    cwd=ROOT, text=True).strip()
    if not re.fullmatch(r"pgvector/pgvector:[\w.-]+@sha256:[a-f0-9]{64}", image):
        raise ValueError("Expected a pinned pgvector image for the postgres service.")
    run_id, case_id = uuid4(), uuid4()
    packet = {"company_profile": {"company_name": "Restore drill", "cash": "0", "total_debt": None},
              "signing_mode": "signed", "audit_verdict": "pass"}
    digest = packet_sha256_digest(packet)
    with tempfile.TemporaryDirectory(prefix="covenant-drill-") as temp:
        archive = Path(temp) / "synthetic.dump"
        key_file = Path(temp) / "separate-test-key"
        key_file.write_bytes(secrets.token_bytes(32))
        mac = compute_packet_hmac(run_id, digest, key_file.read_bytes())
        with isolated_postgres(image) as source:
            sql(source, (ROOT / "db" / "init.sql").read_text(encoding="utf-8"))
            # All interpolated data is generated locally for this synthetic case.
            sql(source, f"""
                BEGIN;
                INSERT INTO cases(id, company_name) VALUES ('{case_id}', 'Restore drill');
                INSERT INTO analysis_runs(id, case_id, status, review_packet, packet_hmac)
                VALUES ('{run_id}', '{case_id}', 'completed', '{json.dumps(packet)}', '{mac}');
                INSERT INTO report_approvals(run_id, digest, packet_hmac, reviewer_sid)
                VALUES ('{run_id}', '{digest}', '{mac}', 'synthetic-reviewer');
                COMMIT;
            """)
            with archive.open("xb") as output:
                subprocess.run(["docker", "exec", source, "pg_dump", "-U", "postgres", "-Fc",
                                "-d", "postgres"], stdout=output, check=True)
        with isolated_postgres(image) as restored:
            with archive.open("rb") as source_file:
                subprocess.run(["docker", "exec", "-i", restored, "pg_restore", "--exit-on-error",
                                "--single-transaction", "-U", "postgres", "-d", "postgres"],
                               stdin=source_file, check=True)
            row = json.loads(sql(restored, f"""
                SELECT json_build_array(r.review_packet, r.packet_hmac, a.digest, a.packet_hmac)
                FROM cases c JOIN analysis_runs r ON r.case_id=c.id
                JOIN report_approvals a ON a.run_id=r.id
                WHERE c.id='{case_id}' AND r.id='{run_id}';
            """))
            recovered_digest = packet_sha256_digest(row[0])
            if row[0] != packet or recovered_digest != digest or row[2] != digest or row[1] != row[3]:
                raise ValueError("Restored packet or approval differs from the source.")
            verify_stored_packet_hmac(run_id, recovered_digest, row[1], key=key_file.read_bytes(),
                                      require_verified=True)
            print("Restore passed. Case, frozen packet, approval digest and external-key HMAC verified.")


if __name__ == "__main__":
    main()
