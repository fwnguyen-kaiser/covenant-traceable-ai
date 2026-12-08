"""Application services for Case, versioned CompanyProfile, and lifecycle governance."""
from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

import psycopg

from covenant_ai.app.authz import ActorContext, AuthorizationService
from covenant_ai.app.errors import (
    CaseNotFoundError,
    ConflictAppError,
    ValidationAppError,
    VersionConflictError,
)
from covenant_ai.domain.amounts import parse_amount
from covenant_ai.domain.intake import create_company_profile_from_intake
from covenant_ai.domain.intake_questions import missing_required
from covenant_ai.domain.models import (
    AdjustmentCategory,
    CompanyProfile,
    EbitdaAdjustmentSchedule,
    InferenceSource,
)
from covenant_ai.providers.postgres_repo import PostgresCaseRepository

NUMERIC_INTAKE_FIELDS = frozenset({
    "revenue",
    "ebitda",
    "reported_ebitda",
    "total_debt",
    "cash",
    "debt_like_items",
    "lease_liabilities",
    "preferred_equity",
    "minority_interest",
    "pension_liabilities",
    "working_capital_adjustment",
    "capex",
    "owner_compensation_adjustment",
    "discretionary_expenses",
    "rent_adjustment",
    "non_recurring_charges",
    "non_recurring_income",
})


@dataclass(frozen=True)
class ProfileVersionRecord:
    """Committed versioned target company profile metadata."""

    profile_id: UUID
    case_id: UUID
    version: int
    profile: CompanyProfile
    intake_answers: dict[str, Any]
    created_at: str


@dataclass(frozen=True)
class CaseRecord:
    """Case summary record returned by CaseService."""

    case_id: UUID
    owner_id: UUID | None
    company_name: str
    status: str
    management_mode: str
    created_at: str
    updated_at: str
    archived_at: str | None = None
    latest_profile: ProfileVersionRecord | None = None


PERCENT_INTAKE_FIELDS = frozenset({
    "customer_concentration_pct",
    "customer_concentration",
    "revenue_growth_pct",
    "revenue_growth",
})

TEXT_LIST_INTAKE_FIELDS = frozenset({
    "products_services",
    "customers",
    "end_markets",
    "distribution_channels",
    "geography_regions",
})

MAX_COMPANY_NAME_LEN = 200
MAX_DESCRIPTION_LEN = 2000
MAX_SCALAR_TEXT_LEN = 500
MAX_LIST_ITEMS = 25
MAX_LIST_ITEM_LEN = 120
MAX_ADJUSTMENT_ITEMS = 25
MAX_CASES_LIMIT = 200
MAX_RUNS_LIMIT = 200

STRING_OR_SCALAR_INTAKE_FIELDS = frozenset({
    "company_name",
    "business_description",
    "industry",
    "sub_industry",
    "customer_type",
    "geography",
    "ebitda_period",
    "target_fiscal_year",
    "period_end_date",
    "revenue_model",
    "revenue_model_note",
    "credit_rating",
    "one_off_items",
})

PUBLIC_INTAKE_FIELDS = (
    STRING_OR_SCALAR_INTAKE_FIELDS
    | NUMERIC_INTAKE_FIELDS
    | PERCENT_INTAKE_FIELDS
    | TEXT_LIST_INTAKE_FIELDS
    | frozenset({"adjustment_items"})
)

PUBLIC_ADJUSTMENT_ITEM_FIELDS = frozenset({
    "category",
    "description",
    "amount",
    "source_note",
    "evidence_quote",
})

SERVER_OWNED_INTAKE_FIELDS = frozenset({
    "inference_provenance",
    "inconsistencies",
    "quote_verified",
    "confidence",
    "inference_source",
    "verified_by",
    "actor_id",
    "turn_id",
    "source_type",
    "workflow_status",
    "review_status",
    "release_status",
    "management_mode",
    "owner_id",
    "adjustment_schedule",
    "audit_verdict",
    "audit_findings",
    "locked_intake_fields",
    "raw_input",
    "_currency_evidence",
})

PROVENANCE_TRACKED_FIELDS = frozenset({
    "industry",
    "sub_industry",
    "customer_type",
    "revenue_model",
    "ebitda_period",
})

ADJUSTMENT_SCALAR_FIELDS = frozenset({
    "owner_compensation_adjustment",
    "discretionary_expenses",
    "rent_adjustment",
    "non_recurring_charges",
    "non_recurring_income",
})


