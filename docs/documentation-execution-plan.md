# Covenant documentation execution plan

Prepared against the working tree on 2026-12-08, including pending security and operations changes. Recheck the inventory on the branch that will ship. The primary reader is a SWE assessor or contributor asking how a design decision is implemented and tested.

## Coverage graph

Use this diagram as the writing checklist. Each box is one repository document. An arrow assigns the child document to a parent for coverage review. Keep this graph in the plan only. It describes neither runtime calls nor the presentation order of a demo.

```mermaid
flowchart TD
    root["README.md · revise"] --> index["docs/README.md · revise"]
    index --> product["docs/product.md · reconcile"]
    index --> arch["docs/architecture.md · revise"]
    index --> ref["docs/reference.md · reconcile"]
    index --> qa["docs/eval.md · verify"]
    index --> ops["docs/ops.md · verify"]
    index --> fin["docs/financial-data-integrity.md · verify"]
    index --> erd["docs/covenant-erd.mmd · verify"]
    index --> ai["ai/README.md · create"]
    index --> web["web/README.md · create"]
    ai --> app["ai/src/covenant_ai/app/README.md · create"]
    ai --> graph["ai/src/covenant_ai/graph/README.md · create"]
    ai --> providers["ai/src/covenant_ai/providers/README.md · create"]
```

## Findings to resolve first

| Priority | Observed mismatch | Evidence and required correction |
| --- | --- | --- |
| High | The last lifecycle step in `docs/product.md` groups Markdown, JSON and Excel with final release. A reader could hand an internal export to a client. | Trace `api_views.py` export and client-report handlers into `app/exports.py`, `app/client_reports.py` and `app/reviews.py`. Name the versioned client Markdown separately from the three internal formats. Verify with `web/deals/tests.py`. |
| High | The reference table assigns a single 404 to unrelated readers and suggests a case release admin could simultaneously hold an analyst membership. | `app/authz.py` distinguishes an unassigned admin from an unrelated analyst. `db/init.sql` enforces uniqueness on the case/user membership pair. Split account role, case assignment, release capability, review stage and actor separation. Check each endpoint before documenting its status code. |
| Medium | The reference omits the explicit run recovery route. The example environment says the workflow currently uses MemorySaver unless injected. | `web/covenant_web/urls.py` registers the recover endpoint. `app/runs.py` opens a PostgreSQL checkpointer. Document read-only inspection, explicit recovery and the separate test/in-memory path. Correct the comment in `.env.example` during execution. |
| Medium | Architecture names `ChatService` and describes admission to private processing mainly through a locality flag. | The class in `app/chat.py` is `AgentChatService`. Read `llm/client.py` and `tests/app/test_security_boundaries.py` before describing approved transports, callback suppression and the synthetic benchmark exception. Distinguish local inference from public market-data collection. |
| Delivery | Root links to the documentation near the top but ends with verification instructions. Folder READMEs are currently ignored. | Add a final **Documentation** section to the root. Add exact Git ignore exceptions for the five new README paths in the graph. Verify a normal checkout will contain every linked file. |

These are documentation and delivery findings from source inspection. Record any newly discovered behavior defect separately with evidence, affected entry point and a reproducing test when available. Escalate an ambiguous product rule before changing code or promising behavior in prose.

## Writing assignments

| Document owner | What the reader should understand | Source and proof to inspect |
| --- | --- | --- |
| Root README and docs index | Root explains the project, quickstart and design choices. End with a short Documentation section linking the index and engineering entry points. The index maps questions to canonical pages, including module READMEs. | Follow the paths from a fresh checkout. Check which market fixtures are local prerequisites before claiming the offline quickstart works on a new machine. |
| Product and architecture | Product owns actors, scope and outcomes. Architecture owns one cross-module trace from case creation to approved bytes, the trust boundaries and persistence ownership. Replace long file inventories with links to module owners. | `web/deals/api_views.py`, `app/runs.py`, `app/reviews.py`, `graph/checkpointer.py`, `db/init.sql`, Django migrations and `tests/app/test_application_layer.py` under `ai/`. |
| AI package README | Explain CLI and web entry points into shared services. Assign `domain/` to pure models, validation and arithmetic, `tools/` to envelopes and adapters, `llm/` and `prompts/` to local extraction and commentary, `eval/` to synthetic probes and `scripts/` to maintenance. Link the three detailed package pages and the integrity standard. | Start at `ai/pyproject.toml`, `cli.py`, `tools/envelope.py`, `llm/client.py`, `eval/probe_runner.py`. Use the corresponding domain, tools, LLM and eval test directories. |
| Application README | Show who owns a profile version, a run command, a frozen packet and a client revision. Walk one stale approval through authorization, transaction and resulting state. Cover chat idempotency, internal export, client delivery and audit visibility. | `cases.py`, `chat.py`, `runs.py`, `authz.py`, `reviews.py`, `client_reports.py`, `exports.py`, `admin.py`, `telemetry.py`. Trace the test for revocation during release in `test_security_milestone2.py`. |
| Graph README | Trace an analyst closing the browser at peer selection. Explain the thread ID, persisted state, pending question, reply and resume. Identify retry and terminal paths. Cover all of `nodes/` here. | `workflow.py`, `state.py`, `checkpointer.py`, `nodes/intake.py`, `nodes/peers.py`, `tests/graph/test_case_recovery.py`. Count unique registered node names across conditional branches. |
| Providers README | Follow one public datapoint from acquisition to frozen source ID. State which layer fetches, selects facts, constructs datapoints and persists snapshots. Explain collect/offline/replay, an empty seeded industry and a failed peer. | `edgar_client.py`, `price_store.py`, `xbrl_reader.py`, `datapoint_builder.py`, `postgres.py`, `postgres_repo.py`, provider tests for component and manifest behavior. Link FIN rules for formulas. |
| Web README | Explain Django settings and middleware, HTML views, JSON handlers, templates and ES modules. Trace a button from `report-canvas.js` to a server decision. Show where identity, CSRF, permissions and failure feedback are enforced. Include management commands, migrations, CSS tokens and responsive test coverage. | `web/covenant_web/`, `web/deals/`, especially `auth_service.py`, `static/deals/modules/`, `tests.py` and `test_browser_e2e.py`. |
| Reference | Own exact API methods, required fields, permitted actors, state transitions, CLI flags and environment names. Include recovery, client-preview binding and legacy behavior. | Compare the route table with urlpatterns, handler decorators and permission checks. Distinguish denial for membership from a stale revision conflict. |
| Integrity standard and ERD | Keep the existing financial contract authoritative. Reconcile the ERD against keys, foreign keys and uniqueness constraints for membership, snapshots, approvals and client revisions. Record which tables belong to Django, Covenant and the checkpointer. | `db/init.sql`, `providers/db_schema.py`, `web/deals/migrations/`, domain and provider contract tests. Label any intentionally omitted physical tables in the ERD scope. |
| Operations and evaluation | Ops owns Compose, `ops/`, lock files, Git hooks, signing keys and restore procedures. Eval owns the test matrix across `ai/tests/` and web tests. Distinguish dated measured results from commands a contributor can repeat. | Compare commands with actual scripts and prerequisites. Cover private-data handling, scan exit codes and the limits of a synthetic restore. Link to evidence from module pages. |

