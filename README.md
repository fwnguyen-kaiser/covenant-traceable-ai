# Covenant

**A local workspace for preparing, reviewing and releasing private-company valuations.**

![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)
![Django](https://img.shields.io/badge/Django-145A42?logo=django&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-345964)
![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-41658A?logo=postgresql&logoColor=white)
![Docker Compose](https://img.shields.io/badge/Docker-Compose-176AA6?logo=docker&logoColor=white)

An analyst can close the browser halfway through peer selection and return to the same question. Each run keeps the profile version and evidence behind its figures. When the report is ready, a reviewer checks the client preview and a separate release administrator approves those exact Markdown bytes for delivery.

[Walk through the demo](#walk-through-the-demo) · [Explore the architecture](docs/architecture.md) · [Run locally](#setup) · [Browse the docs](docs/README.md)

## Design decisions

| Question | How Covenant handles it |
| --- | --- |
| What did the analyst actually enter? | Each save appends a profile version. Editing a description carries forward the original reported figures, adjustments and sources. Unknown debt or cash stays unknown. |
| Where does a conversation resume? | Each run has its own URL and saved checkpoint. The Agent section reopens the pending question. A completed run opens its frozen Report. |
| Who can deliver the result? | Review and release bind three things together. The server checks the frozen case digest, the client revision and the hash of the exact Markdown shown in the preview. It checks live permissions and separation of duties again before delivery. |
| What belongs in the agent? | Python computes the financial results with decimal arithmetic. The workflow handles questions, explicit human choices and recorded evidence. Private case inputs are processed locally. |
| How does the interface work on a small screen? | Profile, Agent and Report share one case. Peer decisions sit beside their evidence when both fit. On narrow screens the same controls stack and a jump link leads to confirmation. |

### Walk through the demo

After setup, sign in as the demo analyst, create a case, save its **Profile** and select **Start run**. In **Agent**, confirm the industry and choose comparable companies. **Report** opens when the run completes. Submit it for review. For a new case, use the admin console to assign a reviewer and a release administrator. Each signs in separately and opens the same report from their queue. The final download includes the result, comparable companies and sources.

The **client download** is a separate Markdown file. The analyst explains any unfamiliar warning and its impact before submission. The reviewer checks that explanation against the internal evidence. A release administrator acknowledges warnings on the reviewed version. The internal Markdown, JSON and Excel exports can contain private notes.

If the preview fails to load or its contents change, approval pauses. Older reports remain in the history. Delivering one under the current renderer requires a new submission, review and release from the same frozen inputs.

## Repository map

```text
projectCovenant/
├── ai/                  # `covenant-ai` package: domain math, LangGraph nodes, LLM prompts, EDGAR/Postgres, CLI, eval
├── web/                 # Django pages, session authentication and same-origin JSON API
├── db/init.sql          # Core domain & audit schema owner (paired with db_schema.py)
├── docs/                # Product, architecture, reference, ops, eval, financial integrity spec, and ERD
├── .githooks/           # English-only pre-commit & commit-msg hooks
└── docker-compose.yml   # Local PostgreSQL 16 (pgvector), Adminer, optional Redis
```

## Setup

The offline seed in step 4 needs populated local EDGAR filings and historical price rows. The filing cache and working price CSV are excluded from Git. Restore the project's market-data inputs or collect public data before seeding a fresh checkout. The [example CSV](ai/market_price_snapshots.example.csv) shows the required columns.

Prerequisites: **Python 3.12+**, **Docker**, **PowerShell** (plus local Chrome/Edge for Playwright browser tests).

```powershell
# 1. Enable repository Git hooks and configure local env secrets
git config --local core.hooksPath .githooks
if (!(Test-Path .env)) { Copy-Item .env.example .env }
# Set POSTGRES_PASSWORD and COVENANT_TEST_DATABASE_URL before proceeding.
# On a fresh install only, remove the two placeholder signing key lines.
# Keep existing keys and their private backups.

# 2. Start local PostgreSQL 16 (bound strictly to 127.0.0.1)
docker compose up -d postgres

# 3. Install the Windows x64 CPython 3.12 demo from the verified lock
cd ai
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --require-hashes --only-binary=:all: -r requirements-win-py312.lock
python -m pip install --no-deps --no-build-isolation -e .
python -m pip check
python ..\web\manage.py generate_local_secrets --write-env
# Enable packet signing separately on a fresh install and back up the key.
python ..\web\manage.py generate_local_secrets --write-env --packet-key

# 4. Initialize schema and seed EDGAR peer baseline offline from .edgar_cache
python -c "from covenant_ai.providers.db_schema import ensure_domain_schema; ensure_domain_schema()"
python -m covenant_ai.scripts.seed_db --method-version cover-gaap-v3 --offline
cd ..

# 5. Apply Django auth/session migrations, seed local demo users/cases (requires DJANGO_DEBUG=1 or --force), and launch UI
.\ai\.venv\Scripts\python.exe web\manage.py migrate
$env:DJANGO_DEBUG = "1"
.\ai\.venv\Scripts\python.exe web\manage.py seed_demo
.\ai\.venv\Scripts\python.exe web\manage.py runserver 127.0.0.1:8000
```

> **Demo Accounts (`seed_demo`):** Only provisioned on `localhost` when `DJANGO_DEBUG=1` (or `--force`). Accounts: `analyst.alice@covenant.local`, `analyst.bob@covenant.local`, `reviewer.carol@covenant.local`, `admin.dave@covenant.local` (`report.release`). Passwords come from `COVENANT_DEMO_PASSWORD`, `--password`, or an ephemeral random password printed once locally at seed time.

## Env

Full variable catalog: [`.env.example`](.env.example), [`docs/reference.md`](docs/reference.md).

| Variable | Purpose |
| :--- | :--- |
| `DATABASE_URL` | Localhost PostgreSQL connection string (`covenant_ai`) |
| `COVENANT_TEST_DATABASE_URL` | Isolated `*_test` PostgreSQL URI (dedicated test role recommended) |
| `LANGGRAPH_CHECKPOINTER_URI` | PostgresSaver checkpoint store URI (localhost) |
| `SEC_USER_AGENT` | SEC EDGAR Fair Access `User-Agent` (`Name email@domain`) |
| `EDGAR_CACHE_DIR` | Override disk cache directory (default `ai/src/covenant_ai/.edgar_cache`) |
| `COVENANT_PACKET_SIGNING_KEY` | External HMAC-SHA256 key for tamper-evident packets and review event chains |
| `GEMINI_API_KEY` | Optional Google GenAI key (**OFF by default**; `require_local_client()` blocks remote LLMs) |
| `COVENANT_FAST_MODEL` / `COVENANT_WRITER_MODEL` | Optional 2-tier model overrides (`COVENANT_LLM_MODEL` forces one) |
| `DJANGO_SECRET_KEY` / `DJANGO_DEBUG` | Required Django key (32 characters minimum, 64 generated locally) and debug mode (`0` default) |

Private case workflows process deal inputs locally. The optional remote model integration is scoped to the synthetic evaluation harness.

## Commands

| Task | Command |
| :--- | :--- |
| **Start Web UI** | `.\ai\.venv\Scripts\python.exe web\manage.py runserver 127.0.0.1:8000` |
| **Seed Baseline (Offline)** | `.\.venv\Scripts\python.exe -m covenant_ai.scripts.seed_db --method-version cover-gaap-v3 --offline` *(from `ai/`)* |
| **Compare v2 vs v3** | `.\.venv\Scripts\python.exe -m covenant_ai.scripts.compare_edgar_methods --cache src/covenant_ai/.edgar_cache --prices market_price_snapshots.csv --catalog src/covenant_ai/peer_verification.json --output comparison.json` *(from `ai/`)* |
| **Run CLI Valuation** | `covenant --input intake.json --thread-id demo-1 --pause-after-intake` |
| **AI Full Test Suite** | `.\.venv\Scripts\python.exe -m pytest -q` *(from `ai/`)* |
| **Web + Browser E2E** | `.\ai\.venv\Scripts\python.exe -m pytest -v web/deals/tests.py web/deals/test_browser_e2e.py` |
| **Offline Eval Probes** | `.\.venv\Scripts\python.exe -m pytest -v tests/eval/test_eval_harness.py` *(from `ai/`)* |
| **Dependency Audit** | `pip-audit --disable-pip --require-hashes -r ai/requirements-win-py312.lock` with pip-audit installed separately |
| **Image scan / restore drill** | `python ops/scan_images.py --all-profiles` and `python ops/restore_drill.py` from the root with Docker running and the project environment active |

## Local Postgres & Verification

Tests enforce a dedicated `*_test` database (`assert_test_db_url`) and refuse to run against non-test databases (`covenant_ai`):

```powershell
$env:COVENANT_TEST_DATABASE_URL = "postgresql://covenant_test_user:<your-test-db-password>@127.0.0.1:5432/covenant_ai_test"
$env:DATABASE_URL = $env:COVENANT_TEST_DATABASE_URL
$env:LANGGRAPH_CHECKPOINTER_URI = $env:COVENANT_TEST_DATABASE_URL

Push-Location ai; .\.venv\Scripts\python.exe -m pytest -q; Pop-Location
.\ai\.venv\Scripts\python.exe -m pytest -v web/deals/tests.py web/deals/test_browser_e2e.py
```

See [docs/ops.md](docs/ops.md) for Docker volume initialization, baseline method rollback (`cover-gaap-v2`), and incident checks. See [docs/architecture.md](docs/architecture.md) for the modular AI pipeline, two persistence planes, and frontend module map.

## Documentation

Start with the [documentation index](docs/README.md). For implementation work, use the [AI package guide](ai/README.md) or the [Django workspace guide](web/README.md).
