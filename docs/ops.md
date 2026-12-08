# Operations & Database Guide

> Local Docker Compose PostgreSQL, offline baseline seeding (`cover-gaap-v3`), provider modes, Git hygiene hooks, and incident runbook.

[Setup](../README.md) | [Reference](./reference.md) | [Eval & QA](./eval.md) | [Integrity Spec](./financial-data-integrity.md)

## Docker Compose Services (`docker-compose.yml`)

| Service | Container | Binding | Profile | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `postgres` | `covenant-postgres` (`pgvector/pgvector:pg16`) | `127.0.0.1:5432` | default | Primary domain DB (`covenant_ai`), requires `POSTGRES_PASSWORD` in `.env` |
| `adminer` | `covenant-adminer` | `127.0.0.1:8080` | `debug-db` | Opt-in local SQL inspector (`docker compose --profile debug-db up -d adminer`) |
| `redis` | `covenant-redis` (`post-mvp` profile) | `127.0.0.1:6379` | `post-mvp` | Reserved password-protected (`REDIS_PASSWORD`) post-MVP service |

Because `db/init.sql` only executes on brand-new Docker volumes, run `ensure_domain_schema()` whenever pulling schema upgrades onto an existing volume.

## Baseline Seeding & Method Versioning

Baseline public-company snapshots live in PostgreSQL (`financial_datapoints.run_id IS NULL`) tagged with a `peer_baseline_batches.method_version`:

```powershell
# Restore the SEC cache and dated market-price CSV before an offline seed.
Push-Location ai
.\.venv\Scripts\python.exe -m covenant_ai.scripts.seed_db --method-version cover-gaap-v3 --offline

# Roll back active DB baseline explicitly to historical v2 rules
.\.venv\Scripts\python.exe -m covenant_ai.scripts.seed_db --method-version cover-gaap-v2 --offline

# Re-seed isolated test database cleanly using a placeholder/env test password
.\.venv\Scripts\python.exe -m covenant_ai.scripts.seed_db --db-url "postgresql://covenant_test_user:<your-test-db-password>@127.0.0.1:5432/covenant_ai_test" --method-version cover-gaap-v3 --offline
Pop-Location
```

## Security Controls & Isolation

- **External Packet Signing (`COVENANT_PACKET_SIGNING_KEY`):** Canonical SHA-256 digests alone detect stale UI snapshots or accidental corruption, **not** malicious direct database writes. Configure an external `COVENANT_PACKET_SIGNING_KEY` outside PostgreSQL to compute `packet_hmac` signatures on frozen `analysis_runs` / `report_approvals` and HMAC-chained `report_review_events`.
- **Database Role Isolation for Tests:** Provision a dedicated PostgreSQL test role (e.g. `covenant_test_user`) owning only `covenant_ai_test` (with zero privileges on `covenant_ai`) and export `COVENANT_TEST_DATABASE_URL` in `.env` or test shell sessions. `assert_test_db_url()` blocks running web/E2E tests against non-`*_test` databases.

### Public HTTPS and key setup

The classroom demo runs on loopback HTTP. For a public deployment, provision the actual hostname and certificate on a reverse proxy, bind a production WSGI server to a private interface, and serve static assets at the proxy or a static file server. Keep PostgreSQL and the optional Compose services on loopback. The following environment values apply to the Django deployment process.

| Setting | Value and effect |
| --- | --- |
| `COVENANT_PUBLIC_TLS`, `DJANGO_DEBUG` | Set to `1` and `0` respectively. Django redirects HTTP and marks both session and CSRF cookies Secure. |
| `COVENANT_PUBLIC_HOST` | Set to the exact DNS hostname served by the proxy. Django accepts only this host. |
| `COVENANT_TRUST_HTTPS_PROXY` | Set to `1` only when clients cannot reach the WSGI listener and the proxy strips any inbound `X-Forwarded-Proto` header and writes the actual scheme. Otherwise leave at `0`. |
| `DJANGO_SECRET_KEY` | Provision a persistent, randomly generated key from the deployment secret store. The setup command generates a 64-character value in a new, private `.env`. |
| `COVENANT_HSTS_SECONDS` | Starts at 300 seconds for TLS rollout. Increase after validating redirects, certificates and renewal. |