## Execution sequence and acceptance

1. **Inventory and triage.** Run `git ls-files`, `git status --short` and `rg --files --hidden -g '*.md' -g '!.git' -g '!.venv'` from the root. Distinguish tracked pages, pending deliverables and ignored planning notes. Record each mismatch above as confirmed, corrected or awaiting a named decision. Do not treat a historical plan as evidence that a feature shipped.
2. **Resolve shared contracts.** Correct the product, architecture and reference claims first. Compare the ERD to both initial schema and incremental schema setup. Verify the FIN contract against its tests. Deliver one canonical location for each contract before writing module summaries.
3. **Write the five folder READMEs.** For each page, answer one concrete contributor question. Include the entry point, one design decision and its reason, an actual success or failure trace, an extension point and a test that would catch a regression. Use file-relative links. Link to upstream contracts instead of copying role matrices or formulas. Cover small folders through their assigned parent in the table.
4. **Wire navigation.** Update the index and root last. Permit exactly the planned README paths in `.gitignore`. Check them with `git check-ignore -v -- <path>` and `git status --short --untracked-files=all`. Confirm local-only notes, caches, credentials and data snapshots are outside the public documentation tree.
5. **Verify and hand back.** Walk every relative link and heading anchor from the root and module pages. Compare named symbols with source. In an isolated test environment, run the named tests behind any disputed behavior, record results and explicitly mark unexecuted checks. Run `git diff --check`. Keep examples synthetic and repository prose in English.

The executor is done when every graph node has a file and a recorded review outcome, every source area in the assignments table has an owner, and a new reader can find the answers to three questions from the root: where a paused run resumes, who can release which bytes, and how a missing peer fact reaches the report. Hand back changed paths, evidence checked, defects still open and any decisions needed. Keep this coverage diagram in the planning file.

## Execution record (2026-12-08)

| Coverage | Outcome |
| --- | --- |
| Root, documentation index, AI and web entry points | Added navigation by contributor question and identified the private checkout prerequisites for offline seeding. Five folder READMEs are visible to Git. |
| Application, graph and providers | Traced a stale approval, a pending peer question and the path from source to frozen snapshot. Verified packet replay reads the frozen datapoints. |
| Product, architecture and reference | Reconciled client delivery, role and assignment checks, queue scope, recovery, local transports and checkpoint ownership with handlers and services. |
| ERD and integrity standard | Compared release records with SQL schema setup. Added client revisions, approval bindings, event hashes and nullable relationships. Aligned FIN-08 wording with the FIN-02 trading-day rule. |
| Operations and evaluation | Verified the documented script locations, offline input requirements and distinction between dated image scans, synthetic drills and release gates. The prior scan and restore measurements were not repeated for this documentation change. |

On the isolated PostgreSQL test database, 48 tests passed across `test_integrity_contract.py`, `test_case_recovery.py`, `test_p3_modes_manifest_and_clock.py`, `test_p1_evidence_and_errors.py`, `test_p2_components.py`, `test_security_milestone2.py`, `test_application_layer.py` and `web/deals/tests.py`. Before Docker Desktop started, ten database-dependent checks timed out. The successful run includes those checks. The full regression suite and browser matrix were outside this documentation run.

**Open behavior discrepancy.** The archive/restore guard permits a case owner or assigned release admin. Its denial message names only the owner. Both the HTML action and service use that guard. The reference describes the implemented rule. Recommend aligning the message with the guard if the current access policy is intended. [Authorization guard](../ai/src/covenant_ai/app/authz.py)
