# Reference

> Exact web routes, CLI arguments, operational scripts, and environment variables verified against source code.

[Product](./product.md) | [Architecture](./architecture.md) | [Ops](./ops.md) | [Eval & QA](./eval.md)

## Web & REST API Routes (`web/covenant_web/urls.py`)

### UI & Health Routes

| Method | Path | Handler |
| :--- | :--- | :--- |
| `GET` | `/healthz/` | Liveness JSON `{"ok": true}` |
| `GET/POST` | `/login/` | Display login form or authenticate |
| `POST` | `/logout/` | End the session |
| Various | `/django-admin/` | Django administration site |
| `GET` | `/` | Deal Cases list (`case_list_view`) |
| `GET` | `/cases/<uuid:case_id>/` | Valuation Studio (`case_detail_view`) |
| `GET` | `/reviews/` | Review & Release Queue (`review_queue_view`) |
| `GET` | `/admin-console/` | User & Case Membership Admin (`admin_console_view`) |

### JSON API (`/api/...`)

| Group | Method & Route | Purpose |
| :--- | :--- | :--- |
| **Session** | `POST /api/login`, `POST /api/logout`, `GET /api/me` | Authenticate, revoke session, fetch actor permissions |
| **Browser policy** | `POST /api/csp-report` | Accept browser CSP reports |
| **Cases** | `GET/POST /api/cases`, `GET/PATCH/DELETE /api/cases/<case_id>` | List, create (`web_managed`), update, or draft-delete (`204`/`409`) |
| **Case Status** | `POST /api/cases/<case_id>/archive`, `POST /api/cases/<case_id>/restore` | Soft-archive or restore active case status |
| **Profiles** | `GET/POST /api/cases/<case_id>/profiles`, `GET /api/cases/<case_id>/profiles/<version>` | Versioned profiles with optimistic `base_version` (`409` on stale) |
| **Runs & Chat** | `GET/POST /api/cases/<case_id>/runs`, `GET /api/runs/<run_id>` | Start/list runs and inspect frozen or active run detail |
| **Recovery** | `POST /api/runs/<run_id>/recover` | Explicit recovery command. Reading run detail does not advance it. |
| **Messages** | `GET/POST /api/runs/<run_id>/messages` | Idempotent HITL replies (`client_message_id` + `prompt_id` deduplication) |
| **Queues** | `GET /api/reviews/queue`, `GET /api/releases/queue` | Assigned completed runs with a packet for reviewers. Eligible releasers see reviewed and released runs. |
| **Lifecycle** | `POST /api/runs/<run_id>/submit`, `request-changes`, `review`, `release` | Review and release send `digest`, `client_version` and `client_content_hash` from the preview's `packet_digest`, `client_version` and `content_hash`, respectively. WARN also requires explicit acknowledgement at release. |
| **Client artifact** | `GET /api/runs/<run_id>/client-preview`, `POST .../client-review`, `GET .../client-report?version=N` | Read the preview, approve a successor to a legacy release or download approved Markdown as an assigned releaser. The preview names the two hashes `packet_digest` and `content_hash`. |
| **Reports** | `GET /api/runs/<run_id>/report`, `GET /api/runs/<run_id>/exports/<md\|json\|xlsx>` | View frozen packet and download Markdown, JSON, or 3-sheet XLSX |
| **Admin** | `GET/POST /api/admin/users`, `PATCH/POST /api/admin/users/<user_id>` | Provision users, lock/unlock, activate legacy identities |
| **Release Priv.** | `POST /api/admin/users/<user_id>/release-permission` | Explicitly grant or revoke `report.release` with audit logging |
| **Assignments** | `GET /api/admin/cases`, `POST /api/admin/cases/<case_id>/members`, `DELETE/POST .../members/<user_id>` | Assign/revoke case `analyst`, `reviewer`, or `release_admin` roles |
| **Audit** | `GET /api/admin/audit-logs` | Inspect governance audit events |

## Role & Authorization Summary (`covenant_ai.app.authz`)

Account roles govern account-wide actions. An active, verified analyst can create a case. A global admin manages accounts and assignments. Each user has at most one assignment per case.

| Action | Required authority or state |
| --- | --- |
| Read case content, frozen packet and internal exports | Case owner or assigned member, with a frozen packet for report access. Unassigned admins requesting deal content receive 403. Unrelated analysts and reviewers receive 404. |
| Edit profile, run analysis, reply or submit | Case analyst or owner without a read-only membership. Case and run lifecycle checks also apply. |
| Archive or restore | Owner or assigned release admin. An active run blocks archiving. Permanent draft deletion is owner-only and subject to service checks. |
| Review or request changes | Assigned reviewer, distinct from the case owner and subject to submitter separation. A change request needs a comment. Approval binds to the preview. |
| Release | Case release admin with the live account capability `report.release`. The owner, submitter and reviewer are excluded from releasing their own work. Requires the reviewed revision and acknowledgement for a warning verdict. |
| Download client Markdown | Authorized releaser and a released revision whose content, approval and decision history verify. |