def _merge_with_inherited_revalidation(
    base_answers: dict[str, Any],
    clean_updates: dict[str, Any],
) -> dict[str, Any]:
    """Merge public updates onto trusted base answers and invalidate stale inherited evidence."""
    merged = dict(base_answers)
    prov = dict(merged.get("inference_provenance") or {}) if isinstance(merged.get("inference_provenance"), dict) else {}
    incs = list(merged.get("inconsistencies") or []) if isinstance(merged.get("inconsistencies"), list) else []

    for field_name in PROVENANCE_TRACKED_FIELDS | set(prov):
        if field_name in clean_updates and clean_updates[field_name] != base_answers.get(field_name):
            prov.pop(field_name, None)
            incs = [inc for inc in incs if f"'{field_name}'" not in str(inc)]

    ebitda_changed = any(
        k in clean_updates and clean_updates[k] != base_answers.get(k)
        for k in ("ebitda", "reported_ebitda")
    )
    if ebitda_changed:
        for name in ("ebitda", "reported_ebitda"):
            prov.pop(name, None)
        merged.pop("reported_ebitda", None)
    scalar_adj_changed = any(
        k in clean_updates and clean_updates[k] != base_answers.get(k)
        for k in ADJUSTMENT_SCALAR_FIELDS
    )
    items_replaced = "adjustment_items" in clean_updates

    if items_replaced or scalar_adj_changed:
        merged.pop("adjustment_schedule", None)
        incs = [inc for inc in incs if "EBITDA adjustment (" not in str(inc)]
    elif ebitda_changed:
        if isinstance(merged.get("adjustment_schedule"), dict):
            merged["adjustment_schedule"] = {
                **merged["adjustment_schedule"],
                "reported_ebitda": clean_updates.get("reported_ebitda", clean_updates.get("ebitda")),
            }
        if isinstance(merged.get("adjustment_items"), list):
            merged["adjustment_items"] = [
                {
                    **{
                        k: v for k, v in dict(it).items()
                        if k in PUBLIC_ADJUSTMENT_ITEM_FIELDS
                    },
                    "inference_source": InferenceSource.USER_EXPLICIT.value,
                }
                for it in merged["adjustment_items"]
                if isinstance(it, dict)
            ]
        incs = [inc for inc in incs if "EBITDA adjustment (" not in str(inc)]

    merged.update(clean_updates)
    if prov:
        merged["inference_provenance"] = prov
    else:
        merged.pop("inference_provenance", None)
    if incs:
        merged["inconsistencies"] = list(dict.fromkeys(str(x) for x in incs))
    else:
        merged.pop("inconsistencies", None)
    return merged


def validate_clarification(prompt: dict, answer: Any) -> tuple[str, dict]:
    """Validate a public reply before persisting it or changing a checkpoint."""
    if prompt.get("structured") and isinstance(answer, str):
        import json
        from decimal import Decimal

        try:
            answer = json.loads(answer, parse_float=Decimal)
        except ValueError as exc:
            raise ValidationAppError("Supply corrected fields as a JSON object.") from exc
    if isinstance(answer, str) and not prompt.get("structured"):
        answer = {"text": answer}
    if not isinstance(answer, dict):
        raise ValidationAppError("Supply corrected fields as a JSON object.")
    updates = dict(answer)
    messages = [updates.pop(k) for k in ("text", "answer", "message") if k in updates]
    if messages and (prompt.get("structured") or len(messages) != 1
                     or not isinstance(messages[0], str) or len(messages[0]) > MAX_DESCRIPTION_LEN):
        raise ValidationAppError("Invalid clarification text.")
    msg = messages[0].strip() if messages else ""
    clean = validate_web_intake_payload(updates)
    if not clean and not msg:
        raise ValidationAppError("Provide the requested clarification.")
    return msg, clean


