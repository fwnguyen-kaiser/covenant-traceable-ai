# Product & Valuation Methodology Overview

> Deterministic indicative **EV/EBITDA** and **EV/Sales** trading-comps workbench for US private middle-market businesses, paired with HITL workflow approvals and frozen review packets identified by SHA-256.

[Architecture](./architecture.md) | [Reference](./reference.md) | [Ops](./ops.md) | [Eval & QA](./eval.md) | [Integrity Spec](./financial-data-integrity.md)

## Target Roles

| Role | Primary Workflow |
| :--- | :--- |
| **Analyst** | Creates deal cases, versions target financial profiles, resolves HITL checkpoints, submits draft packets (`submitted`) |
| **Reviewer** | Inspects frozen snapshots, peer sources, and audit flags; approves (`reviewed`) or requests revisions (`changes_requested`) |
| **Release Admin** | Assigned `release_admin` holding explicit `report.release` permission; authorizes exportable final release (`released`) |
| **User Admin** | Provisions users, toggles account status, assigns case memberships, inspects governance decisions in `audit_logs` |

Legacy local terminal runs (`management_mode = 'legacy_cli'`) remain isolated from `web_managed` cases and sign off locally via Windows SID enrollment (`ai/.covenant-reviewer`).

## Using a case

- **Profile** holds the editable latest version and the input history. A run keeps its own input version. Changing only a description preserves the reported amount and the adjustment schedule. Unsaved edits must be saved or discarded before starting a run.
- **Agent** opens the current question for the selected run. The analyst can inspect signed adjustments, compare candidates, explain an outside selection and reopen an interrupted run from its URL. This browser workflow uses structured questions.
- **Report** shows the selected run's frozen figures, sources, findings and approval history. The review and release queues link to that report. Release confirmation names the company, run, profile version and packet digest.
- **Admin** separates user accounts, case assignments and the audit log. Global account administration and access to a particular deal have separate permission checks.

## Workflow Lifecycle

1. **Profile Intake & Normalization:** Analyst supplies company details and financials (structured form or optional local natural-language prompt). Only documented `EbitdaAdjustmentSchedule` add-backs adjust `Reported EBITDA -> Normalized EBITDA`. When none are documented, exports render `$0.00 (No adjustments documented)`.
2. **HITL Checkpoint 1 (`confirm_industry`):** Analyst confirms or overrides the proposed SEC SIC-backed industry across the `10` supported sectors.
3. **Peer Screening (`peer_candidates` -> `peer_rank`):** Multi-factor Rosenbaum & Pearl screening (`covenant_ai.domain.screening`) ranks verified public comps by business fit, size distance (`log_revenue`), EBITDA margin similarity, and leverage (`net_debt_to_ebitda`).
4. **HITL Checkpoint 2 (`peer_review`):** Analyst approves the candidate cohort (`MIN_PEERS = 3`, recommended `>= 5`) or supplies custom EDGAR tickers with written rationale for out-of-pool selections.
5. **Deterministic Valuation & Self-Audit:** Python (`Decimal` only) builds GAAP peer EBITDA, EV bridges, quartile bands, Tukey outlier flags, sensitivity, and deterministic takeaways; an optional local narrative layer adds verified commentary before `self_audit` signs off (`pass` / `warn` / `fail`).
6. **Review and delivery.** Completion freezes the internal review packet. Authorized case readers can export it as Markdown, JSON or XLSX. For client delivery the analyst submits a separate, versioned Markdown document. An assigned reviewer checks the preview. An eligible release admin confirms the same packet digest, document version and content hash. The download returns the approved revision.

## Supported Industries (`domain/industry.py`)

`application_software`, `it_services`, `packaged_foods`, `restaurants`, `apparel_footwear`, `logistics_freight`, `industrial_machinery`, `building_products`, `electronic_manufacturing`, `commercial_services`.

Financial institutions, REITs, pre-revenue biotech, oil & gas/mining, regulated utilities, and catch-all SIC `7389` are excluded by design because `EV/EBITDA` is structurally non-comparable.

## Valuation & Statistical Governance

| Concept | Policy Implemented |
| :--- | :--- |
| **Primary Point Estimate** | **Median-Based EV** (`Target EBITDA * Peer Median EV/EBITDA`) and **Median-Based Equity Value** (`Median-Based EV - Net Bridge Deductions`), distinct from **Arithmetic Range Midpoint** `(Low + High) / 2` |
| **Valuation Range** | Interquartile range (`P25–P75`) using linear interpolation quartiles across the peer cohort |
| **Secondary Cross-Check** | `EV/Sales` range (`P25–P75`), **Median-Based EV (`EV/Sales`)**, arithmetic midpoint, and implied equity cross-check |
| **Outliers vs Quartiles** | **Tukey 1.5×IQR fences** (`[Q1 - 1.5*IQR, Q3 + 1.5*IQR]`) flag statistical outliers (`statistical_outlier_flags`); normal `[P25, P75]` boundary notes (`below P25` / `above P75`) stay separate (`quartile_flags`) without `(Outlier)` badge distortion |
| **Outlier Sensitivity** | Preserves the full base cohort intact and reports `sensitivity.excluding_statistical_outliers` side-by-side (or discloses gracefully if fewer than `MIN_PEERS` remain) |
| **Data Comparability** | Tracks `period_end`, `filing_date`, and `market_cap_date` separately per peer; optional `valuation_as_of_date` blocks future-dated look-ahead peers; warns on stale closes (`> 365d`) or wide price-date dispersion (`> 180d`) |
| **Extensible Equity Bridge** | Computes `Net Debt = Total Debt - Cash` plus optional target `debt_like_items`, `lease_liabilities`, `preferred_equity`, `minority_interest`, `pension_liabilities`, and `working_capital_adjustment`; preserves `None` if core debt/cash are omitted and discloses omitted optional lines |

## Scope & Limitations

- Outputs represent an **indicative trading-multiple range**, never a formal fairness opinion or transaction appraisal.
- Base multiples apply unadjusted US-GAAP peer EBITDA (`FIN-03`) and filing cover-date point-in-time market capitalization (`FIN-02`); private-company size and illiquidity discounts are flagged via size-tier disclosures rather than hard-coded.
- The Profile form edits total debt and cash. The profile API accepts additional equity bridge inputs and adjustment schedules. Their saved values are visible in the workspace and carry through edits to the basic form.
