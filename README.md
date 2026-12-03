# Covenant

Covenant is a local workspace for preparing and reviewing private-company valuations. An analyst records the company's inputs, answers the agent's questions and submits a report. A reviewer checks the evidence. An assigned release administrator confirms the exact version that can go to the client.

[Docs](docs/README.md) | [Product](docs/product.md) | [Architecture](docs/architecture.md) | [Reference](docs/reference.md) | [Ops](docs/ops.md) | [Eval & QA](docs/eval.md) | [Integrity Spec](docs/financial-data-integrity.md) | [ERD](docs/covenant-erd.mmd)

## Design decisions

| Question | How Covenant handles it |
| --- | --- |
| What did the analyst actually enter? | Each save appends a profile version. Editing a description carries forward the original reported figures, adjustments and sources. Unknown debt or cash stays unknown. |
| Where does a conversation resume? | Each run has its own URL and saved checkpoint. The Agent section reopens the pending question. A completed run opens its frozen Report. |
| Who can deliver the result? | The server checks case membership, permissions, separation of duties and the packet digest. A warning requires acknowledgement on that version. |
| What belongs in the agent? | Python computes the financial results with decimal arithmetic. The workflow handles questions, explicit human choices and recorded evidence. Private case inputs are processed locally. |
| How does the interface work on a small screen? | Profile, Agent and Report share one case. Peer decisions sit beside their evidence when both fit. On narrow screens the same controls stack and a jump link leads to confirmation. |

### Walk through the demo

After setup, sign in as the demo analyst, create a case, save its **Profile** and select **Start run**. In **Agent**, confirm the industry and choose comparable companies. **Report** opens when the run completes. Submit it for review. For a new case, use the admin console to assign a reviewer and a release administrator. Each signs in separately and opens the same report from their queue. The final download includes the result, comparable companies and sources.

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

Prerequisites: **Python 3.12+**, **Docker**, **PowerShell** (plus local Chrome/Edge for Playwright browser tests).

```powershell
# 1. Enable repository Git hooks and configure local env secrets
git config --local core.hooksPath .githooks
Copy-Item .env.example .env
# Edit .env before proceeding: set strong values for POSTGRES_PASSWORD,
# DJANGO_SECRET_KEY (>= 16 chars), COVENANT_PACKET_SIGNING_KEY, and COVENANT_TEST_DATABASE_URL.

# 2. Start local PostgreSQL 16 (bound strictly to 127.0.0.1)
docker compose up -d postgres

# 3. Create venv and install AI package + pinned web requirements
cd ai
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m pip install -e .
python -m pip install -r ..\web\requirements.txt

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
| `DJANGO_SECRET_KEY` / `DJANGO_DEBUG` | Required Django signing key (`>= 16` chars, crashes if missing) and debug mode (`0` default) |

> **Confidentiality Warning:** Never enable a remote LLM client on live confidential M&A deal data without explicit compliance approval. Default runtime (`build_default_llm_client() -> None` + `require_local_client()`) transmits zero deal payloads externally.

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
| **Dependency Audit** | `pip-audit -r ai/requirements.txt -r web/requirements.txt` *(when `pip-audit` is installed)* |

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