def validate_web_intake_payload(
    payload: dict[str, Any],
    *,
    base_answers: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate public intake fields strictly, rejecting server-owned metadata and unverified flags."""
    if not isinstance(payload, dict):
        raise ValidationAppError("Payload must be a JSON object.")

    clean_updates: dict[str, Any] = {}
    field_errors: dict[str, str] = {}

    for key, val in payload.items():
        if key in {"base_version", "expected_version"}:
            continue
        if key not in PUBLIC_INTAKE_FIELDS:
            if key in SERVER_OWNED_INTAKE_FIELDS:
                field_errors[key] = "Server-owned verification, provenance, or workflow metadata cannot be supplied."
            else:
                field_errors[key] = "Unsupported field in public intake payload."
            continue
        if val is None:
            clean_updates[key] = None
            continue
        if key in NUMERIC_INTAKE_FIELDS:
            if isinstance(val, (float, bool)):
                field_errors[key] = "Financial amounts must be sent as exact decimal strings or integers, not floats."
                continue
            try:
                dec = parse_amount(val)
            except ValueError as exc:
                field_errors[key] = str(exc)
                continue
            if key in {"revenue", "total_debt", "cash", "capex"} and dec < 0:
                field_errors[key] = "Amount cannot be negative."
                continue
            clean_updates[key] = str(dec)
        elif key in PERCENT_INTAKE_FIELDS:
            if isinstance(val, (float, bool)):
                field_errors[key] = "Percentage fields must be sent as exact decimal strings or integers, not floats."
                continue
            if not isinstance(val, (str, int)):
                field_errors[key] = "Percentage field must be a string or integer."
                continue
            raw_pct = str(val).strip()
            if raw_pct.endswith("%"):
                raw_pct = raw_pct[:-1].strip()
            try:
                pct_dec = parse_amount(raw_pct)
            except ValueError as exc:
                field_errors[key] = str(exc)
                continue
            if key in {"customer_concentration_pct", "customer_concentration"} and not (Decimal(0) <= pct_dec <= Decimal(100)):
                field_errors[key] = "Customer concentration must be between 0 and 100 percent."
                continue
            clean_updates[key] = str(pct_dec)
        elif key == "adjustment_items":
            if not isinstance(val, list):
                field_errors["adjustment_items"] = "adjustment_items must be a JSON array."
                continue
            if len(val) > MAX_ADJUSTMENT_ITEMS:
                field_errors["adjustment_items"] = f"At most {MAX_ADJUSTMENT_ITEMS} adjustment items are supported."
                continue
            clean_items: list[dict[str, Any]] = []
            for idx, item in enumerate(val):
                if not isinstance(item, dict):
                    field_errors[f"adjustment_items[{idx}]"] = "Adjustment item must be an object."
                    continue
                item_bad = False
                for sub_k in item:
                    if sub_k not in PUBLIC_ADJUSTMENT_ITEM_FIELDS:
                        field_errors[f"adjustment_items[{idx}].{sub_k}"] = (
                            "Server-owned or unsupported adjustment property cannot be supplied."
                        )
                        item_bad = True
                raw_cat = str(item.get("category") or "other").strip()
                try:
                    cat_val = AdjustmentCategory(raw_cat).value
                except ValueError:
                    field_errors[f"adjustment_items[{idx}].category"] = "Invalid adjustment category."
                    item_bad = True
                    cat_val = raw_cat
                raw_amt = item.get("amount")
                if isinstance(raw_amt, (float, bool)):
                    field_errors[f"adjustment_items[{idx}].amount"] = "Adjustment amount must be a decimal string."
                    item_bad = True
                    amt_str = ""
                else:
                    try:
                        amt_str = str(parse_amount(raw_amt))
                    except ValueError as exc:
                        field_errors[f"adjustment_items[{idx}].amount"] = str(exc)
                        item_bad = True
                        amt_str = ""
                desc = item.get("description", "")
                if not isinstance(desc, str) or len(desc) > 500:
                    field_errors[f"adjustment_items[{idx}].description"] = "Description must be a bounded string."
                    item_bad = True
                note = item.get("source_note", "")
                if note is not None and (not isinstance(note, str) or len(note) > 500):
                    field_errors[f"adjustment_items[{idx}].source_note"] = "source_note must be a bounded string."
                    item_bad = True
                ev_q = item.get("evidence_quote")
                if ev_q is not None and (not isinstance(ev_q, str) or len(ev_q) > 1000):
                    field_errors[f"adjustment_items[{idx}].evidence_quote"] = "evidence_quote must be a bounded string."
                    item_bad = True
                if not item_bad:
                    clean_item: dict[str, Any] = {
                        "category": cat_val,
                        "description": desc.strip(),
                        "amount": amt_str,
                        "source_note": (note or "").strip(),
                    }
                    if ev_q is not None and ev_q.strip():
                        clean_item["evidence_quote"] = ev_q.strip()
                    clean_items.append(clean_item)
            clean_updates[key] = clean_items
        elif key in TEXT_LIST_INTAKE_FIELDS:
            if not isinstance(val, list) or any(not isinstance(el, str) for el in val):
                field_errors[key] = f"{key} must be a list of strings."
                continue
            cleaned_list = [el.strip() for el in val if el.strip()]
            if len(cleaned_list) > MAX_LIST_ITEMS:
                field_errors[key] = f"{key} exceeds maximum of {MAX_LIST_ITEMS} items."
                continue
            if any(len(el) > MAX_LIST_ITEM_LEN for el in cleaned_list):
                field_errors[key] = f"{key} entries must be at most {MAX_LIST_ITEM_LEN} characters."
                continue
            clean_updates[key] = cleaned_list
        else:
            if isinstance(val, (dict, list, bool)):
                field_errors[key] = f"{key} must be a scalar text or integer value."
                continue
            if key == "target_fiscal_year":
                try:
                    yr = int(str(val).strip())
                except ValueError:
                    field_errors[key] = "target_fiscal_year must be an integer year."
                    continue
                if not (1900 <= yr <= 2100):
                    field_errors[key] = "target_fiscal_year must be between 1900 and 2100."
                    continue
                clean_updates[key] = yr
            else:
                text_val = val.strip() if isinstance(val, str) else val
                if isinstance(text_val, str):
                    cap = (
                        MAX_COMPANY_NAME_LEN
                        if key == "company_name"
                        else MAX_DESCRIPTION_LEN
                        if key in {"business_description", "revenue_model_note", "one_off_items"}
                        else MAX_SCALAR_TEXT_LEN
                    )
                    if len(text_val) > cap:
                        field_errors[key] = f"{key} must be at most {cap} characters."
                        continue
                clean_updates[key] = text_val

    if field_errors:
        raise ValidationAppError("Invalid intake values.", field_errors=field_errors)
    if "reported_ebitda" in clean_updates:
        reported = clean_updates.pop("reported_ebitda")
        if "ebitda" in clean_updates and reported != clean_updates["ebitda"]:
            raise ValidationAppError("Conflicting reported EBITDA inputs.")
        clean_updates["ebitda"] = reported
    if base_answers:
        return _merge_with_inherited_revalidation(base_answers, clean_updates)
    return clean_updates


class CaseService:
    """Shared application service managing cases and immutable profile versions."""

    def __init__(self, repo: PostgresCaseRepository) -> None:
        self.repo = repo
        self.authz = AuthorizationService(repo.db_url)

    def create_case(
        self,
        company_name: str,
        *,
        actor_id: UUID | None = None,
        intake_answers: dict[str, Any] | None = None,
        management_mode: str = "legacy_cli",
        actor: ActorContext | None = None,
    ) -> CaseRecord:
        """Create a draft case and optional validated v1 CompanyProfile."""
        if actor is not None:
            self.authz.require_can_create_case(actor)
            actor_id = actor.user_id

        clean_name = (company_name or "").strip()
        if not clean_name or len(clean_name) > MAX_COMPANY_NAME_LEN:
            raise ValidationAppError(
                f"Company name is required (1-{MAX_COMPANY_NAME_LEN} chars).",
                field_errors={"company_name": f"Company name is required (max {MAX_COMPANY_NAME_LEN} chars)."},
            )
        if management_mode not in {"legacy_cli", "web_managed"}:
            raise ValidationAppError("Unsupported management_mode.")

        if intake_answers is not None:
            clean_answers = validate_web_intake_payload({"company_name": clean_name, **intake_answers})
            profile, _ = _build_validated_profile(clean_answers, trusted_server_metadata=False)
            case_id, _ = self.repo.create_case_and_profile(
                profile,
                clean_answers,
                actor_id=actor_id,
            )
            with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
                conn.execute(
                    "UPDATE cases SET management_mode = %s WHERE id = %s;",
                    (management_mode, str(case_id)),
                )
                if actor_id is not None:
                    conn.execute(
                        """
                        INSERT INTO case_memberships (case_id, user_id, role, assigned_by)
                        VALUES (%s, %s, 'analyst', %s)
                        ON CONFLICT (case_id, user_id) DO NOTHING;
                        """,
                        (str(case_id), str(actor_id), str(actor_id)),
                    )
                conn.commit()
            return self.get_case(case_id)

        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                row = cur.execute(
                    """
                    INSERT INTO cases (owner_id, company_name, status, management_mode)
                    VALUES (%s, %s, 'active', %s)
                    RETURNING id;
                    """,
                    (str(actor_id) if actor_id else None, clean_name, management_mode),
                ).fetchone()
                case_id = UUID(str(row[0]))
                if actor_id is not None:
                    cur.execute(
                        """
                        INSERT INTO case_memberships (case_id, user_id, role, assigned_by)
                        VALUES (%s, %s, 'analyst', %s)
                        ON CONFLICT (case_id, user_id) DO NOTHING;
                        """,
                        (str(case_id), str(actor_id), str(actor_id)),
                    )
                cur.execute(
                    """
                    INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                    VALUES (%s, 'case_created', 'cases', %s, %s::jsonb);
                    """,
                    (
                        str(actor_id) if actor_id else None,
                        str(case_id),
                        json.dumps({"draft": True, "management_mode": management_mode}),
                    ),
                )
            conn.commit()
        return self.get_case(case_id)

    def list_cases(
        self,
        actor: ActorContext,
        *,
        search: str | None = None,
        status_filter: str | None = None,
        limit: int = MAX_CASES_LIMIT,
    ) -> list[CaseRecord]:
        """List strictly cases the authenticated actor owns or holds membership on."""
        actor.ensure_active()
        bounded_limit = min(max(int(limit), 1), MAX_CASES_LIMIT)
        clauses = [
            "(c.owner_id = %s OR EXISTS (SELECT 1 FROM case_memberships m WHERE m.case_id = c.id AND m.user_id = %s))"
        ]
        params: list[Any] = [str(actor.user_id), str(actor.user_id)]
        if search and search.strip():
            clauses.append("c.company_name ILIKE %s")
            params.append(f"%{search.strip()[:120]}%")
        if status_filter in {"active", "archived"}:
            clauses.append("c.status = %s")
            params.append(status_filter)

        where_sql = " AND ".join(clauses)
        params.append(bounded_limit)
        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            rows = conn.execute(
                f"""
                SELECT c.id, c.owner_id, c.company_name, c.status, c.management_mode,
                       c.created_at, c.updated_at, c.archived_at
                FROM cases c
                WHERE {where_sql}
                ORDER BY c.updated_at DESC, c.created_at DESC
                LIMIT %s;
                """,
                tuple(params),
            ).fetchall()
        return [
            CaseRecord(
                case_id=UUID(str(r[0])),
                owner_id=UUID(str(r[1])) if r[1] else None,
                company_name=str(r[2]),
                status=str(r[3]),
                management_mode=str(r[4]),
                created_at=r[5].isoformat(),
                updated_at=r[6].isoformat(),
                archived_at=r[7].isoformat() if r[7] else None,
                latest_profile=None,
            )
            for r in rows
        ]

    def add_profile_version(
        self,
        case_id: UUID,
        intake_answers: dict[str, Any],
        *,
        expected_version: int | None = None,
        actor_id: UUID | None = None,
        actor: ActorContext | None = None,
        partial_update: bool = False,
    ) -> ProfileVersionRecord:
        """Validate answers and append a new immutable profile version on an existing case."""
        if actor is not None:
            access = self.authz.require_can_mutate_case_analysis(actor, case_id)
            if access.case_status == "archived":
                raise ConflictAppError("Archived cases are read-only until restored.")
            actor_id = actor.user_id

        base_answers: dict[str, Any] = {}
        if partial_update:
            case_rec = self.get_case(case_id)
            if case_rec.latest_profile is not None:
                base_answers = dict(case_rec.latest_profile.intake_answers)
                if expected_version is None:
                    expected_version = case_rec.latest_profile.version
            else:
                base_answers = {"company_name": case_rec.company_name}
                if expected_version is None:
                    expected_version = 0

        merged_answers = validate_web_intake_payload(intake_answers, base_answers=base_answers)
        profile, _ = _build_validated_profile(
            merged_answers,
            trusted_server_metadata=(bool(partial_update) and bool(base_answers)),
        )
        try:
            _, profile_id = self.repo.create_case_and_profile(
                profile,
                merged_answers,
                case_id=case_id,
                actor_id=actor_id,
                expected_version=expected_version,
            )
        except VersionConflictError:
            raise
        except ValueError as exc:
            raise CaseNotFoundError(str(exc)) from exc
        return self.get_profile_version(case_id, profile_id=profile_id)

    def get_profile_version(
        self,
        case_id: UUID,
        *,
        version: int | None = None,
        profile_id: UUID | None = None,
        actor: ActorContext | None = None,
    ) -> ProfileVersionRecord:
        """Load one specific or latest profile version for a case."""
        if actor is not None:
            self.authz.require_can_view_case(actor, case_id)

        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                if profile_id is not None:
                    row = cur.execute(
                        """
                        SELECT p.id, p.case_id, p.version, c.company_name, p.industry, p.geography,
                               p.revenue, p.ebitda, p.total_debt, p.cash, p.extra, p.created_at
                        FROM company_profiles p
                        JOIN cases c ON c.id = p.case_id
                        WHERE p.case_id = %s AND p.id = %s;
                        """,
                        (str(case_id), str(profile_id)),
                    ).fetchone()
                elif version is not None:
                    row = cur.execute(
                        """
                        SELECT p.id, p.case_id, p.version, c.company_name, p.industry, p.geography,
                               p.revenue, p.ebitda, p.total_debt, p.cash, p.extra, p.created_at
                        FROM company_profiles p
                        JOIN cases c ON c.id = p.case_id
                        WHERE p.case_id = %s AND p.version = %s;
                        """,
                        (str(case_id), version),
                    ).fetchone()
                else:
                    row = cur.execute(
                        """
                        SELECT p.id, p.case_id, p.version, c.company_name, p.industry, p.geography,
                               p.revenue, p.ebitda, p.total_debt, p.cash, p.extra, p.created_at
                        FROM company_profiles p
                        JOIN cases c ON c.id = p.case_id
                        WHERE p.case_id = %s
                        ORDER BY p.version DESC
                        LIMIT 1;
                        """,
                        (str(case_id),),
                    ).fetchone()
        if row is None:
            raise CaseNotFoundError(f"Profile version not found for case {case_id}.")
        return _row_to_profile_record(row)

    def list_profile_versions(
        self, case_id: UUID, *, actor: ActorContext | None = None
    ) -> list[ProfileVersionRecord]:
        if actor is not None:
            self.authz.require_can_view_case(actor, case_id)
        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            rows = conn.execute(
                """
                SELECT p.id, p.case_id, p.version, c.company_name, p.industry, p.geography,
                       p.revenue, p.ebitda, p.total_debt, p.cash, p.extra, p.created_at
                FROM company_profiles p
                JOIN cases c ON c.id = p.case_id
                WHERE p.case_id = %s
                ORDER BY p.version DESC;
                """,
                (str(case_id),),
            ).fetchall()
        return [_row_to_profile_record(r) for r in rows]

    def get_case(self, case_id: UUID, *, actor: ActorContext | None = None) -> CaseRecord:
        """Fetch one case together with its latest committed profile version (if any)."""
        if actor is not None:
            self.authz.require_can_view_case(actor, case_id)

        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                row = cur.execute(
                    """
                    SELECT id, owner_id, company_name, status, management_mode,
                           created_at, updated_at, archived_at
                    FROM cases
                    WHERE id = %s
                    FOR SHARE;
                    """,
                    (str(case_id),),
                ).fetchone()
                if row is None:
                    raise CaseNotFoundError(f"Case {case_id} not found.")
                prof_row = cur.execute(
                    """
                    SELECT p.id, p.case_id, p.version, c.company_name, p.industry, p.geography,
                           p.revenue, p.ebitda, p.total_debt, p.cash, p.extra, p.created_at
                    FROM company_profiles p
                    JOIN cases c ON c.id = p.case_id
                    WHERE p.case_id = %s
                    ORDER BY p.version DESC
                    LIMIT 1;
                    """,
                    (str(case_id),),
                ).fetchone()
        return CaseRecord(
            case_id=UUID(str(row[0])),
            owner_id=UUID(str(row[1])) if row[1] is not None else None,
            company_name=str(row[2]),
            status=str(row[3]),
            management_mode=str(row[4]),
            created_at=row[5].isoformat(),
            updated_at=row[6].isoformat(),
            archived_at=row[7].isoformat() if row[7] else None,
            latest_profile=_row_to_profile_record(prof_row) if prof_row is not None else None,
        )

    def update_case_name(
        self, case_id: UUID, company_name: str, *, actor: ActorContext
    ) -> CaseRecord:
        access = self.authz.require_can_mutate_case_analysis(actor, case_id)
        if access.case_status == "archived":
            raise ConflictAppError("Archived cases must be restored before editing.")
        clean_name = (company_name or "").strip()
        if not clean_name or len(clean_name) > MAX_COMPANY_NAME_LEN:
            raise ValidationAppError(
                f"Company name is required (max {MAX_COMPANY_NAME_LEN} chars).",
                field_errors={"company_name": f"Required (max {MAX_COMPANY_NAME_LEN} chars)."},
            )
        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            conn.execute(
                "UPDATE cases SET company_name = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s;",
                (clean_name, str(case_id)),
            )
            conn.execute(
                """
                INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                VALUES (%s, 'case_updated', 'cases', %s, %s::jsonb);
                """,
                (str(actor.user_id), str(case_id), json.dumps({"company_name": clean_name})),
            )
            conn.commit()
        return self.get_case(case_id)

    def archive_case(self, case_id: UUID, *, actor: ActorContext) -> CaseRecord:
        self.authz.require_can_archive_or_restore(actor, case_id)
        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            row = conn.execute("SELECT status FROM cases WHERE id = %s FOR UPDATE;", (str(case_id),)).fetchone()
            if row is None:
                raise CaseNotFoundError("Case not found.")
            running = conn.execute(
                "SELECT 1 FROM analysis_runs WHERE case_id = %s AND status = 'running' LIMIT 1;",
                (str(case_id),),
            ).fetchone()
            if running is not None:
                raise ConflictAppError("Cannot archive a case while a run is active.")
            if row[0] != "archived":
                conn.execute(
                    """
                    UPDATE cases
                    SET status = 'archived', archived_at = CURRENT_TIMESTAMP, archived_by = %s,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                    """,
                    (str(actor.user_id), str(case_id)),
                )
                conn.execute(
                    """
                    INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                    VALUES (%s, 'case_archived', 'cases', %s, '{}'::jsonb);
                    """,
                    (str(actor.user_id), str(case_id)),
                )
            conn.commit()
        return self.get_case(case_id)

    def restore_case(self, case_id: UUID, *, actor: ActorContext) -> CaseRecord:
        self.authz.require_can_archive_or_restore(actor, case_id)
        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            row = conn.execute("SELECT status FROM cases WHERE id = %s FOR UPDATE;", (str(case_id),)).fetchone()
            if row is None:
                raise CaseNotFoundError("Case not found.")
            if row[0] == "archived":
                conn.execute(
                    """
                    UPDATE cases
                    SET status = 'active', archived_at = NULL, archived_by = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                    """,
                    (str(case_id),),
                )
                conn.execute(
                    """
                    INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                    VALUES (%s, 'case_restored', 'cases', %s, '{}'::jsonb);
                    """,
                    (str(actor.user_id), str(case_id)),
                )
            conn.commit()
        return self.get_case(case_id)

    def hard_delete_draft_case(self, case_id: UUID, *, actor: ActorContext) -> None:
        """Physically delete a draft case strictly when no runs or checkpoints exist."""
        self.authz.require_can_hard_delete(actor, case_id)
        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            row = conn.execute(
                "SELECT company_name, status FROM cases WHERE id = %s FOR UPDATE;",
                (str(case_id),),
            ).fetchone()
            if row is None:
                raise CaseNotFoundError("Case not found.")
            has_run = conn.execute(
                "SELECT 1 FROM analysis_runs WHERE case_id = %s LIMIT 1;",
                (str(case_id),),
            ).fetchone()
            if has_run is not None:
                raise ConflictAppError("Cases with analysis runs cannot be hard-deleted; archive instead.")
            # Preserve actor and entity UUIDs in audit_logs after physical deletion.
            conn.execute(
                """
                INSERT INTO audit_logs (actor_id, action, entity_type, entity_id, detail)
                VALUES (%s, 'case_hard_deleted', 'cases', %s, %s::jsonb);
                """,
                (str(actor.user_id), str(case_id), json.dumps({"company_name": str(row[0])})),
            )
            conn.execute("DELETE FROM cases WHERE id = %s;", (str(case_id),))
            conn.commit()

    def list_runs(self, case_id: UUID, *, actor: ActorContext | None = None, limit: int = MAX_RUNS_LIMIT) -> list[dict[str, Any]]:
        """List analysis runs belonging to a single case ordered newest first."""
        if actor is not None:
            self.authz.require_can_view_case(actor, case_id)
        bounded_limit = min(max(int(limit), 1), MAX_RUNS_LIMIT)
        with psycopg.connect(self.repo.db_url, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                exists = cur.execute("SELECT 1 FROM cases WHERE id = %s;", (str(case_id),)).fetchone()
                if exists is None:
                    raise CaseNotFoundError(f"Case {case_id} not found.")
                rows = cur.execute(
                    """
                    SELECT r.id, r.profile_id, p.version, r.status, r.review_status, r.thread_id,
                           r.started_at, r.finished_at, (r.review_packet IS NOT NULL) AS has_packet,
                           r.review_comment
                    FROM analysis_runs r
                    LEFT JOIN company_profiles p ON p.id = r.profile_id
                    WHERE r.case_id = %s
                    ORDER BY r.started_at DESC
                    LIMIT %s;
                    """,
                    (str(case_id), bounded_limit),
                ).fetchall()
        return [
            {
                "run_id": str(r[0]),
                "profile_id": str(r[1]) if r[1] else None,
                "profile_version": int(r[2]) if r[2] is not None else None,
                "status": str(r[3]),
                "review_status": str(r[4] or "draft"),
                "thread_id": str(r[5]) if r[5] else None,
                "started_at": r[6].isoformat() if r[6] else None,
                "finished_at": r[7].isoformat() if r[7] else None,
                "has_packet": bool(r[8]),
                "review_comment": r[9],
            }
            for r in rows
        ]


def _build_validated_profile(
    intake_answers: dict[str, Any],
    *,
    trusted_server_metadata: bool = False,
) -> tuple[CompanyProfile, EbitdaAdjustmentSchedule]:
    try:
        return create_company_profile_from_intake(
            intake_answers,
            trusted_server_metadata=trusted_server_metadata,
        )
    except ValueError as exc:
        field_errors: dict[str, str] = {}
        msg = str(exc)
        for cand in ("company_name", "industry", "geography", "ebitda_period", "revenue", "ebitda"):
            if cand in msg.lower():
                field_errors[cand] = msg
        raise ValidationAppError(msg, field_errors=field_errors) from exc


def _row_to_profile_record(row: tuple[Any, ...]) -> ProfileVersionRecord:
    extra = dict(row[10] or {})
    answers = dict(extra.get("intake_answers") or {})
    if not missing_required(answers):
        profile, _ = create_company_profile_from_intake(answers, trusted_server_metadata=True)
    else:
        sched_raw = answers.get("adjustment_schedule") or extra.get("adjustment_schedule")
        schedule = EbitdaAdjustmentSchedule.model_validate(sched_raw) if sched_raw else None
        reported = schedule.reported_ebitda if schedule else extra.get("reported_ebitda")
        # Old database defaults wrote zero for omitted debt and cash. New
        # programmatic profiles record explicitly supplied balances in extra.
        legacy = {k: v for k, v in extra.items() if k not in {"intake_answers", "profile_digest"}}
        legacy.update(
            company_name=extra.get("company_name") or str(row[3]), industry=row[4], geography=row[5],
            revenue=str(row[6]) if row[6] is not None else None,
            ebitda=str(reported) if reported is not None else None,
            total_debt=extra.get("total_debt", str(row[8]) if row[8] else None),
            cash=extra.get("cash", str(row[9]) if row[9] else None),
        )
        answers = {**legacy, **answers}

        def amount(key: str) -> Decimal | None:
            value = answers.get(key)
            return None if value in (None, "") else parse_amount(value)

        profile = CompanyProfile.model_validate({
            **answers,
            "industry": answers.get("industry") or "",
            "geography": answers.get("geography") or "",
            "ebitda_period": answers.get("ebitda_period") or "",
            "business_description": answers.get("business_description"),
            "revenue": amount("revenue"),
            "reported_ebitda": amount("ebitda"),
            "ebitda": Decimal(str(row[7])),
            "total_debt": amount("total_debt"),
            "cash": amount("cash"),
            "adjustment_schedule": schedule,
        })
    return ProfileVersionRecord(
        profile_id=UUID(str(row[0])),
        case_id=UUID(str(row[1])),
        version=int(row[2]),
        profile=profile,
        intake_answers=answers,
        created_at=row[11].isoformat(),
    )