An assigned actor invoking a forbidden action receives 403. A changed revision or incompatible stage can return 409 even for the correct actor. Refresh the preview and inspect it before confirming again. A legacy CLI packet approval by Windows SID does not authorize a web-managed release.

## CLI Reference (`covenant` / `covenant_ai.cli`)

| Flag | Purpose |
| :--- | :--- |
| `--input <path>` | JSON file of structured company intake fields |
| `--prompt <text>` | Natural-language USD company description |
| `--explain-mode <llm_hybrid\|deterministic>` | Override narrative generation mode |
| `--resume <THREAD_ID>` | Resume paused workflow from `PostgresSaver` |
| `--thread-id <id>` | Assign explicit thread ID to a new CLI run |
| `--db-url <uri>` | Override localhost PostgreSQL connection string (`LocalPolicyError` on remote) |
| `--auto-approve` | Auto-confirm proposed industry and candidate peers |
| `--pause-after-intake` | Persist checkpoint after intake and exit at first HITL gate |
| `--export-md <path>`, `--export-json <path>` | Write Markdown explanation or frozen packet JSON |
| `--review-report <THREAD_ID>` | Inspect frozen packet and digest for a `legacy_cli` run |
| `--approve-digest <SHA256>` | Sign off frozen CLI report as enrolled Windows reviewer |

## Management Scripts

| Script (`ai/src/covenant_ai/scripts/` & Django) | Purpose |
| :--- | :--- |
| `python -m covenant_ai.scripts.seed_db` | Populate `peer_companies` & `financial_datapoints`; supports `--db-url`, `--method-version`, `--offline` |
| `python -m covenant_ai.scripts.compare_edgar_methods` | Run `cover-gaap-v2` vs `cover-gaap-v3` side-by-side over local `.edgar_cache/` |
| `python -m covenant_ai.scripts.discover_peers` | Screen candidate SEC peers and update snapshots (`--dry-run` supported) |
| `python -m covenant_ai.scripts.verify_peer_pool` | Verify SEC SIC/exchange/filing eligibility of candidate tickers |
| `python -m covenant_ai.scripts.curate_peers` | Curate and enrich `peer_verification.json` metadata |
| `python web/manage.py seed_demo` | Create the 4 demo accounts and 2 isolated demo cases (requires `DJANGO_DEBUG=1` or `--force`, localhost DB only; password from `--password`, `COVENANT_DEMO_PASSWORD`, or ephemeral generated string) |

## Environment Variables

Defaults live in [`.env.example`](../.env.example). Variables checked across `db_schema.py`, `llm/client.py`, `providers/edgar*.py`, `postgres_repo.py`, and `covenant_web/settings.py`:

| Variable | Default / Location | Purpose |
| :--- | :--- | :--- |
| `DATABASE_URL` | `postgresql://covenant_user@127.0.0.1:5432/covenant_ai` *(set creds in `.env`)* | Primary PostgreSQL URI (must resolve to localhost) |
| `COVENANT_TEST_DATABASE_URL` | `postgresql://covenant_test_user@127.0.0.1:5432/covenant_ai_test` | Isolated `*_test` PostgreSQL URI enforced by `assert_test_db_url()` |
| `LANGGRAPH_CHECKPOINTER_URI` | Matches local Postgres URI | `PostgresSaver` checkpoint database URI |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_PORT` | `covenant_ai`, `covenant_user`, *(required in `.env`)*, `5432` | Docker Compose PostgreSQL bootstrap env |
| `REDIS_PASSWORD` | *(required when `post-mvp` profile enabled)* | Redis `requirepass` secret for Docker Compose |
| `COVENANT_PACKET_SIGNING_KEY` | Unset (optional) | External HMAC-SHA256 signing key for tamper-evident review packets and chains |
| `SEC_USER_AGENT` | `YourName your-email@example.com` | Required by SEC Fair Access policy |
| `EDGAR_CACHE_DIR` | `ai/src/covenant_ai/.edgar_cache` | Override EDGAR payload disk cache directory |
| `COVENANT_DATA_DIR` | Package root | Override writable data directory fallback for EDGAR cache/manifests |
| `MARKET_PRICE_SNAPSHOT_CSV` | `ai/market_price_snapshots.csv` | Override historical closing-price CSV path |
| `GEMINI_API_KEY` | Unset (OFF by default) | Optional credential for the gated synthetic live probe. Private case workflows admit approved local clients only. |
| `COVENANT_FAST_MODEL` | `gemini-2.5-flash` | Model tier for `FAST_INTERACTIVE` tasks (`intake`, `self_audit`) |
| `COVENANT_WRITER_MODEL` | Falls back to `COVENANT_FAST_MODEL` | Model tier for `WRITER_LONGFORM` commentary (`explain_narrative`) |
| `COVENANT_LLM_MODEL` | Unset | Forces a single model ID across both workloads |
| `DJANGO_SECRET_KEY`, `DJANGO_DEBUG` | *(required)* / `0` (`False`) | Django requires at least 32 characters locally. The setup command creates a random 64-character key and preserves existing values. |

See [public HTTPS and key setup](ops.md#public-https-and-key-setup) for `COVENANT_PUBLIC_TLS`, `COVENANT_PUBLIC_HOST` and deployment checks.