For a fresh deployment, run `python web/manage.py generate_local_secrets --write-env --env-path <private-directory>/.env` with the Django key unset and the destination directory already created. Supply the resulting key to the deployment process. Protect the file with OS permissions. Existing key entries are preserved. To replace a weak key on an existing site, schedule a rotation in the secret store, restart all Django workers together and plan for session reauthentication. Keep the packet HMAC key in its own secret and backup.

Run `python web/manage.py check --deploy` with the deployment environment. The initial HTTPS profile addresses W004, W008, W009, W012 and W016. W005 and W021 reflect two domain-owner decisions. Enable `COVENANT_HSTS_SUBDOMAINS=1` only after verifying HTTPS coverage of every subdomain. Enable `COVENANT_HSTS_PRELOAD=1` only after approving long-lived preload policy and setting at least one year. Publishing the preload header and applying to the browser preload list are separate actions. Verify the real login through the proxy, the HTTP redirect, cookie flags and HTTPS response header. [Django deployment checklist](https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/)

### Reproduce and audit the Python installation

The Windows x64 CPython 3.12 lock covers direct and transitive packages for the existing AI and web requirements, plus local package build tools. The editable project itself comes from the checked-out source. Optional browser and audit tools have separate installation steps. To refresh the lock on the target platform, run from the repo root with uv and a Python 3.12 environment available.

```powershell
uv pip compile --python ai/.venv/Scripts/python.exe --python-version 3.12 --generate-hashes --only-binary :all: --output-file ai/requirements-win-py312.lock ai/requirements-install.in ai/pyproject.toml
pip-audit --disable-pip --require-hashes -r ai/requirements-win-py312.lock
```

