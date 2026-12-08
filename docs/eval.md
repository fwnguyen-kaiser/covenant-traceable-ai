# Evaluation Harness & Test Verification

> Deterministic offline AI probe suite (`covenant_ai.eval`), comprehensive Python/Django test matrix, and pre-release QA gates.

[Product](./product.md) | [Architecture](./architecture.md) | [Reference](./reference.md) | [Ops](./ops.md) | [Integrity Spec](./financial-data-integrity.md)

## Offline AI Evaluation Harness (`ai/src/covenant_ai/eval/`)

Modeled as a zero-network regression probe over the compiled LangGraph workflow using `FakeProvider`, `FakeLLMClient`, and opt-in `LocalShowcaseLLMClient`:

| Component | Purpose |
| :--- | :--- |
| `probe_runner.py` | Loads JSON scenarios (`EvalCaseSpec`), executes full HITL runs (`intake -> clarify -> confirm_industry -> peer_review -> valuation -> explain -> self_audit`), and aggregates `EvalSuiteSummary` (`passed_cases`, `audit_clean_rate_pct`, `fallback_rate_pct`, duration) |
| `report.py` | Renders institutional Markdown scorecards (`format_eval_markdown`) |
| `tests/eval/test_eval_harness.py` | Verifies all `5` synthetic benchmarks pass with `0%` unexpected fallback and valid trace sequences |

### Synthetic Benchmark Cases (`ai/src/covenant_ai/eval/cases/`)

| Fixture ID | Industry | Focus Covered |
| :--- | :--- | :--- |
| `northline_flow.json` | `industrial_machinery` | Clean FY baseline intake, bridge, and multiple dispersion |
| `clearpath_software.json` | `application_software` | `LTM` basis handling and SaaS margin positioning |
| `aegis_soc.json` | `it_services` | Multi-turn `intake_clarify` recovery (`expect_clarify=true`) |
| `harborgrid_waste.json` | `commercial_services` | Explicit EBITDA adjustment add-backs (`owner_compensation`, `non_recurring_charges`) |
| `freightlink_carriers.json` | `logistics_freight` | High-leverage capital structure risk signaling (`risk_codes`) |

```powershell
Push-Location ai
.\.venv\Scripts\python.exe -m pytest -v tests/eval/test_eval_harness.py
Pop-Location
```

## Full Automated Test Matrix

Always target an isolated test database (such as `covenant_ai_test` pre-seeded with `seed_db --method-version cover-gaap-v3 --offline`) before running integration suites:

```powershell
$env:COVENANT_TEST_DATABASE_URL = "postgresql://covenant_test_user:<your-test-db-password>@127.0.0.1:5432/covenant_ai_test"
$env:DATABASE_URL = $env:COVENANT_TEST_DATABASE_URL
$env:LANGGRAPH_CHECKPOINTER_URI = $env:COVENANT_TEST_DATABASE_URL
```

| Scope | Location | Focus | Latest Verified Count |
| :--- | :--- | :--- | :--- |
| **Domain & QA Remediation** | `ai/tests/domain/` | `Decimal` amounts, GAAP bridge, R&P screening, Tukey `1.5*IQR` vs quartile bounds, excluding-outlier sensitivity, comparability/look-ahead checks, extensible equity bridge, XLSX/Markdown/JSON parity | Covered in full `ai/` (`274 passed` on the Windows CPython 3.12 lock) |
| **Application & Provenance** | `ai/tests/app/` | `CaseService`, `authz`, `ReviewService`, `method_version` frozen-packet lineage | Covered in full `ai/` |
| **EDGAR & Postgres Providers** | `ai/tests/providers/` | XBRL P1–P4 accounting rules (`cover-gaap-v3`), `collect`/`offline`/`replay` manifests, NYSE non-trading cover dates, Postgres repo parity | Covered in full `ai/` |
| **LangGraph & Recovery** | `ai/tests/graph/` | 13-node graph edges, PostgresSaver crash/resume (`P1`), mock personas, real EDGAR flow | Covered in full `ai/` |
| **LLM & Eval Harness** | `ai/tests/llm/`, `ai/tests/eval/` | Intake quote provenance, `FactPack` zero-fabrication, 2-tier audit retries, `5` offline eval probes | Covered in full `ai/` |
| **Tools** | `ai/tests/tools/` | Adapter/calc/envelope unit checks | Covered in full `ai/` |
| **Django Full-Stack & E2E** | `web/deals/tests.py`, `web/deals/test_browser_e2e.py` | Session and case isolation, stale writes, warning acknowledgement, preview failure and retry, approved client Markdown and internal Excel | `5` API tests and `2` browser tests on Windows with Chrome and Edge |

The browser suite checks 13 viewport sizes from 320 to 1920 CSS pixels at ten points in the workflow. During workspace acceptance, Chrome also completed the decision flow with actual desktop zoom at 400% (1280 to 320 effective pixels). Physical mobile keyboards, other browser engines, assistive technology and OS scaling require separate checks.

## Security regression checks

Run these suites sequentially from `ai/` with a disposable test database. Inspect deployment warnings separately from test failures.

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests -rs
.\.venv\Scripts\python.exe -m pytest -q ../web/deals/tests.py -rs
.\.venv\Scripts\python.exe -m pytest -q ../web/deals/test_browser_e2e.py -rs
.\.venv\Scripts\python.exe ../web/manage.py check --deploy
git diff --check
```

Four regression checks in [test_security_milestone2.py](../ai/tests/app/test_security_milestone2.py) failed on the baseline at `184179b` before the fixes.

| Boundary | Assertion |
| --- | --- |
| Approval | A digest alone cannot authorize a client revision. |
| Publication | Private source text, adjustment notes and unfamiliar flags stay out of the Markdown. Missing methods stay unrecorded and unfamiliar material findings require an explanation. |
| Trace export | Two overlapping private runs keep tracing disabled inside their own execution and leave the caller's environment unchanged. |
| Interview | A structured reply cannot set server-owned provenance. A valid subsequent reply can record zero. |

Additional tests exercise an unsigned-to-signed transition, altered bytes and event fields, a permission revocation that races with release, and a successor that preserves the original approval. [Offline boundary tests](../ai/tests/app/test_security_boundaries.py) block transport calls during concurrent streams, check early closure and cancellation, and run key setup on temporary files.

A matching quote establishes a text match only. A reviewer must check the meaning of each disclosure and the evidence behind it. A hash alone cannot authenticate historical unsigned data against a database writer. See the [operations guide](ops.md#public-https-and-key-setup) for dependency locks, image findings and restoring a signed packet with a separately recovered key.

## Pre-Release Verification Checklist

1. `ai/` full pytest suite passes (`0` failures, `0` skipped assertions).
2. `web/deals/tests.py` + `web/deals/test_browser_e2e.py` pass in headless Chromium.
3. Inspect Profile, Agent and Report in both themes. Check peer selection and warning acknowledgement by keyboard. Expand charts, exact amounts and source tables. Check the decision controls and visible labels at narrow widths and large text sizes.
4. `.githooks/pre-commit` and `.githooks/commit-msg` pass with zero English-policy violations.
