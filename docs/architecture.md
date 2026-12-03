# Architecture

> The Django workspace and CLI share the same application services, durable LangGraph workflow and financial domain. PostgreSQL stores the data used by each run and the packet reviewed for release.

[Product](./product.md) | [Reference](./reference.md) | [Ops](./ops.md) | [Eval & QA](./eval.md) | [Integrity Spec](./financial-data-integrity.md) | [ERD](./covenant-erd.mmd)

**Goals:** `Decimal`-only financial math isolated from I/O; CLI and Web parity over one service layer; crash-safe HITL resume; SHA-256 frozen audit artifacts; local-only processing of private deal inputs.  
**Non-goals:** Microservices split across `ai/` and `web/`; LLM-computed multiples; silent metric fabrication.

## System Layers

```mermaid
flowchart TB
  UI["Case workspace (Django templates and ES modules)"] --> API["Django Views & JSON API (web/deals/ui_views.py, api_views.py)"]
  CLI["Terminal Adapter (covenant_ai.cli)"] --> APP["Shared Application Layer (covenant_ai.app)"]
  API --> APP
  APP --> GRAPH["LangGraph 13-Node StateGraph (covenant_ai.graph)"]
  APP --> REPO["PostgresCaseRepository + Exports"]
  GRAPH --> DOMAIN["Pure Decimal Domain (covenant_ai.domain)"]
  GRAPH --> PROVIDERS["Postgres / EDGAR Providers (covenant_ai.providers)"]
  GRAPH --> LLM["Constrained Local LLM & FactPack (covenant_ai.llm)"]
  PROVIDERS --> PG[("PostgreSQL 16 + PostgresSaver")]
  REPO --> PG
```

## Key Architectural Decisions

| Decision | Rationale |
| :--- | :--- |
| **Shared `covenant_ai.app` Layer** | Terminal CLI and Django endpoints share `CaseService`, `ValuationRunnerService`, `ChatService`, `ReviewService`, `AdminIdentityService`, `exports.py`, and `authz.py` behind PostgreSQL advisory locks (`thread_lock`). |
| **Migration Ownership Split** | `db/init.sql` + idempotent `db_schema.ensure_domain_schema()` own domain/audit tables; Django migrations manage only `auth_*`, `django_*`, sessions, and the custom `deals.release` permission. |
| **1:1 User Linking (`django_user_id`)** | Django `auth_user` links cleanly to `public.users(id UUID)` without breaking legacy `owner_id` / `actor_id` foreign keys; unverified legacy users remain blocked until explicit activation. |
| **Two Persistence Planes** | **LangGraph checkpoints** (`PostgresSaver` + `COVENANT_MSGPACK_ALLOWLIST`) track execution resumption; **frozen `review_packet` JSONB** (`SHA-256` + optional external `COVENANT_PACKET_SIGNING_KEY` HMAC-SHA256) + hash-chained **`report_review_events`** + **`run_commands`** preserve immutable snapshot provenance (`origin_id`). Note: plain SHA-256 without an external signing key cannot detect tampering by a privileged DB writer. |
| **Local-First LLM Guard (`FIN-01`)** | `build_default_llm_client()` always returns `None`, keeping default execution offline. `require_local_client()` enforces `local_only=True` (`LocalShowcaseLLMClient` / `FakeLLMClient`) and rejects remote clients such as `GeminiClient` (`local_only=False`) so confidential M&A deal inputs are never transmitted externally by default. |
| **Same-origin case workspace** | Django renders the case, run and available actions. ES modules handle the pending question and frozen report using the same services as the API. The URL identifies the run across refresh and browser history. |

## LangGraph Workflow (`graph/workflow.py`)

`CaseGraph` guards existing thread checkpoints and compiles **13 nodes** across five focused subpackage modules under `ai/src/covenant_ai/graph/nodes/`:

```mermaid
flowchart TD
  S(["START"]) --> intake["intake (nodes/intake.py)"]
  intake -->|"clarify"| clarify["intake_clarify (HITL)"]
  clarify --> intake
  intake -->|"valid profile"| confirm["confirm_industry (HITL)"]
  confirm --> pc["peer_candidates (nodes/peers.py)"]
  pc -->|">= min pool"| pr["peer_rank (R&P scorer)"]
  pc -->|"empty"| insuf["insufficient_peers"]
  pr --> preview["peer_review (HITL)"]
  preview --> fetch["fetch_data (EDGAR/PG)"]
  fetch --> compute["compute (bridge.py)"]
  compute --> qc["quality_check (MIN_PEERS=3)"]
  qc -->|"retry < cap"| pr
  qc -->|"failed"| insuf
  qc -->|"ok"| val["valuation (nodes/valuation.py)"]
  val --> explain["explain (nodes/explain.py + report_format.py)"]
  explain --> audit["self_audit (audit_agent.py)"]
  audit -->|"retry rewrite"| explain
  audit -->|"pass / warn / fallback"| E(["END"])
  insuf --> E
```

## Restructured Module Map

### `ai/src/covenant_ai/`

| Package | Modules & Responsibility |
| :--- | :--- |
| **`domain/`** | `models.py`, `amounts.py`, `bridge.py` (GAAP EBIT/EBITDA + filing date), `business_profile.py`, `evidence.py`, `industry.py`, `intake.py`, `intake_questions.py`, `metrics.py`, `screening.py`, `selector.py`, `valuation.py` (Tukey outliers, sensitivity, comparability, extensible bridge), `errors.py`. |
| **`graph/`** | `workflow.py`, `state.py`, `checkpointer.py`, `nodes/__init__.py`, `nodes/intake.py`, `nodes/peers.py`, `nodes/valuation.py`, `nodes/report_format.py`, `nodes/explain.py`. |
| **`llm/`** | `client.py` (`LLMConfig`, `LLMWorkload`, `LLMInterceptor`, error taxonomy), `gemini.py`, `local_demo.py`, `fake.py`, `fact_pack.py`, `schemas.py`, `intake_agent.py`, `narrative_agent.py`, `audit_agent.py`, and `prompts/{shared,intake,explain,audit}.py`. |
| **`providers/`** | `edgar_client.py` (HTTP + `.edgar_cache` + rate limits), `xbrl_reader.py`, `price_store.py`, `datapoint_builder.py`, `edgar.py` (`EdgarMarketDataProvider`), `edgar_manifest.py` (`collect`/`offline`/`replay`), `edgar_tags.py`, `edgar_errors.py`, `market_calendar.py`, `postgres.py`, `postgres_repo.py`, `db_schema.py`, `reviewer.py`, `fake.py`. |
| **`app/`** | `authz.py`, `cases.py`, `runs.py`, `chat.py` (trace steps + idempotent prompt handling), `reviews.py`, `exports.py` (`md`/`json`/`xlsx`), `admin.py`, `errors.py`. |
| **`eval/` & `scripts/`** | `eval/probe_runner.py`, `eval/report.py`, `eval/cases/*.json`; scripts `seed_db.py`, `compare_edgar_methods.py`, `discover_peers.py`, `verify_peer_pool.py`, `curate_peers.py`. |

### `web/deals/`

| Layer | Files |
| :--- | :--- |
| **Views & Auth** | `ui_views.py` (Django SSR pages), `api_views.py` (REST handlers), `auth_service.py` (RBAC actor resolution + activation), `management/commands/seed_demo.py`. |
| **Templates** | `templates/deals/{base,login,case_list,case_detail,review_queue,admin_console}.html`. |
| **Workspace styles** | `static/deals/styles/{tokens,layout,components}.css` + `static/deals/app.css`. |
| **Vanilla ES Modules** | `static/deals/app.js` + `static/deals/modules/{api,theme,markdown,charts,chat-studio,report-canvas}.js`. |

### Workspace design conventions

Use the semantic colors, type and spacing in [tokens.css](../web/deals/static/deals/styles/tokens.css). Light is the initial theme. A saved dark preference applies across the workspace. The report sheet stays light. Financial tables use tabular figures, column alignment and explicit units. Compact summaries offer exact figures in the report details.

Use the width available to the content to decide when a comparison can split into two panes. The workspace caps at 80 rem and comparisons split at 69 rem. Below that point the current question, evidence and confirmation follow in reading order. Use native controls for checkboxes, expandable evidence and confirmation dialogs. Keep the company, run and version visible wherever a user makes a release decision.