Review the lock diff, install into a new environment using the README commands, then run the tests. A Linux deployment needs a lock generated and tested for its own Python/platform combination. [uv dependency locking](https://docs.astral.sh/uv/pip/compile/)

### Scan the exact container images

With Docker Desktop running in Linux container mode, run `python ops/scan_images.py` from the repo root for the default Postgres service. Add `--all-profiles` to include Adminer and Redis. The scanner fetches public Linux/amd64 images by digest and uses a dedicated vulnerability database cache volume. Exit 0 means no HIGH/CRITICAL package findings were reported, 1 means findings, and 2 means the scan could not complete. Review the affected package, advisory and fixed version before changing an image digest. A package finding alone does not establish application exploitability. [Trivy image scanning](https://trivy.dev/docs/latest/target/container_image/)

#### Recorded scan results

The 2026-12-07 Linux/amd64 scan reported these package findings for the locked Compose digests. Counts can change when Trivy refreshes its advisory database.

| Service | Digest prefix | HIGH | CRITICAL |
| --- | --- | ---: | ---: |
| PostgreSQL/pgvector | `484e838076e0` | 123 | 4 |
| Redis, optional | `7f7d30b7fdd0` | 7 | 0 |
| Adminer, optional | `037125c2bc48` | 16 | 0 |

The PostgreSQL 16 tag still pointed to the pinned image at scan time. The alternative Debian Trixie image reported 155 HIGH and 2 CRITICAL findings. Review the advisories and test any replacement on a restored copy before using it with an existing volume.

Three of the four CRITICAL entries had no fixed package version listed by Trivy for the current distribution. The fourth concerned Go's standard library embedded in a binary. Rebuilding or replacing that binary requires an updated image. Refresh and scan candidate digests, test restoration, and review remaining findings before a public rollout.

### Exercise PostgreSQL recovery

Run `python ops/restore_drill.py` from the root using the project Python environment and Docker. It creates a temporary PostgreSQL 16 instance with the repository schema, a synthetic case, a signed packet and an approval. It takes a custom-format dump, stops the source instance and restores the archive transactionally into a second instance. Success requires matching case/run IDs, the original packet content and approval digest, and HMAC verification with the disposable key held outside PostgreSQL. Both instances use RAM-backed data directories and have no network access.

For an operational backup, use `pg_dump -Fc` against the intended database under an authorized backup identity. Store the archive encrypted with restricted access and back up the signing key separately. Also record the PostgreSQL/extension versions, required roles and configuration. Periodically restore into a new, isolated database with `pg_restore --exit-on-error --single-transaction`, verify an existing approved packet with the recovered key, and record recovery time. The synthetic drill exercises the mechanism. Recovery from a real backup requires testing the actual archive, credentials and key backup. [PostgreSQL backup and restore](https://www.postgresql.org/docs/16/backup-dump.html)

### Verified Offline Cache Coverage (`seed_db --offline`)

- Local cache (`ai/src/covenant_ai/.edgar_cache/`) holds **`1,971`** cached SEC/Yahoo files across **`232`** verified catalog companies spanning all **`10`** industries.
- Active `cover-gaap-v3` baseline resolves **`160` FY** and **`137` LTM** eligible peers atomically inside one advisory-locked transaction (`pg_advisory_xact_lock`) and records `filed:<YYYY-MM-DD>` on `income_continuing_ops` datapoints without breaking historical `analysis_runs` snapshots.

## EDGAR Provider Modes (`providers/edgar_manifest.py`)

| Mode | Network I/O | Determinism Guard |
| :--- | :--- | :--- |
| `collect` *(default)* | Fetches on cache miss or corrupt payload (`>= 0.15s` CDN / `>= 0.45s` `browse-edgar`) | Atomic writes + `edgar_manifest.json` SHA-256 checksums |
| `offline` | Strict zero network (`OfflineCacheMissError` on miss) | Verifies checksums against local disk bundle |
| `replay` | Strict zero network & zero cache I/O | Replays directly from a frozen `review_packet` (`ReplayMarketDataProvider`) |

## Git Hooks & English-Only Policy

Enable tracked hooks once per clone (`git config --local core.hooksPath .githooks`):
- `.githooks/pre-commit`: Blocks Vietnamese characters across Markdown files and staged code/template/CSS/JS diffs (only negative FX validation test fixtures carrying `# i18n-currency-fixture` are exempted per `AGENTS.md`).
- `.githooks/commit-msg`: Blocks Vietnamese characters in commit messages.

## Troubleshooting Matrix

| Symptom | Likely Cause | Resolution |
| :--- | :--- | :--- |
| `LocalPolicyError: Private case data requires a PostgreSQL server on this machine.` | `DATABASE_URL` points outside `localhost` / `127.0.0.1` / `::1` | Point `DATABASE_URL` and `LANGGRAPH_CHECKPOINTER_URI` to local PostgreSQL |
| `409 Conflict` with `latest_version` on profile save | Stale `base_version` submitted from another tab | Reload latest profile version and re-apply changes |
| `409 Conflict` on `/api/runs/<id>/messages` | Stale `prompt_id` after page refresh or concurrent advance | Fetch current run state (`GET /api/runs/<id>`) to align with pending HITL checkpoint |
| `FILING DATE` column displays `N/A` in comps table | Baseline DB seeded before `filed:YYYY-MM-DD` ingestion update | Re-run `seed_db --method-version cover-gaap-v3 --offline` to publish a fresh baseline batch |
| Legacy CLI user rejected on `/login/` | Pre-existing `public.users` row lacks verified web credentials | Activate via `AdminIdentityService` / admin console before web login |
| XBRL peer rejected (`UNRESOLVED_SCOPE` / `CONFLICTING_EVIDENCE`) | Gross-only interest without net/pure interest income parity, operating-lease-only balance sheet, or unpriced dual-class shares under `cover-gaap-v3` | Expected integrity gate; review `failed_peer_details` or run `compare_edgar_methods` |
