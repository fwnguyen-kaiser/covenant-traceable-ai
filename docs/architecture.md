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
| **Shared `covenant_ai.app` Layer** | The CLI and Django call shared case and run services. Web commands use `AgentChatService` and case-scoped authorization. Web-managed and legacy CLI releases have distinct approval paths. |
| **Migration Ownership Split** | `db/init.sql` + idempotent `db_schema.ensure_domain_schema()` own domain/audit tables; Django migrations manage only `auth_*`, `django_*`, sessions, and the custom `deals.release` permission. |
| **1:1 User Linking (`django_user_id`)** | Django `auth_user` links cleanly to `public.users(id UUID)` without breaking legacy `owner_id` / `actor_id` foreign keys; unverified legacy users remain blocked until explicit activation. |
| **Two Persistence Planes** | **LangGraph checkpoints** (`PostgresSaver` + `COVENANT_MSGPACK_ALLOWLIST`) track execution resumption; **frozen `review_packet` JSONB** (`SHA-256` + optional external `COVENANT_PACKET_SIGNING_KEY` HMAC-SHA256) + hash-chained **`report_review_events`** + **`run_commands`** record snapshot lineage and decision history. Checking a digest detects a content mismatch. Authenticating it against a privileged database writer requires a separately protected signing key. |
| **Local-First LLM Guard (`FIN-01`)** | `build_default_llm_client()` always returns `None`, keeping default execution offline. `require_local_client()` checks specific in-process implementations and their wrappers. Private workflow execution suppresses inherited external tracing. Remote evaluation has a separate synthetic-fixture gate. Public market-data collection may use SEC and price services. |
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
  pc -->|"below minimum or flagged insufficient"| insuf["insufficient_peers"]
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

## From case creation to client bytes

The [web workspace](../web/README.md) resolves the session actor. [Application services](../ai/src/covenant_ai/app/README.md) create the case, version the profile and start a run on that version. The [graph](../ai/src/covenant_ai/graph/README.md) can pause on a question and resume its thread. The [providers](../ai/src/covenant_ai/providers/README.md) supply evidence. The repository freezes run-scoped datapoints and an internal packet at completion. Submission creates or binds a client revision. Review and release decisions name both the packet and the document. Download verifies the stored Markdown against the approval.

The [ERD](covenant-erd.mmd) covers the domain records involved in this path. Django owns session and authentication tables. The checkpointer manages its own execution tables. The Django permission codename is `deals.release`. The domain service checks the account capability `report.release` together with the case assignment.

### Workspace design conventions

Use the semantic colors, type and spacing in [tokens.css](../web/deals/static/deals/styles/tokens.css). Light is the initial theme. A saved dark preference applies across the workspace. The report sheet stays light. Financial tables use tabular figures, column alignment and explicit units. Compact summaries offer exact figures in the report details.

Use the width available to the content to decide when a comparison can split into two panes. The workspace caps at 80 rem and comparisons split at 69 rem. Below that point the current question, evidence and confirmation follow in reading order. Use native controls for checkboxes, expandable evidence and confirmation dialogs. Keep the company, run and version visible wherever a user makes a release decision.
