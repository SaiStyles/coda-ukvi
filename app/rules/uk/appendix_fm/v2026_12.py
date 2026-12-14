"""Immutable Deterministic Appendix FM-SE Rule Evaluator — Version v2026_12.

NEVER edit this module in place once deployed for real client cases when UK Home
Office changes substantive rules: create a new sibling module (e.g., v2027_04.py)
+ matching YAML pack so historical audits remain 100% reproducible.

HARD INVARIANT: Never emit automated legal eligibility verdicts ("Eligible" / "Pass" /
"Ready to File"). Every finding emits strictly mechanical evidentiary status with
rendered formula, GOV.UK citation, last-verified date, and dependency DAG metadata.
"""

from __future__ import annotations

import calendar
import hashlib
import itertools
import json
import re
from datetime import date
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from dateutil.relativedelta import relativedelta
from pydantic import BaseModel, Field

from app.paths import resolve_factory_root

DEFAULT_RULES_YAML = (
    resolve_factory_root()
    / "routes"
    / "appendix-fm"
    / "rules"
    / "fm_se_v2026_12.yaml"
)

CAT_A_SALARIED_CATS = frozenset({"cat_a_salaried", "cat_a_plus_d"})
CAT_A_NON_SALARIED_CATS = frozenset({"cat_a_non_salaried", "cat_a_non_salaried_plus_d"})
CAT_A_ALL_CATS = CAT_A_SALARIED_CATS | CAT_A_NON_SALARIED_CATS
CAT_B_CATS = frozenset({"cat_b_employment", "cat_b_plus_d"})
EMPLOYMENT_CATS = CAT_A_ALL_CATS | CAT_B_CATS
SAVINGS_CATS = frozenset({"cat_d_cash_savings", "cat_a_plus_d", "cat_a_non_salaried_plus_d", "cat_b_plus_d"})
COMBINED_WITH_D_CATS = frozenset({"cat_a_plus_d", "cat_a_non_salaried_plus_d", "cat_b_plus_d"})

SUPPORTED_V1_CATEGORIES = EMPLOYMENT_CATS | SAVINGS_CATS
YYYY_MM_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


class CheckStatus(StrEnum):
    DATA_VERIFIED = "DATA_VERIFIED"
    DISCREPANCY = "DISCREPANCY"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    OUT_OF_SCOPE_MANUAL = "OUT_OF_SCOPE_MANUAL"


_COMPANY_SUFFIX_RE = re.compile(
    r"(?:_(?:limited|ltd|plc|llp|inc|incorporated|llc|corp|corporation|co))+$"
)


def employer_entity_key(employer_name: str | None, default: str = "employer_primary") -> str:
    """Derive a stable, suffix-normalized entity_key from an employer name (e.g. 'Acme Ltd' == 'Acme Limited')."""
    if not employer_name:
        return default
    slug = re.sub(r"[^a-z0-9]+", "_", employer_name.strip().lower()).strip("_")
    normalized = _COMPANY_SUFFIX_RE.sub("", slug).strip("_") or slug
    if not normalized:
        return default
    return f"emp_{normalized[:48]}"


class MonetaryAmount(BaseModel):
    amount: Decimal
    currency_code: str = "GBP"


class PayslipFact(BaseModel):
    fact_id: str
    entity_id: str = "employer_primary"
    employer_name: str | None = None
    period: str  # YYYY-MM
    pay_date: date
    gross: Decimal
    net: Decimal
    is_hourly_or_variable: bool = False
    earner: str = "unknown"  # partner | applicant | unknown
    employment_country: str = "UK"
    currency_code: str = "GBP"
    payslip_format: str = "unknown"  # formal | electronic_authenticated | electronic_unauthenticated | unknown


class BankCreditFact(BaseModel):
    fact_id: str
    entity_id: str = "bank_primary"
    tx_date: date
    amount: Decimal
    description: str


class BankStatementMetaFact(BaseModel):
    fact_id: str
    entity_id: str = "bank_primary"
    bank_name: str
    account_last4: str
    statement_date: date
    statement_format: str  # official_stationery | electronic_pdf
    is_stamped: bool = False
    has_bank_letter: bool = False
    account_holder_role: str = "unknown"  # partner | applicant | joint | third_party | unknown


class EmployerLetterFact(BaseModel):
    fact_id: str
    entity_id: str = "employer_primary"
    employer_name: str
    letter_date: date
    start_date: date
    gross_annual_salary: Decimal | None = None
    period_at_current_salary: str | None = None
    employment_type: str | None = None
    is_current_employer: bool = True
    on_headed_paper: bool = True
    earner: str = "unknown"  # partner | applicant | unknown
    employment_country: str = "UK"
    currency_code: str = "GBP"


class SavingsAccountFact(BaseModel):
    fact_id: str
    entity_id: str = "savings_primary"
    bank_name: str
    account_last4: str
    holder_role: str  # applicant | partner | joint | dependent_child_18_plus | third_party
    currency_code: str = "GBP"
    oanda_closing_spot_rate_to_gbp: Decimal | None = None
    immediately_accessible: bool = True
    signed_source_of_funds: bool = True
    holding_start_date: date
    statement_date: date
    lowest_daily_balance_native: Decimal
    derived_lowest_balance_native: Decimal | None = None
    statement_format: str = "official_stationery"
    is_stamped: bool = False
    has_bank_letter: bool = False


class CohabitationFact(BaseModel):
    fact_id: str
    doc_date: date
    source_name: str
    is_joint: bool
    party: str = "joint"  # joint | applicant | partner


def load_rules_config(rules_path: Path = DEFAULT_RULES_YAML) -> dict[str, Any]:
    return yaml.safe_load(rules_path.read_text(encoding="utf-8"))


def default_standard_mir(rules_path: Path = DEFAULT_RULES_YAML) -> Decimal:
    return Decimal(str(load_rules_config(rules_path)["thresholds"]["standard_mir"]["amount"]))


class CaseAuditInput(BaseModel):
    case_ref: str
    application_type: str = "FLR(M)"  # Entry Clearance | FLR(M) | ILR | SET(M)
    target_app_date: date
    threshold: MonetaryAmount = Field(default_factory=lambda: MonetaryAmount(amount=default_standard_mir()))
    threshold_override_reason: str = ""
    financial_category: str = "cat_a_salaried"
    employer_letter: EmployerLetterFact | None = None
    previous_employer_letters: list[EmployerLetterFact] = Field(default_factory=list)
    payslips: list[PayslipFact] = Field(default_factory=list)
    bank_statements: list[BankStatementMetaFact] = Field(default_factory=list)
    bank_credits: list[BankCreditFact] = Field(default_factory=list)
    savings_account: SavingsAccountFact | None = None
    cohabitation_items: list[CohabitationFact] = Field(default_factory=list)


class CheckFinding(BaseModel):
    check_code: str
    group: str
    status: CheckStatus
    formula_rendered: str
    summary: str
    govuk_ref: str
    govuk_url: str
    rule_verified_date: str
    consumes_fact_types: list[str]
    input_fact_ids: list[str]
    input_hash: str
    client_action_text: str | None = None


class AuditRunResult(BaseModel):
    jurisdiction: str
    route_pack_id: str
    rule_pack_version: str
    rule_engine_version: str
    rule_verified_date: str
    target_app_date: date
    threshold: MonetaryAmount
    out_of_scope_financial: bool
    findings: list[CheckFinding]


def _hash_inputs(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _q2_down(val: Decimal) -> Decimal:
    """Conservative floor to penny so sub-floor amounts NEVER round up to pass."""
    return val.quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def _q2_up(val: Decimal) -> Decimal:
    """Conservative ceiling to penny for required floors/shortfalls."""
    return val.quantize(Decimal("0.01"), rounding=ROUND_UP)


def _period_index(period: str) -> int | None:
    m = YYYY_MM_RE.match(period.strip())
    if not m:
        return None
    return int(m.group(1)) * 12 + (int(m.group(2)) - 1)


def _subtract_months_end_aligned(anchor: date, months: int) -> date:
    """Subtract `months` calendar months, snapping to month-end if `anchor` is month-end.

    Prevents 7-payslip / 13-payslip window bleed across 28/29/30/31-day boundaries
    (e.g., 2026-09-30 - 6m -> 2026-03-31, 2025-02-28 - 12m -> 2024-02-29).
    """
    prior = anchor - relativedelta(months=months)
    _, anchor_last = calendar.monthrange(anchor.year, anchor.month)
    if anchor.day == anchor_last:
        _, prior_last = calendar.monthrange(prior.year, prior.month)
        return date(prior.year, prior.month, prior_last)
    return prior


_GENERIC_EMPLOYER_IDS = frozenset({"employer_primary", "primary", ""})


def _effective_employer_key(entity_id: str, employer_name: str | None) -> str:
    clean_id = (entity_id or "").strip()
    if clean_id and clean_id not in _GENERIC_EMPLOYER_IDS:
        raw_slug = clean_id.removeprefix("emp_")
        normalized = _COMPANY_SUFFIX_RE.sub("", raw_slug.lower()).strip("_") or raw_slug.lower()
        return f"emp_{normalized[:48]}" if clean_id.startswith("emp_") else normalized[:48]
    return employer_entity_key(employer_name, default="employer_primary")


def _is_uk_country(country: str | None) -> bool:
    norm = re.sub(r"[^a-z]+", " ", (country or "UK").strip().lower()).strip()
    return norm in {"", "uk", "gb", "gbr", "united kingdom", "great britain", "england", "scotland", "wales", "northern ireland"}


def _human_employer_label(employer_name: str | None, fallback: str = "unnamed employer") -> str:
    clean = (employer_name or "").strip()
    return clean if clean else fallback


def _trim_monthly_window_cap(payslips: list[PayslipFact], max_distinct_months: int) -> list[PayslipFact]:
    """Keep at most `max_distinct_months` latest distinct YYYY-MM periods per employer.

    Blocks 13-payslip UK last-working-day shift inflation (e.g. Fri 2025-10-31 + Fri 2026-10-30
    inside a 12-month window) without touching weekly/4-weekly multi-payslip months.
    """
    by_emp: dict[str, set[int]] = {}
    for ps in payslips:
        pidx = _period_index(ps.period)
        if pidx is None:
            continue
        ekey = _effective_employer_key(ps.entity_id, ps.employer_name)
        by_emp.setdefault(ekey, set()).add(pidx)
    allowed_by_emp = {
        ekey: set(sorted(indices)[-max_distinct_months:])
        for ekey, indices in by_emp.items()
    }
    kept: list[PayslipFact] = []
    for ps in payslips:
        pidx = _period_index(ps.period)
        ekey = _effective_employer_key(ps.entity_id, ps.employer_name)
        if pidx is None or pidx in allowed_by_emp.get(ekey, set()):
            kept.append(ps)
    return kept


def _check_out_of_scope(case: CaseAuditInput, rules: dict[str, Any]) -> CheckFinding | None:
    reasons: list[str] = []
    fact_ids: list[str] = []

    # Strict allowlist: any unknown, mistyped, or unsupported category routes to manual triage
    if case.financial_category not in SUPPORTED_V1_CATEGORIES:
        reasons.append(
            f"Financial category '{case.financial_category}' is outside V1 allowlisted automated scope "
            f"{sorted(SUPPORTED_V1_CATEGORIES)}."
        )

    if case.employer_letter is not None and case.financial_category in CAT_A_ALL_CATS:
        fact_ids.append(case.employer_letter.fact_id)
        six_months_prior = case.target_app_date - relativedelta(
            months=int(rules["category_a_salaried"]["min_employment_months"])
        )
        if case.employer_letter.start_date > six_months_prior:
            reasons.append(
                f"Employment start date {case.employer_letter.start_date} is less than 6 months before "
                f"target application date {case.target_app_date} (switch category to Category B: cat_b_employment / cat_b_plus_d)."
            )

    if any(p.is_hourly_or_variable for p in case.payslips) and case.financial_category in CAT_A_SALARIED_CATS:
        fact_ids.extend(p.fact_id for p in case.payslips if p.is_hourly_or_variable)
        suggested = "cat_a_non_salaried_plus_d" if case.financial_category == "cat_a_plus_d" else "cat_a_non_salaried"
        reasons.append(
            f"Variable/hourly non-salaried pay flagged; switch category to Category A Non-Salaried ({suggested})."
        )

    # C-01: Non-UK or non-GBP employment (returning overseas sponsor para 13(c)/(d) or FX payroll para 1(f)) -> manual scope
    if case.financial_category in EMPLOYMENT_CATS:
        emp_letters_all = [*([case.employer_letter] if case.employer_letter else []), *case.previous_employer_letters]
        for el in emp_letters_all:
            if not _is_uk_country(el.employment_country) or el.currency_code.strip().upper() != "GBP":
                fact_ids.append(el.fact_id)
                reasons.append(
                    f"Non-UK or non-GBP employment on employer letter ({el.employer_name}: country='{el.employment_country}', "
                    f"currency='{el.currency_code}') requires manual assessment under Appendix FM-SE para 13(c)/(d) & para 1(f)."
                )
        for ps in case.payslips:
            if not _is_uk_country(ps.employment_country) or ps.currency_code.strip().upper() != "GBP":
                fact_ids.append(ps.fact_id)
                reasons.append(
                    f"Non-UK or non-GBP payslip ({ps.period}: country='{ps.employment_country}', "
                    f"currency='{ps.currency_code}') requires manual assessment under Appendix FM-SE para 13(c)/(d) & para 1(f)."
                )

    # C-05 / RT-MED-01: Weekly / fortnightly / 4-weekly pay under Cat A -> manual scope
    if case.financial_category in CAT_A_ALL_CATS and case.payslips:
        by_emp_period: dict[tuple[str, int], set[date]] = {}
        by_emp_dates: dict[str, set[date]] = {}
        for ps in case.payslips:
            pidx = _period_index(ps.period)
            ekey = _effective_employer_key(ps.entity_id, ps.employer_name)
            by_emp_dates.setdefault(ekey, set()).add(ps.pay_date)
            if pidx is not None:
                by_emp_period.setdefault((ekey, pidx), set()).add(ps.pay_date)
        multi_pay_periods = [p for p, dates in by_emp_period.items() if len(dates) >= 2]
        non_monthly_cadence = len(multi_pay_periods) >= 2
        if not non_monthly_cadence:
            for dset in by_emp_dates.values():
                ordered = sorted(dset)
                if len(ordered) >= 4:
                    gaps = [(b - a).days for a, b in itertools.pairwise(ordered)]
                    short_gaps = sum(1 for g in gaps if 1 <= g <= 28)
                    median_gap = sorted(gaps)[len(gaps) // 2]
                    if median_gap <= 28 and short_gaps >= max(3, (len(gaps) * 3 + 3) // 4):
                        non_monthly_cadence = True
                        break
        if non_monthly_cadence:
            fact_ids.extend(p.fact_id for p in case.payslips)
            reasons.append(
                "Weekly/fortnightly/4-weekly pay frequency detected (sub-monthly pay cadence); "
                "V1 automates monthly Category A payslips — calculate manually per Home Office Guidance v13.0 p. 30 Example (c)."
            )

    if not reasons:
        return None

    return CheckFinding(
        check_code="OUT_OF_SCOPE_TRIAGE",
        group="triage",
        status=CheckStatus.OUT_OF_SCOPE_MANUAL,
        formula_rendered=(
            "Automated Financial Scope == Cat A (salaried / non-salaried >= 6m), "
            "Cat B (employment < 6m / 12m history), and/or Cat D (cash savings >= 6m)"
        ),
        summary=" ".join(reasons) + " Documents remain sorted and bundled; complete financial calculation manually.",
        govuk_ref="Appendix FM-SE Category A / Category B / Category F-G",
        govuk_url=rules["primary_source_url"],
        rule_verified_date=rules["last_verified_date"],
        consumes_fact_types=["target_app_date", "financial_category", "employer_letter", "payslip"],
        input_fact_ids=sorted(set(fact_ids)),
        input_hash=_hash_inputs({
            "rule_pack_version": rules["rule_pack_version"],
            "target_app_date": case.target_app_date,
            "financial_category": case.financial_category,
            "fact_ids": sorted(set(fact_ids)),
            "reasons": reasons,
        }),
    )


def _check_28_day_freshness(case: CaseAuditInput, rules: dict[str, Any]) -> CheckFinding:
    max_days = int(rules["freshness_28_day"]["max_age_days"])
    breaches: list[str] = []
    advisory_notes: list[str] = []
    fact_ids: list[str] = []
    checked_dates: dict[str, str] = {}

    is_supported = case.financial_category in SUPPORTED_V1_CATEGORIES
    is_fy_category = case.financial_category in {"cat_f_self_employment", "cat_g_company_director"}
    needs_emp = case.financial_category in EMPLOYMENT_CATS
    needs_sav = case.financial_category in SAVINGS_CATS
    check_emp_docs = needs_emp or (not is_supported and not is_fy_category)
    check_sav_docs = needs_sav or (not is_supported and not is_fy_category)

    # C-07: Self-employment / company director evidence follows financial-year-end rules (para 13(e)), not 28-day employment freshness
    if is_fy_category:
        return CheckFinding(
            check_code="FRESHNESS_28_DAY",
            group="freshness_28_day",
            status=CheckStatus.NEEDS_REVIEW,
            formula_rendered="Category F / G uses last full financial year evidence (para 13(e)), not standard 28-day payslip freshness",
            summary=(
                f"Category '{case.financial_category}' relies on financial-year-end statements and HMRC/company filings "
                "(Appendix FM-SE para 7 / para 9 / para 13(e)); confirm ongoing trading/bank statement recency manually."
            ),
            govuk_ref=rules["freshness_28_day"]["govuk_ref"],
            govuk_url=rules["freshness_28_day"]["govuk_url"],
            rule_verified_date=rules["last_verified_date"],
            consumes_fact_types=["target_app_date", "financial_category"],
            input_fact_ids=[],
            input_hash=_hash_inputs({
                "rule_pack_version": rules["rule_pack_version"],
                "target_app_date": case.target_app_date,
                "financial_category": case.financial_category,
            }),
        )

    if check_emp_docs:
        # HIGH-03: In Category A, scope payslip freshness strictly to current-employer payslips (never let an unrelated employer mask stale payslips)
        freshness_payslips = list(case.payslips)
        if case.financial_category in CAT_A_ALL_CATS and case.employer_letter is not None:
            emp_key = _effective_employer_key(case.employer_letter.entity_id, case.employer_letter.employer_name)
            cur_ps = [
                p
                for p in freshness_payslips
                if p.pay_date >= case.employer_letter.start_date
                and (
                    _effective_employer_key(p.entity_id, p.employer_name) in _GENERIC_EMPLOYER_IDS
                    or emp_key in _GENERIC_EMPLOYER_IDS
                    or _effective_employer_key(p.entity_id, p.employer_name) == emp_key
                )
            ]
            freshness_payslips = cur_ps

        if freshness_payslips:
            latest_ps = max(freshness_payslips, key=lambda p: (p.pay_date, p.fact_id))
            fact_ids.append(latest_ps.fact_id)
            age = (case.target_app_date - latest_ps.pay_date).days
            checked_dates["latest_payslip"] = f"{latest_ps.pay_date} ({age}d)"
            if age > max_days or age < 0:
                breaches.append(f"Latest payslip ({latest_ps.pay_date}) is {age} days before target date (max {max_days}d).")
        elif needs_emp:
            breaches.append("No matching current-employer payslips provided for 28-day freshness check.")

        if case.bank_statements:
            # Check latest statement per unique bank account so a fresh primary account never hides a stale 2nd account
            by_acct: dict[tuple[str, str], list[BankStatementMetaFact]] = {}
            for b in case.bank_statements:
                acct_key = (b.bank_name.strip().lower(), b.account_last4.strip())
                by_acct.setdefault(acct_key, []).append(b)
            for idx, (_, group) in enumerate(sorted(by_acct.items()), start=1):
                latest_bs = max(group, key=lambda b: (b.statement_date, b.fact_id))
                fact_ids.append(latest_bs.fact_id)
                age = (case.target_app_date - latest_bs.statement_date).days
                key_label = "latest_bank_statement" if len(by_acct) == 1 else f"bank_statement_{idx}"
                checked_dates[key_label] = f"{latest_bs.statement_date} ({age}d)"
                if age > max_days or age < 0:
                    breaches.append(
                        f"Latest bank statement ({latest_bs.bank_name} ****{latest_bs.account_last4}, {latest_bs.statement_date}) "
                        f"is {age} days before target date (max {max_days}d)."
                    )
        elif needs_emp:
            breaches.append("No bank statements provided for 28-day freshness check.")

        if case.employer_letter is not None:
            fact_ids.append(case.employer_letter.fact_id)
            age = (case.target_app_date - case.employer_letter.letter_date).days
            checked_dates["employer_letter"] = f"{case.employer_letter.letter_date} ({age}d)"
            if age < 0:
                breaches.append(
                    f"Employer letter ({case.employer_letter.letter_date}) is future-dated ({age}d relative to {case.target_app_date})."
                )
            elif age > max_days:
                # C-07: para 1(l) applies strictly to period-ending documents; employer letter recency is Home Office best practice
                advisory_notes.append(
                    f"Employer letter ({case.employer_letter.letter_date}) is {age} days before target date (best practice <= {max_days}d)."
                )
        elif needs_emp:
            breaches.append("No employer letter provided for 28-day freshness check.")

    if check_sav_docs:
        if case.savings_account is not None:
            fact_ids.append(case.savings_account.fact_id)
            age = (case.target_app_date - case.savings_account.statement_date).days
            checked_dates["savings_statement"] = f"{case.savings_account.statement_date} ({age}d)"
            if age > max_days or age < 0:
                breaches.append(
                    f"Savings statement ({case.savings_account.bank_name} ****{case.savings_account.account_last4}, "
                    f"{case.savings_account.statement_date}) is {age} days before target date (max {max_days}d)."
                )
        elif needs_sav:
            breaches.append("No savings statement provided for 28-day freshness check.")

    if not checked_dates and not breaches and not advisory_notes:
        breaches.append("No specified financial documents provided for 28-day freshness check.")

    if breaches:
        status = CheckStatus.DISCREPANCY
        all_notes = [*breaches, *advisory_notes]
    elif advisory_notes:
        status = CheckStatus.NEEDS_REVIEW
        all_notes = advisory_notes
    else:
        status = CheckStatus.DATA_VERIFIED
        all_notes = []

    formula = f"(target_app_date [{case.target_app_date}] - latest_doc_date) <= {max_days} days | Checked: {checked_dates}"
    summary = " ".join(all_notes) if all_notes else f"All specified financial documents fall within {max_days} days of {case.target_app_date}."
    action = (
        "Please send updated copies dated within 28 days of submission: " + "; ".join(all_notes)
        if all_notes
        else None
    )

    return CheckFinding(
        check_code="FRESHNESS_28_DAY",
        group="freshness_28_day",
        status=status,
        formula_rendered=formula,
        summary=summary,
        govuk_ref=rules["freshness_28_day"]["govuk_ref"],
        govuk_url=rules["freshness_28_day"]["govuk_url"],
        rule_verified_date=rules["last_verified_date"],
        consumes_fact_types=["target_app_date", "financial_category", "payslip", "bank_statement", "savings_account", "employer_letter"],
        input_fact_ids=sorted(set(fact_ids)),
        input_hash=_hash_inputs({
            "rule_pack_version": rules["rule_pack_version"],
            "target_app_date": case.target_app_date,
            "financial_category": case.financial_category,
            "fact_ids": sorted(set(fact_ids)),
            "checked_dates": checked_dates,
            "breaches": breaches,
            "advisory_notes": advisory_notes,
        }),
        client_action_text=action,
    )


def _check_bank_authentication(case: CaseAuditInput, rules: dict[str, Any]) -> CheckFinding:
    flagged: list[str] = []
    fact_ids: list[str] = []

    is_supported = case.financial_category in SUPPORTED_V1_CATEGORIES
    needs_emp = case.financial_category in EMPLOYMENT_CATS
    needs_sav = case.financial_category in SAVINGS_CATS
    check_emp_stmts = needs_emp or not is_supported
    check_sav_stmts = needs_sav or not is_supported

    all_stmts: list[tuple[str, str, str, str, bool, bool, str]] = []
    if check_emp_stmts:
        all_stmts.extend(
            (b.fact_id, b.bank_name, b.account_last4, b.statement_format, b.is_stamped, b.has_bank_letter, b.account_holder_role)
            for b in case.bank_statements
        )
        if needs_emp and not case.bank_statements:
            flagged.append("No personal current-account bank statements provided to verify para 1(a)(v) authenticity.")
    if check_sav_stmts:
        if case.savings_account is not None:
            s = case.savings_account
            all_stmts.append((s.fact_id, s.bank_name, s.account_last4, s.statement_format, s.is_stamped, s.has_bank_letter, s.holder_role))
        elif needs_sav:
            flagged.append("No savings account statements provided to verify para 1(a)(v) authenticity.")

    if not all_stmts and not flagged:
        flagged.append("No bank or savings statements provided to verify para 1(a)(v) authenticity.")
    else:
        for fid, bank, last4, fmt, stamped, has_letter, holder_role in all_stmts:
            fact_ids.append(fid)
            if fmt != "official_stationery" and not (stamped or has_letter):
                flagged.append(
                    f"{bank} ****{last4} (format '{fmt}') has no official bank stationery, branch stamp, or bank authenticity letter."
                )
            # C-06: para 1(a)(iii) / para 2(c) — bank statements must be in the name of applicant/partner/joint (not third party)
            if holder_role == "third_party":
                flagged.append(
                    f"{bank} ****{last4} is held by a third party ('third_party'), which fails Appendix FM-SE para 1(a)(iii) / para 2(c)."
                )

    status = CheckStatus.DISCREPANCY if flagged else CheckStatus.DATA_VERIFIED
    action = (
        "Please ask your bank branch to stamp every page of your downloaded bank statements OR issue a short "
        "authenticity letter on official bank headed paper (" + "; ".join(flagged) + ")."
        if flagged
        else None
    )
    return CheckFinding(
        check_code="BANK_STATEMENT_AUTH_1AV",
        group="bank_authentication",
        status=status,
        formula_rendered="official_stationery OR (stamped_every_page OR headed_bank_letter) AND eligible account holder (para 1(a)(iii)/(v))",
        summary=" ".join(flagged) if flagged else "All provided bank statements meet para 1(a)(v) stationery/authentication format.",
        govuk_ref=rules["electronic_bank_statement"]["govuk_ref"],
        govuk_url=rules["electronic_bank_statement"]["govuk_url"],
        rule_verified_date=rules["last_verified_date"],
        consumes_fact_types=["financial_category", "bank_statement", "savings_account"],
        input_fact_ids=sorted(set(fact_ids)),
        input_hash=_hash_inputs({
            "rule_pack_version": rules["rule_pack_version"],
            "financial_category": case.financial_category,
            "stmts": sorted(all_stmts, key=lambda x: x[0]),
            "flagged": flagged,
        }),
        client_action_text=action,
    )


def _select_latest_consecutive_payslips(
    payslips: list[PayslipFact],
    required: int,
    *,
    target_app_date: date | None = None,
    max_age_days: int = 28,
) -> tuple[list[PayslipFact], list[str]]:
    """Return latest `required` distinct consecutive YYYY-MM payslips anchored to target_app_date & pay_date checks."""
    issues: list[str] = []
    by_idx: dict[int, list[PayslipFact]] = {}
    for ps in payslips:
        pidx = _period_index(ps.period)
        if pidx is None:
            issues.append(f"Invalid payslip period format '{ps.period}' (expected YYYY-MM).")
            continue
        by_idx.setdefault(pidx, []).append(ps)

    if not by_idx:
        return [], issues or [f"No valid payslips provided; {required} consecutive monthly payslips required."]

    latest_idx = max(by_idx)
    window_indices = list(range(latest_idx - required + 1, latest_idx + 1))
    window_set = set(window_indices)
    for pidx in window_indices:
        group = by_idx.get(pidx, [])
        if len(group) > 1:
            issues.append(f"Duplicate payslips found for period {group[0].period} ({len(group)} copies).")

    missing_periods = [f"{i // 12:04d}-{(i % 12) + 1:02d}" for i in window_indices if i not in by_idx]
    if missing_periods:
        issues.append(f"Missing consecutive monthly payslip(s) in latest {required}-month window: {', '.join(missing_periods)}.")
        selected = [by_idx[i][0] for i in sorted(i for i in by_idx if i in window_set)]
        return selected, issues

    selected = [by_idx[i][0] for i in window_indices]

    # HIGH-03: Anchor the 6-month Category A window strictly to target_app_date (para 13(a)(i) + para 1(l))
    if target_app_date is not None and selected:
        latest_ps = max(selected, key=lambda p: (p.pay_date, p.fact_id))
        age = (target_app_date - latest_ps.pay_date).days
        if age > max_age_days:
            issues.append(
                f"Latest relied-on payslip ({latest_ps.period}, paid {latest_ps.pay_date}) is {age} days before "
                f"target application date {target_app_date} (window is not anchored within {max_age_days} days)."
            )

    # MED-10: Cross-check pay_date against period month and consecutive monthly pay gaps
    for ps in selected:
        pidx = _period_index(ps.period)
        if pidx is not None:
            p_year, p_month = pidx // 12, (pidx % 12) + 1
            _, p_last = calendar.monthrange(p_year, p_month)
            period_start = date(p_year, p_month, 1)
            period_end = date(p_year, p_month, p_last)
            if ps.pay_date < (period_start - relativedelta(days=10)) or ps.pay_date > (period_end + relativedelta(days=35)):
                issues.append(
                    f"Payslip period {ps.period} has inconsistent pay_date {ps.pay_date} (outside expected monthly pay range)."
                )
    for prev_ps, cur_ps in itertools.pairwise(selected):
        gap_days = (cur_ps.pay_date - prev_ps.pay_date).days
        if gap_days <= 0 or gap_days > 45:
            issues.append(
                f"Non-monthly pay_date gap ({gap_days}d) between {prev_ps.period} ({prev_ps.pay_date}) "
                f"and {cur_ps.period} ({cur_ps.pay_date})."
            )

    return selected, issues


def _employer_letter_missing_fields(emp: EmployerLetterFact) -> list[str]:
    missing: list[str] = []
    if not emp.on_headed_paper:
        missing.append("official headed paper (para 1(bb)(ii) / best practice)")
    if emp.gross_annual_salary is None or emp.gross_annual_salary <= 0:
        missing.append("gross annual salary")
    if not (emp.period_at_current_salary or "").strip():
        missing.append("period paid at current salary level")
    if not (emp.employment_type or "").strip():
        missing.append("type of employment (permanent/fixed-term)")
    return missing


def _build_employer_letter_finding(
    case: CaseAuditInput,
    rules: dict[str, Any],
    group: str,
    relied_payslips: list[PayslipFact] | None = None,
) -> CheckFinding:
    """Appendix FM-SE para 2(b) mandatory 4-field employer letter check (supports previous letters in Cat B)."""
    cfg = rules["category_a_salaried"]
    emp = case.employer_letter
    prev_letters = case.previous_employer_letters if case.financial_category in CAT_B_CATS else []
    missing_notes: list[str] = []
    emp_ids: list[str] = []

    if emp is None:
        missing_notes.append("entire current employer confirmation letter")
    else:
        emp_ids.append(emp.fact_id)
        if not emp.is_current_employer:
            missing_notes.append(f"{emp.employer_name} letter is marked as non-current employer")
        cur_missing = _employer_letter_missing_fields(emp)
        if cur_missing:
            missing_notes.append(f"{emp.employer_name} missing: " + ", ".join(cur_missing))

    covered_keys: set[str] = set()
    if emp is not None:
        covered_keys.add(_effective_employer_key(emp.entity_id, emp.employer_name))
    for prev in prev_letters:
        emp_ids.append(prev.fact_id)
        covered_keys.add(_effective_employer_key(prev.entity_id, prev.employer_name))
        prev_missing = _employer_letter_missing_fields(prev)
        if prev_missing:
            missing_notes.append(f"Previous employer {prev.employer_name} missing: " + ", ".join(prev_missing))

    # Appendix FM-SE para 2(b): in Cat B, every employer whose payslips are relied upon needs a confirmation letter
    unattributed_notes: list[str] = []
    relied_list = list(relied_payslips or ())
    if case.financial_category in CAT_B_CATS and relied_list:
        relied_emp_keys: dict[str, str] = {}
        named_periods: set[str] = set()
        for ps in relied_list:
            ekey = _effective_employer_key(ps.entity_id, ps.employer_name)
            if ekey not in _GENERIC_EMPLOYER_IDS:
                named_periods.add(ps.period)
        unnamed_prev_count = 0
        unnamed_concurrent_count = 0
        unnamed_post_start_count = 0
        for ps in relied_list:
            ekey = _effective_employer_key(ps.entity_id, ps.employer_name)
            if ekey in _GENERIC_EMPLOYER_IDS:
                # HIGH-06 / RT-HIGH-05: Unnamed payslips cannot silently skip para 2(b) employer letter checks!
                if emp is None or ps.pay_date < emp.start_date:
                    unnamed_prev_count += 1
                elif ps.period in named_periods:
                    unnamed_concurrent_count += 1
                else:
                    unnamed_post_start_count += 1
            else:
                relied_emp_keys.setdefault(ekey, _human_employer_label(ps.employer_name, "previous employer"))
        for ekey, label in sorted(relied_emp_keys.items()):
            if ekey not in covered_keys:
                missing_notes.append(f"missing employer confirmation letter for '{label}' (para 2(b))")
        if unnamed_prev_count > 0:
            missing_notes.append(
                f"missing employer confirmation letter for {unnamed_prev_count} unnamed previous-employer payslip(s) (para 2(b))"
            )
        if unnamed_concurrent_count > 0:
            missing_notes.append(
                f"missing employer confirmation letter for {unnamed_concurrent_count} unnamed concurrent-employer payslip(s) overlapping named employment periods (para 2(b))"
            )
        if unnamed_post_start_count > 0:
            unattributed_notes.append(
                f"{unnamed_post_start_count} relied-on Category B payslip(s) have no employer name; confirm whether they belong to the current employer or require a separate para 2(b) letter."
            )

    if missing_notes:
        status = CheckStatus.DISCREPANCY
        summary = "Employer letter(s) incomplete — " + "; ".join(missing_notes) + "."
        action = (
            "Please ask the relevant employer(s) to reissue the employment letter on headed paper including: "
            + "; ".join(missing_notes)
            + "."
        )
    elif unattributed_notes:
        status = CheckStatus.NEEDS_REVIEW
        summary = " ".join(unattributed_notes)
        action = None
    elif prev_letters:
        status = CheckStatus.DATA_VERIFIED
        names = ", ".join([emp.employer_name, *(p.employer_name for p in prev_letters)]) if emp else ""
        summary = f"All {1 + len(prev_letters)} employer letters ({names}) contain all 4 mandatory para 2(b) items."
        action = None
    else:
        status = CheckStatus.DATA_VERIFIED
        summary = f"Employer letter from {emp.employer_name} contains all 4 mandatory para 2(b) items." if emp else ""
        action = None

    relied_ids = [p.fact_id for p in relied_list]
    return CheckFinding(
        check_code="CAT_A_EMPLOYER_LETTER_2B",
        group=group,
        status=status,
        formula_rendered="4 mandatory fields: employment & gross salary, start date/length, period at current level, employment type",
        summary=summary,
        govuk_ref=cfg["govuk_ref_employer_letter"],
        govuk_url=rules["primary_source_url"],
        rule_verified_date=rules["last_verified_date"],
        consumes_fact_types=["employer_letter", "payslip", "financial_category"],
        input_fact_ids=sorted(set(emp_ids + relied_ids)),
        input_hash=_hash_inputs({
            "financial_category": case.financial_category,
            "emp": emp.model_dump() if emp else None,
            "prev_emps": [p.model_dump() for p in sorted(prev_letters, key=lambda x: x.fact_id)],
            "relied_payslips": [
                {
                    "fact_id": p.fact_id,
                    "entity_id": p.entity_id,
                    "employer_name": p.employer_name,
                    "period": p.period,
                    "pay_date": p.pay_date,
                }
                for p in sorted(relied_list, key=lambda x: x.fact_id)
            ],
        }),
        client_action_text=action,
    )


def _build_payslip_bank_match_finding(
    case: CaseAuditInput,
    rules: dict[str, Any],
    target_payslips: list[PayslipFact],
    group: str,
) -> CheckFinding:
    """Appendix FM-SE para 2(c) net payslip <-> personal bank credit reconciliation (shared across Cat A & Cat B)."""
    cfg = rules["category_a_salaried"]
    tol = Decimal(cfg["bank_credit_tolerance_gbp"])
    lag_min = int(cfg["bank_credit_lag_days_min"])
    lag_max = int(cfg["bank_credit_lag_days_max"])
    unmatched: list[str] = []
    used_credit_ids: set[str] = set()
    ps_ids = [p.fact_id for p in case.payslips]
    credit_ids = [c.fact_id for c in case.bank_credits]
    stmt_ids = [b.fact_id for b in case.bank_statements]

    # RT-HIGH-06: Appendix FM-SE para 2(c) requires salary to be paid into an account in the EARNER'S name or JOINT names
    if target_payslips and case.bank_statements:
        stmt_roles = {b.account_holder_role.strip().lower() for b in case.bank_statements}
        earner_roles = {p.earner.strip().lower() for p in target_payslips if p.earner.strip().lower() in ("partner", "applicant")}
        if case.application_type.strip().upper() == "ENTRY CLEARANCE" and stmt_roles == {"applicant"}:
            unmatched.append(
                "Entry Clearance salary deposits are reconciled only to an 'applicant' sole bank account; "
                "Appendix FM-SE para 2(c) requires the UK sponsor/earner's own or joint personal bank account."
            )
        elif earner_roles == {"partner"} and stmt_roles == {"applicant"}:
            unmatched.append(
                "Partner's salary payslips cannot be verified solely against an applicant's sole bank account "
                "(Appendix FM-SE para 2(c) requires the earner's own or joint account)."
            )
        elif earner_roles == {"applicant"} and stmt_roles == {"partner"}:
            unmatched.append(
                "Applicant's salary payslips cannot be verified solely against a partner's sole bank account "
                "(Appendix FM-SE para 2(c) requires the earner's own or joint account)."
            )

    if not target_payslips:
        unmatched.append("No payslips available to reconcile against bank salary deposits.")
    else:
        # Filter out post-application deposits and sort deterministically so input order never changes results
        eligible_credits = sorted(
            (cr for cr in case.bank_credits if cr.tx_date <= case.target_app_date),
            key=lambda c: (c.tx_date, c.amount, c.fact_id),
        )
        ordered_payslips = sorted(target_payslips, key=lambda p: (p.pay_date, p.period, p.fact_id))
        for ps in ordered_payslips:
            if ps.payslip_format == "electronic_unauthenticated":
                unmatched.append(
                    f"Payslip {ps.period} ({ps.pay_date}) is an unauthenticated electronic copy without employer verification (Appendix FM-SE para 1(bb))."
                )
            candidates = [
                cr
                for cr in eligible_credits
                if cr.fact_id not in used_credit_ids
                and lag_min <= (cr.tx_date - ps.pay_date).days <= lag_max
                and abs(cr.amount - ps.net) <= tol
            ]
            if candidates:
                best = min(candidates, key=lambda c: (abs((c.tx_date - ps.pay_date).days), c.tx_date, c.fact_id))
                used_credit_ids.add(best.fact_id)
            else:
                near = [
                    cr
                    for cr in eligible_credits
                    if cr.fact_id not in used_credit_ids
                    and lag_min <= (cr.tx_date - ps.pay_date).days <= lag_max
                ]
                if near:
                    unmatched.append(
                        f"Payslip {ps.period} net GBP {ps.net:,.2f} ({ps.pay_date}) did not match bank credit GBP {near[0].amount:,.2f} ({near[0].tx_date})."
                    )
                else:
                    unmatched.append(
                        f"Payslip {ps.period} net GBP {ps.net:,.2f} ({ps.pay_date}) has no matching bank deposit within {lag_min}..+{lag_max} days."
                    )

    return CheckFinding(
        check_code="CAT_A_PAYSLIP_BANK_MATCH",
        group=group,
        status=CheckStatus.DISCREPANCY if unmatched else CheckStatus.DATA_VERIFIED,
        formula_rendered=f"Every payslip net == bank credit (+/- GBP {tol}) within {lag_min}..+{lag_max} days",
        summary=" ".join(unmatched) if unmatched else f"All {len(target_payslips)} payslip net amounts matched exact bank credits.",
        govuk_ref="Appendix FM-SE para 2(c)",
        govuk_url=rules["primary_source_url"],
        rule_verified_date=rules["last_verified_date"],
        consumes_fact_types=["financial_category", "target_app_date", "payslip", "bank_credit", "bank_statement"],
        input_fact_ids=sorted(set(ps_ids + credit_ids + stmt_ids)),
        input_hash=_hash_inputs({
            "financial_category": case.financial_category,
            "application_type": case.application_type.strip().upper(),
            "target_app_date": case.target_app_date,
            "target_payslip_ids": sorted(p.fact_id for p in target_payslips),
            "payslips": [p.model_dump() for p in sorted(case.payslips, key=lambda p: p.fact_id)],
            "credits": [c.model_dump() for c in sorted(case.bank_credits, key=lambda c: c.fact_id)],
            "stmt_roles": sorted((b.fact_id, b.account_holder_role) for b in case.bank_statements),
        }),
        client_action_text=(
            "Please clarify or provide the missing bank pages for these salary deposit mismatches: " + "; ".join(unmatched)
            if unmatched
            else None
        ),
    )


def _check_cat_a(case: CaseAuditInput, rules: dict[str, Any]) -> tuple[list[CheckFinding], Decimal]:
    is_non_salaried = case.financial_category in CAT_A_NON_SALARIED_CATS
    cfg = rules["category_a_non_salaried"] if is_non_salaried else rules["category_a_salaried"]
    check_code = "CAT_A_NON_SALARIED_CALC_13A" if is_non_salaried else "CAT_A_SALARIED_CALC_13A"
    findings: list[CheckFinding] = [_build_employer_letter_finding(case, rules, group="financial_cat_a")]
    qualifying_annual = Decimal("0.00")

    # 2. Cat A consecutive 6 months calculation (para 13(a)(i) salaried OR para 13(a)(i), 18(d) & 18(e) non-salaried)
    req_count = int(cfg["required_consecutive_payslips"])
    max_age_days = int(rules["freshness_28_day"]["max_age_days"])
    emp = case.employer_letter
    ps_ids = sorted({*(p.fact_id for p in case.payslips), *([emp.fact_id] if emp is not None else [])})
    app_norm = case.application_type.strip().upper()
    is_entry_clearance = app_norm == "ENTRY CLEARANCE"

    future_issues = [
        f"Payslip {p.period} ({p.pay_date}) is dated after target application date {case.target_app_date}."
        for p in case.payslips
        if p.pay_date > case.target_app_date
    ]
    earner_issues: list[str] = []
    if is_entry_clearance and emp is not None and emp.earner.strip().lower() == "applicant":
        earner_issues.append(
            "Entry Clearance applicant's own employment income cannot be counted under Appendix FM E-ECP.3.2(a) & FM-SE para 1(c); "
            "only the UK partner's specified employment counts."
        )

    eligible_payslips: list[PayslipFact] = []
    excluded_applicant_ec = 0
    for p in case.payslips:
        if p.pay_date > case.target_app_date:
            continue
        if is_entry_clearance and p.earner.strip().lower() == "applicant":
            excluded_applicant_ec += 1
            continue
        eligible_payslips.append(p)
    if excluded_applicant_ec > 0:
        earner_issues.append(
            f"Excluded {excluded_applicant_ec} Entry Clearance applicant payslip(s): applicant employment income "
            "cannot be counted for Entry Clearance under Appendix FM E-ECP.3.2(a) & FM-SE para 1(c)."
        )

    # Appendix FM-SE para 13(a)(i): Category A requires 6 months strictly with the SAME current employer
    excluded_other_emp = 0
    mixed_emp_without_letter = False
    if emp is not None:
        emp_key = _effective_employer_key(emp.entity_id, emp.employer_name)
        filtered_cat_a: list[PayslipFact] = []
        for p in eligible_payslips:
            if p.pay_date < emp.start_date:
                excluded_other_emp += 1
                continue
            p_key = _effective_employer_key(p.entity_id, p.employer_name)
            if p_key not in _GENERIC_EMPLOYER_IDS and emp_key not in _GENERIC_EMPLOYER_IDS and p_key != emp_key:
                excluded_other_emp += 1
                continue
            filtered_cat_a.append(p)
        eligible_payslips = filtered_cat_a
    else:
        # RT-MED-06: Even when employer_letter is missing, mixed employers across payslips cannot certify Cat A!
        non_generic_keys = {
            _effective_employer_key(p.entity_id, p.employer_name)
            for p in eligible_payslips
            if _effective_employer_key(p.entity_id, p.employer_name) not in _GENERIC_EMPLOYER_IDS
        }
        if len(non_generic_keys) >= 2:
            mixed_emp_without_letter = True

    window_payslips, seq_issues = _select_latest_consecutive_payslips(
        eligible_payslips,
        req_count,
        target_app_date=case.target_app_date,
        max_age_days=max_age_days,
    )
    if mixed_emp_without_letter:
        seq_issues = [
            "Payslips span multiple distinct employers with no current employer letter; Category A requires 6 consecutive months with the SAME current employer.",
            *seq_issues,
        ]
    if not eligible_payslips and excluded_other_emp > 0:
        seq_issues = [
            (
                f"{excluded_other_emp} payslip(s) from a different employer (or before current start date) were excluded; "
                f"{req_count} consecutive monthly payslips from the current employer are required."
            )
        ]
    seq_issues = [*earner_issues, *future_issues, *seq_issues]

    # LOW-03: Include employer_letter in Cat A input_hash so DAG invalidation catches employer changes
    cat_a_hash = _hash_inputs({
        "financial_category": case.financial_category,
        "application_type": app_norm,
        "target_app_date": case.target_app_date,
        "emp": emp.model_dump() if emp else None,
        "payslips": [p.model_dump() for p in sorted(case.payslips, key=lambda p: p.fact_id)],
        "threshold": case.threshold.model_dump(),
    })

    if seq_issues or len(window_payslips) < req_count:
        findings.append(
            CheckFinding(
                check_code=check_code,
                group="financial_cat_a",
                status=CheckStatus.DISCREPANCY,
                formula_rendered=f"Requires {req_count} distinct consecutive YYYY-MM payslips",
                summary=" ".join(seq_issues) if seq_issues else f"Only {len(window_payslips)} payslip(s) provided; {req_count} consecutive monthly payslips required.",
                govuk_ref=cfg["govuk_ref_calculation"],
                govuk_url=rules["primary_source_url"],
                rule_verified_date=rules["last_verified_date"],
                consumes_fact_types=["financial_category", "target_app_date", "employer_letter", "payslip", "threshold"],
                input_fact_ids=ps_ids,
                input_hash=cat_a_hash,
                client_action_text="Please provide all 6 distinct consecutive monthly payslips from the current qualifying employer covering the 6 months before submission.",
            )
        )
    else:
        threshold = case.threshold.amount
        composition_note = ""
        if is_non_salaried:
            sum_6m = sum((p.gross for p in window_payslips), Decimal("0.00"))
            annual_exact = (sum_6m * Decimal(12)) / Decimal(6)
            qualifying_annual = _q2_down(annual_exact)
            formula = f"(sum(6m_gross) [GBP {sum_6m:,.2f}] / 6) x 12 = GBP {qualifying_annual:,.2f} vs threshold GBP {threshold:,.2f}"
            detail_prefix = f"6-month non-salaried gross total (GBP {sum_6m:,.2f} / 6 x 12) = GBP {qualifying_annual:,.2f}"
        else:
            lowest_ps = min(window_payslips, key=lambda p: p.gross)
            annual_exact = lowest_ps.gross * Decimal(12)
            qualifying_annual = _q2_down(annual_exact)
            formula = f"min(latest_6_consecutive_gross) [GBP {lowest_ps.gross:,.2f}] x 12 = GBP {qualifying_annual:,.2f} vs threshold GBP {threshold:,.2f}"
            detail_prefix = f"Lowest monthly gross across 6 consecutive months (GBP {lowest_ps.gross:,.2f} in {lowest_ps.period}) x 12 = GBP {qualifying_annual:,.2f}"
            # C-04: Flag when payslip gross exceeds employer letter basic salary (possible para 18(a)-(c) overtime/allowances)
            if emp is not None and emp.gross_annual_salary is not None and qualifying_annual > emp.gross_annual_salary:
                composition_note = (
                    f" Note: payslip-implied annual gross (GBP {qualifying_annual:,.2f}) exceeds employer letter salary "
                    f"(GBP {emp.gross_annual_salary:,.2f}); verify overtime averaging / para 18(c) allowance exclusions & 30% cap."
                )

        # RT-CRIT-03: Entry Clearance employment must belong to UK partner; fail closed to NEEDS_REVIEW when earner == 'unknown'
        if is_entry_clearance and (
            (emp is not None and emp.earner.strip().lower() == "unknown")
            or any(p.earner.strip().lower() == "unknown" for p in window_payslips)
        ):
            composition_note += (
                " Entry Clearance earner is unspecified ('unknown'); confirm all relied-on employment belongs to "
                "the UK partner/sponsor (Appendix FM E-ECP.3.2(a) & FM-SE para 1(c))."
            )

        meets_alone = annual_exact >= threshold
        shortfall = max(Decimal("0.00"), _q2_up(threshold - qualifying_annual))

        if meets_alone and not composition_note:
            status = CheckStatus.DATA_VERIFIED
            summary = f"{detail_prefix} (>= GBP {threshold:,.2f})."
            action = None
        elif meets_alone and composition_note:
            status = CheckStatus.NEEDS_REVIEW
            summary = f"{detail_prefix} (>= GBP {threshold:,.2f}).{composition_note}"
            action = None
        elif case.financial_category in COMBINED_WITH_D_CATS:
            status = CheckStatus.NEEDS_REVIEW
            summary = f"Cat A qualifying income GBP {qualifying_annual:,.2f} leaves GBP {shortfall:,.2f} shortfall to bridge with Cat D savings."
            action = None
        else:
            status = CheckStatus.DISCREPANCY
            summary = f"{detail_prefix} is GBP {shortfall:,.2f} below GBP {threshold:,.2f}."
            if is_entry_clearance:
                action = (
                    f"Computed Category A income (GBP {qualifying_annual:,.2f}) falls GBP {shortfall:,.2f} below the "
                    f"GBP {threshold:,.2f} Entry Clearance threshold; confirm whether Category D cash savings apply."
                )
            else:
                action = (
                    f"Computed Category A income (GBP {qualifying_annual:,.2f}) falls GBP {shortfall:,.2f} below the "
                    f"GBP {threshold:,.2f} threshold; confirm whether transitional threshold (E-LTRP.3.5-3.8) or cash savings apply."
                )

        findings.append(
            CheckFinding(
                check_code=check_code,
                group="financial_cat_a",
                status=status,
                formula_rendered=formula,
                summary=summary,
                govuk_ref=cfg["govuk_ref_calculation"],
                govuk_url=rules["primary_source_url"],
                rule_verified_date=rules["last_verified_date"],
                consumes_fact_types=["financial_category", "target_app_date", "employer_letter", "payslip", "threshold"],
                input_fact_ids=ps_ids,
                input_hash=cat_a_hash,
                client_action_text=action,
            )
        )

    # RT-MED-01: Reconcile ALL eligible payslips inside the window periods (do not drop extra/duplicate payslips)
    win_periods = {p.period for p in window_payslips}
    reconcile_payslips = [p for p in eligible_payslips if p.period in win_periods] or window_payslips
    findings.append(_build_payslip_bank_match_finding(case, rules, reconcile_payslips, group="financial_cat_a"))
    return findings, qualifying_annual


def _check_cat_b(case: CaseAuditInput, rules: dict[str, Any]) -> tuple[list[CheckFinding], Decimal]:
    """Appendix FM-SE Category B (para 13(b)(i), para 15(a)-(b) & para 18(f)): TWO mandatory limbs.

    - Part 1 (para 13(b)(i) & 15(a), current annualised income at date of application): CAN be bridged with Cat D (`cat_b_plus_d`).
      * Salaried: employer letter's gross annual salary at date of application corroborated by latest payslip.
      * Non-salaried (para 18(f)(aa)-(bb) & Home Office Guidance v13.0 p. 32/34): total current-employer gross over
        period held (capped at 6m if held >= 6m) / months held x 12 (or period gross x 12 if held <= 1m).
    - Part 2 (para 15(b)(i), actual gross pay across ALL employers in half-open prior 12 months):
      CANNOT be bridged by Category D (para 15(b)(iv))!
    """
    cfg_b = rules["category_b_employment"]
    window_months = int(cfg_b["historic_window_months"])
    part1_months = int(cfg_b["part1_non_salaried_months"])
    salary_tol = Decimal(str(cfg_b["part1_salary_tolerance_ratio"]))
    twelve_months_prior = _subtract_months_end_aligned(case.target_app_date, window_months)
    six_months_prior = _subtract_months_end_aligned(case.target_app_date, part1_months)
    threshold = case.threshold.amount

    emp = case.employer_letter
    part1_qualifying = Decimal("0.00")

    # Half-open end-aligned 12m window (twelve_months_prior, target_app_date] + 12-month cap per employer
    # prevents 13-payslip month-end, post-leap-year, and UK last-working-day payday bleed.
    is_entry_clearance = case.application_type.strip().upper() == "ENTRY CLEARANCE"
    historic_payslips: list[PayslipFact] = []
    duplicate_payslips: list[PayslipFact] = []
    part2_issues: list[str] = []
    part2_review_notes: list[str] = []
    seen_keys: set[tuple[str, int, date]] = set()
    seen_amount_periods: set[tuple[int, date, Decimal, Decimal]] = set()
    excluded_applicant_ec = 0
    for ps in sorted(case.payslips, key=lambda p: (p.pay_date, p.entity_id, p.fact_id)):
        if ps.pay_date > case.target_app_date:
            part2_issues.append(
                f"Payslip {ps.period} ({ps.pay_date}) is dated after target application date {case.target_app_date}."
            )
            continue
        if is_entry_clearance and ps.earner.strip().lower() == "applicant":
            excluded_applicant_ec += 1
            continue
        if ps.pay_date <= twelve_months_prior:
            continue
        pidx = _period_index(ps.period)
        if pidx is None:
            part2_issues.append(
                f"Payslip '{ps.fact_id}' has invalid period format '{ps.period}' (strict YYYY-MM required for Category B)."
            )
            continue
        eff_key = _effective_employer_key(ps.entity_id, ps.employer_name)
        key = (eff_key, pidx, ps.pay_date)
        if key in seen_keys:
            duplicate_payslips.append(ps)
            emp_label = _human_employer_label(ps.employer_name, "employer")
            part2_issues.append(
                f"Duplicate payslip detected for '{emp_label}' period {ps.period} ({ps.pay_date}); remove duplicate before calculation."
            )
            continue
        # Catch same-period, same-pay_date, same-gross, same-net cross-file duplicates under differing employer strings
        amt_key = (pidx, ps.pay_date, ps.gross, ps.net)
        if amt_key in seen_amount_periods:
            part2_review_notes.append(
                f"Possible duplicate payslip across files for period {ps.period} ({ps.pay_date}, gross GBP {ps.gross:,.2f}, net GBP {ps.net:,.2f}); verify distinct employers."
            )
        seen_keys.add(key)
        seen_amount_periods.add(amt_key)
        historic_payslips.append(ps)
    if excluded_applicant_ec > 0:
        part2_issues.append(
            f"Excluded {excluded_applicant_ec} Entry Clearance applicant payslip(s): applicant employment income "
            "cannot count for Entry Clearance under Appendix FM E-ECP.3.2(a) & FM-SE para 1(c)."
        )

    historic_payslips = _trim_monthly_window_cap(historic_payslips, window_months)
    findings: list[CheckFinding] = [
        _build_employer_letter_finding(case, rules, group="financial_cat_b", relied_payslips=historic_payslips)
    ]

    # Strict current-employer payslip selection (never silently pulls previous employer's post-start final payslip)
    if emp is not None:
        emp_key = _effective_employer_key(emp.entity_id, emp.employer_name)

        def _matches_current_emp(p: PayslipFact) -> bool:
            if p.pay_date < emp.start_date:
                return False
            p_key = _effective_employer_key(p.entity_id, p.employer_name)
            if p_key not in _GENERIC_EMPLOYER_IDS and emp_key not in _GENERIC_EMPLOYER_IDS:
                return p_key == emp_key
            return True

        current_payslips = [p for p in historic_payslips if _matches_current_emp(p)]
        current_dup_payslips = [p for p in duplicate_payslips if _matches_current_emp(p)]
    else:
        current_payslips = [p for p in historic_payslips if p.pay_date > six_months_prior]
        current_dup_payslips = [p for p in duplicate_payslips if p.pay_date > six_months_prior]

    # --- Part 1: Current Annualised Level at Application Date (para 13(b)(i)) ---
    emp_is_applicant_ec = is_entry_clearance and emp is not None and emp.earner.strip().lower() == "applicant"
    if emp_is_applicant_ec:
        part2_issues.append(
            "Entry Clearance current employer letter belongs to 'applicant'; applicant employment income cannot count "
            "for Entry Clearance under Appendix FM E-ECP.3.2(a) & FM-SE para 1(c)."
        )
    if is_entry_clearance and any(p.earner.strip().lower() == "unknown" for p in historic_payslips):
        part2_review_notes.append(
            "Entry Clearance earner is unspecified ('unknown') on relied-on payslip(s); confirm all relied-on "
            "employment belongs to the UK partner/sponsor (Appendix FM E-ECP.3.2(a) & FM-SE para 1(c))."
        )

    part1_ids = sorted({
        *([emp.fact_id] if emp else []),
        *(p.fact_id for p in current_payslips),
        *(p.fact_id for p in current_dup_payslips),
    })
    part1_hash = _hash_inputs({
        "financial_category": case.financial_category,
        "application_type": case.application_type.strip().upper(),
        "target_app_date": case.target_app_date,
        "emp": emp.model_dump() if emp else None,
        "current_payslips": [p.model_dump() for p in sorted(current_payslips, key=lambda p: p.fact_id)],
        "current_duplicates": [p.model_dump() for p in sorted(current_dup_payslips, key=lambda p: p.fact_id)],
        "threshold": case.threshold.model_dump(),
    })

    part1_cat_d_note: str | None = None
    if emp is None or emp_is_applicant_ec or not current_payslips or current_dup_payslips:
        p1_blockers: list[str] = []
        if emp is None:
            p1_blockers.append("missing current employer confirmation letter")
        if emp_is_applicant_ec:
            p1_blockers.append(
                "Entry Clearance current employer letter belongs to applicant (only UK sponsor/partner employment counts under E-ECP.3.2(a) & FM-SE para 1(c))"
            )
        if not current_payslips:
            p1_blockers.append("missing at least one payslip from current employment")
        if current_dup_payslips:
            p1_blockers.append(
                f"{len(current_dup_payslips)} duplicate current-employer payslip(s) detected; resolve duplicates first"
            )
        findings.append(
            CheckFinding(
                check_code="CAT_B_PART1_CURRENT_13B",
                group="financial_cat_b",
                status=CheckStatus.DISCREPANCY,
                formula_rendered="Category B Part 1 requires current employer letter + deduplicated current employment payslip(s)",
                summary="Category B Part 1 blocked — " + "; ".join(p1_blockers) + ".",
                govuk_ref=cfg_b["govuk_ref_part1"],
                govuk_url=rules["primary_source_url"],
                rule_verified_date=rules["last_verified_date"],
                consumes_fact_types=["financial_category", "target_app_date", "employer_letter", "payslip", "threshold"],
                input_fact_ids=part1_ids,
                input_hash=part1_hash,
                client_action_text="Please provide the current employer letter and deduplicated payslips from your current employer.",
            )
        )
    else:
        is_current_non_salaried = any(p.is_hourly_or_variable for p in current_payslips)
        # End-aligned half-open 6m window + 6-month cap prevents 7-payslip month-end/payday inflation
        recent_6m_current = _trim_monthly_window_cap(
            [p for p in current_payslips if p.pay_date > six_months_prior],
            part1_months,
        )
        reconciliation_note = ""

        if is_current_non_salaried:
            sum_cur = sum((p.gross for p in recent_6m_current), Decimal("0.00"))
            # Statutory para 18(f)(aa)-(bb) & Home Office Guidance v13.0 p. 32 & p. 34 Example (c):
            # - Held >= 6 months (variable worker under Cat B): divide by 6 x 12 (includes £0 months).
            # - Held < 6 months: annualise strictly over elapsed days held (sum / days_held x 365),
            #   avoiding integer-month truncation false passes AND <1-month / partial-month false failures.
            if emp.start_date <= six_months_prior:
                part1_exact = (sum_cur * Decimal(12)) / Decimal(part1_months)
                part1_qualifying = _q2_down(part1_exact)
                p1_formula = (
                    f"Non-salaried para 18(f)(bb): (sum(current_{part1_months}m_gross) [GBP {sum_cur:,.2f}] / {part1_months}) x 12 "
                    f"= GBP {part1_qualifying:,.2f} vs threshold GBP {threshold:,.2f}"
                )
                p1_detail = (
                    f"Category B Part 1 (non-salaried para 18(f)(bb), >={part1_months}m held): "
                    f"GBP {sum_cur:,.2f} / {part1_months} x 12 = GBP {part1_qualifying:,.2f}"
                )
            else:
                days_held = (case.target_app_date - emp.start_date).days
                one_month_prior = _subtract_months_end_aligned(case.target_app_date, 1)
                sub_ref = "para 18(f)(aa)" if emp.start_date >= one_month_prior else "para 18(f)(bb)"
                if days_held <= 0:
                    part1_exact = Decimal("0.00")
                    part1_qualifying = Decimal("0.00")
                    p1_formula = f"Non-salaried {sub_ref}: invalid employment duration ({days_held}d before target date)"
                    p1_detail = "Category B Part 1 (non-salaried): employment start date is on or after target application date"
                else:
                    part1_exact = (sum_cur * Decimal(365)) / Decimal(days_held)
                    part1_qualifying = _q2_down(part1_exact)
                    p1_formula = (
                        f"Non-salaried {sub_ref}: (sum(current_{days_held}d_gross) [GBP {sum_cur:,.2f}] / {days_held}d) x 365 "
                        f"= GBP {part1_qualifying:,.2f} vs threshold GBP {threshold:,.2f}"
                    )
                    p1_detail = (
                        f"Category B Part 1 (non-salaried {sub_ref}, {days_held}d held): "
                        f"GBP {sum_cur:,.2f} / {days_held}d x 365 = GBP {part1_qualifying:,.2f}"
                    )
        else:
            # Statutory para 13(b)(i): salaried gross annual salary AS IT WAS AT THE DATE OF APPLICATION
            # Corroborated against the latest current-employer payslip (handles mid-month starters & recent pay rises!)
            latest_cur = max(current_payslips, key=lambda p: (p.pay_date, p.fact_id))
            latest_annual = latest_cur.gross * Decimal(12)
            if emp.gross_annual_salary is not None:
                part1_exact = emp.gross_annual_salary
                part1_qualifying = _q2_down(part1_exact)
                p1_formula = (
                    f"para 13(b)(i) salary at application date [GBP {part1_qualifying:,.2f}] "
                    f"(latest payslip {latest_cur.period}: GBP {latest_cur.gross:,.2f} x 12 = GBP {_q2_down(latest_annual):,.2f}) "
                    f"vs threshold GBP {threshold:,.2f}"
                )
                p1_detail = f"Category B Part 1 (current salaried level): GBP {part1_qualifying:,.2f}"
                if (
                    latest_annual < (emp.gross_annual_salary * salary_tol)
                    or (latest_annual < threshold and emp.gross_annual_salary >= threshold)
                    or (case.financial_category == "cat_b_plus_d" and latest_annual < emp.gross_annual_salary)
                ):
                    reconciliation_note = (
                        f" Note: latest current payslip ({latest_cur.period}, GBP {latest_cur.gross:,.2f} x 12 = GBP {_q2_down(latest_annual):,.2f}) "
                        f"is below employer letter salary GBP {part1_qualifying:,.2f}"
                        + (f" and below threshold GBP {threshold:,.2f}" if latest_annual < threshold else "")
                        + "; verify pro-rata start, unpaid leave, or current salary level."
                    )
                    if case.financial_category == "cat_b_plus_d" and latest_annual < emp.gross_annual_salary:
                        part1_cat_d_note = (
                            f"Latest current payslip annualised (GBP {_q2_down(latest_annual):,.2f}) is below employer letter salary "
                            f"(GBP {part1_qualifying:,.2f}); confirm whether a higher Category D savings floor is needed."
                        )
            else:
                part1_exact = latest_annual
                part1_qualifying = _q2_down(part1_exact)
                p1_formula = (
                    f"latest_current_monthly [GBP {latest_cur.gross:,.2f} in {latest_cur.period}] x 12 "
                    f"= GBP {part1_qualifying:,.2f} (employer letter salary missing) vs threshold GBP {threshold:,.2f}"
                )
                p1_detail = f"Category B Part 1 (latest payslip annualised; employer letter salary missing): GBP {part1_qualifying:,.2f}"
                reconciliation_note = " Employer letter omitted gross annual salary; confirm salary directly on headed paper."

        # RT-CRIT-03: Entry Clearance earner must be confirmed as UK partner before emitting DATA_VERIFIED
        if is_entry_clearance and (
            emp.earner.strip().lower() == "unknown"
            or any(p.earner.strip().lower() == "unknown" for p in current_payslips)
        ):
            reconciliation_note += (
                " Entry Clearance earner is unspecified ('unknown'); confirm current employment belongs to "
                "the UK partner/sponsor (Appendix FM E-ECP.3.2(a) & FM-SE para 1(c))."
            )

        p1_meets = part1_exact >= threshold
        p1_shortfall = max(Decimal("0.00"), _q2_up(threshold - part1_qualifying))
        if p1_meets and not reconciliation_note:
            p1_status = CheckStatus.DATA_VERIFIED
            p1_summary = f"{p1_detail} (>= GBP {threshold:,.2f})."
            p1_action = None
        elif p1_meets and reconciliation_note:
            p1_status = CheckStatus.NEEDS_REVIEW
            p1_summary = f"{p1_detail} (>= GBP {threshold:,.2f}).{reconciliation_note}"
            p1_action = None
        elif case.financial_category == "cat_b_plus_d" and cfg_b.get("allow_cat_d_bridge_part1", True):
            p1_status = CheckStatus.NEEDS_REVIEW
            p1_summary = (
                f"{p1_detail} leaves GBP {p1_shortfall:,.2f} Part 1 shortfall to bridge with Category D cash savings "
                f"(Part 2 still cannot be bridged by savings).{reconciliation_note}"
            )
            p1_action = None
        else:
            p1_status = CheckStatus.DISCREPANCY
            p1_summary = f"{p1_detail} is GBP {p1_shortfall:,.2f} below GBP {threshold:,.2f}.{reconciliation_note}"
            p1_action = (
                f"Current employment annualised income (GBP {part1_qualifying:,.2f}) is GBP {p1_shortfall:,.2f} below "
                f"GBP {threshold:,.2f}; confirm whether Category D cash savings can bridge Part 1."
            )

        findings.append(
            CheckFinding(
                check_code="CAT_B_PART1_CURRENT_13B",
                group="financial_cat_b",
                status=p1_status,
                formula_rendered=p1_formula,
                summary=p1_summary,
                govuk_ref=cfg_b["govuk_ref_part1"],
                govuk_url=rules["primary_source_url"],
                rule_verified_date=rules["last_verified_date"],
                consumes_fact_types=["financial_category", "target_app_date", "employer_letter", "payslip", "threshold"],
                input_fact_ids=part1_ids,
                input_hash=part1_hash,
                client_action_text=p1_action,
            )
        )

    # --- Part 2: Historic 12-Month Actual Gross Across ALL Employers (para 15(b)(i)) ---
    # CRITICAL STATUTORY RULE (para 15(b)(iv)): Category D cash savings CANNOT bridge Part 2!
    all_ps_ids = sorted({p.fact_id for p in case.payslips})
    part2_hash = _hash_inputs({
        "financial_category": case.financial_category,
        "target_app_date": case.target_app_date,
        "payslips": [p.model_dump() for p in sorted(case.payslips, key=lambda p: p.fact_id)],
        "threshold": case.threshold.model_dump(),
    })
    total_12m_exact = sum((p.gross for p in historic_payslips), Decimal("0.00"))
    total_12m = _q2_down(total_12m_exact)
    p2_shortfall = max(Decimal("0.00"), _q2_up(threshold - total_12m))

    if not historic_payslips:
        part2_issues.append(
            f"No payslips found in the 12-month window ({twelve_months_prior}, {case.target_app_date}]."
        )
    elif total_12m_exact < threshold:
        no_savings_note = (
            " Category D cash savings CANNOT bridge a Category B Part 2 shortfall under para 15(b)(iv)."
            if case.financial_category == "cat_b_plus_d"
            else ""
        )
        part2_issues.append(
            f"Actual gross earnings across {len(historic_payslips)} payslip(s) in ({twelve_months_prior}, {case.target_app_date}] "
            f"total GBP {total_12m:,.2f}, which is GBP {p2_shortfall:,.2f} below GBP {threshold:,.2f}.{no_savings_note}"
        )

    p2_cmp_op = ">=" if total_12m_exact >= threshold else "<"
    if part2_issues:
        p2_status = CheckStatus.DISCREPANCY
        p2_summary = " ".join([*part2_issues, *part2_review_notes])
    elif part2_review_notes:
        p2_status = CheckStatus.NEEDS_REVIEW
        p2_summary = (
            f"Actual gross employment earnings across {len(historic_payslips)} payslip(s) in the 12 months "
            f"prior to {case.target_app_date} total GBP {total_12m:,.2f} (>= GBP {threshold:,.2f}). "
            + " ".join(part2_review_notes)
        )
    else:
        p2_status = CheckStatus.DATA_VERIFIED
        p2_summary = (
            f"Actual gross employment earnings across {len(historic_payslips)} payslip(s) in the 12 months "
            f"prior to {case.target_app_date} total GBP {total_12m:,.2f} (>= GBP {threshold:,.2f})."
        )

    findings.append(
        CheckFinding(
            check_code="CAT_B_PART2_HISTORIC_12M_13B",
            group="financial_cat_b",
            status=p2_status,
            formula_rendered=(
                f"sum(actual_gross in ({twelve_months_prior}, {case.target_app_date}] across {len(historic_payslips)} payslip(s)) "
                f"= GBP {total_12m:,.2f} {p2_cmp_op} GBP {threshold:,.2f} (Cat D savings CANNOT bridge Part 2)"
            ),
            summary=p2_summary,
            govuk_ref=cfg_b["govuk_ref_part2"],
            govuk_url=rules["primary_source_url"],
            rule_verified_date=rules["last_verified_date"],
            consumes_fact_types=["financial_category", "target_app_date", "payslip", "threshold"],
            input_fact_ids=all_ps_ids,
            input_hash=part2_hash,
            client_action_text=(
                "Please provide all payslips and matching bank statements from every employer over the full 12 months "
                "prior to submission (note: cash savings cannot cure a Category B Part 2 shortfall)."
                if part2_issues
                else None
            ),
        )
    )

    findings.append(_build_payslip_bank_match_finding(case, rules, historic_payslips, group="financial_cat_b"))
    return findings, part1_qualifying, part1_cat_d_note


def _check_cat_d(
    case: CaseAuditInput,
    rules: dict[str, Any],
    cat_a_income: Decimal,
    income_reconciliation_note: str | None = None,
) -> CheckFinding:
    cfg = rules["category_d_cash_savings"]
    sav = case.savings_account
    cat_d_fact_types = [
        "savings_account",
        "target_app_date",
        "threshold",
        "payslip",
        "employer_letter",
        "financial_category",
        "application_type",
    ]
    full_hash = _hash_inputs({
        "rule_pack_version": rules["rule_pack_version"],
        "sav": sav.model_dump() if sav else None,
        "cat_a_income": str(cat_a_income),
        "application_type": case.application_type.strip().upper(),
        "financial_category": case.financial_category,
        "target_app_date": case.target_app_date,
        "threshold": case.threshold.model_dump(),
    })

    ps_dep_ids = [p.fact_id for p in case.payslips] if case.financial_category in COMBINED_WITH_D_CATS else []
    if case.financial_category == "cat_b_plus_d" and case.employer_letter is not None:
        ps_dep_ids.append(case.employer_letter.fact_id)

    if sav is None:
        return CheckFinding(
            check_code="CAT_D_CASH_SAVINGS_11A",
            group="financial_cat_d",
            status=CheckStatus.DISCREPANCY,
            formula_rendered="Savings account required for Category D",
            summary="No savings account statement data provided for Category D.",
            govuk_ref=cfg["govuk_ref_savings"],
            govuk_url=rules["primary_source_url"],
            rule_verified_date=rules["last_verified_date"],
            consumes_fact_types=cat_d_fact_types,
            input_fact_ids=sorted(set(ps_dep_ids)),
            input_hash=full_hash,
            client_action_text="Please provide 6 continuous months of personal savings bank statements and a signed source-of-funds declaration.",
        )

    cat_d_fact_ids = sorted({sav.fact_id, *ps_dep_ids})

    issues: list[str] = []
    app_norm = case.application_type.strip().upper()
    allowed_holders = set(cfg["allowed_account_holders"])
    # C-09: E-LTRP.3.2(g) permits specified savings of a dependent child aged 18+ on FLR(M)/ILR/SET(M)
    if app_norm in {"FLR(M)", "ILR", "SET(M)"}:
        allowed_holders.add("dependent_child_18_plus")
    if sav.holder_role not in allowed_holders:
        issues.append(f"Account holder '{sav.holder_role}' is not permitted for {case.application_type} (third-party savings disallowed).")
    if not sav.immediately_accessible:
        issues.append("Account is not immediately accessible (para 11A requires immediate access with or without penalty).")
    if not sav.signed_source_of_funds:
        issues.append("Signed declaration of source of cash savings is missing (para 11(b)).")

    # CRIT-02: Never trust asserted lowest_daily_balance_native over a lower balance derived from statement transactions!
    effective_lowest_native = sav.lowest_daily_balance_native
    if sav.derived_lowest_balance_native is not None and sav.lowest_daily_balance_native > sav.derived_lowest_balance_native:
        issues.append(
            f"Asserted lowest 6-month balance ({sav.currency_code} {sav.lowest_daily_balance_native:,.2f}) exceeds "
            f"minimum running balance ({sav.currency_code} {sav.derived_lowest_balance_native:,.2f}) computed from statement rows."
        )
        effective_lowest_native = sav.derived_lowest_balance_native

    # Anchor 6-month continuous holding against min(statement_date, target_app_date)
    anchor_date = min(sav.statement_date, case.target_app_date)
    six_months_prior = anchor_date - relativedelta(months=int(cfg["min_holding_months"]))
    if sav.holding_start_date > six_months_prior:
        issues.append(
            f"Savings holding start ({sav.holding_start_date}) covers less than 6 continuous months prior to anchor date {anchor_date}."
        )

    # Currency conversion via user-entered OANDA spot rate (para 1(f) & Appendix Finance FIN 1.1-1.3)
    if sav.currency_code.upper() != "GBP":
        if sav.oanda_closing_spot_rate_to_gbp is None or sav.oanda_closing_spot_rate_to_gbp <= 0:
            fx_msg = (
                f"Foreign currency ({sav.currency_code}) savings require OANDA spot rate "
                f"for {case.target_app_date} (para 1(f) & Appendix Finance FIN 1.1; FCDO CER for SYP/MNT/IRR)."
            )
            all_msgs = [fx_msg, *issues]
            return CheckFinding(
                check_code="CAT_D_CASH_SAVINGS_11A",
                group="financial_cat_d",
                status=CheckStatus.DISCREPANCY if issues else CheckStatus.NEEDS_REVIEW,
                formula_rendered=f"lowest_balance ({sav.currency_code} {effective_lowest_native:,.2f}) x OANDA_spot_rate -> GBP",
                summary=" ".join(all_msgs),
                govuk_ref=cfg["govuk_ref_fx"],
                govuk_url=rules["primary_source_url"],
                rule_verified_date=rules["last_verified_date"],
                consumes_fact_types=cat_d_fact_types,
                input_fact_ids=cat_d_fact_ids,
                input_hash=full_hash,
                client_action_text=("Cash savings check flagged issues: " + "; ".join(issues)) if issues else None,
            )
        lowest_gbp_exact = effective_lowest_native * sav.oanda_closing_spot_rate_to_gbp
        lowest_gbp = _q2_down(lowest_gbp_exact)
    else:
        lowest_gbp_exact = effective_lowest_native
        lowest_gbp = _q2_down(lowest_gbp_exact)

    base_deduction = Decimal(cfg["base_deduction_gbp"])
    is_ilr = case.application_type.strip().upper() in {"ILR", "SET(M)"}
    divisor = Decimal(cfg["ilr_divisor"]) if is_ilr else Decimal(cfg["entry_or_flr_divisor"])

    # Exact unrounded comparison + conservative floor so £88,499.99 NEVER rounds up to £88,500
    # and sub-penny FX edges never print contradictory penny-rounded floors.
    qualifying_exact = max(Decimal(0), (lowest_gbp_exact - base_deduction) / divisor)
    qualifying_savings_income = _q2_down(qualifying_exact)
    total_qualifying_exact = cat_a_income + qualifying_exact
    total_qualifying = _q2_down(total_qualifying_exact)
    threshold = case.threshold.amount
    income_shortfall = max(Decimal("0.00"), threshold - cat_a_income)
    required_savings_exact = base_deduction + (divisor * income_shortfall) if income_shortfall > 0 else Decimal("0.00")
    required_savings = _q2_up(required_savings_exact)

    if total_qualifying_exact < threshold or (
        income_shortfall > 0 and (lowest_gbp_exact < required_savings_exact or lowest_gbp < required_savings)
    ):
        cash_gap = _q2_up(max(Decimal("0.00"), required_savings_exact - lowest_gbp_exact, required_savings - lowest_gbp))
        issues.append(
            f"Lowest 6-month balance GBP {lowest_gbp:,.2f} yields GBP {qualifying_savings_income:,.2f} qualifying income "
            f"(combined GBP {total_qualifying:,.2f} < GBP {threshold:,.2f}; GBP {cash_gap:,.2f} below required GBP {required_savings:,.2f} floor)."
        )

    if issues:
        status = CheckStatus.DISCREPANCY
        summary = " ".join(issues)
    elif income_reconciliation_note:
        status = CheckStatus.NEEDS_REVIEW
        summary = (
            f"Lowest 6-month balance GBP {lowest_gbp:,.2f} meets required GBP {required_savings:,.2f} floor "
            f"(combined qualifying income GBP {total_qualifying:,.2f} >= GBP {threshold:,.2f}), "
            f"but verify Part 1 salary gap: {income_reconciliation_note}"
        )
    else:
        status = CheckStatus.DATA_VERIFIED
        summary = (
            f"Lowest 6-month balance GBP {lowest_gbp:,.2f} meets required GBP {required_savings:,.2f} floor "
            f"(combined qualifying income GBP {total_qualifying:,.2f} >= GBP {threshold:,.2f})."
        )
    formula = (
        f"floor((lowest_6m_gbp [GBP {lowest_gbp:,.2f}] - GBP {base_deduction:,.2f}) / {divisor}) "
        f"= GBP {qualifying_savings_income:,.2f} | Required savings floor: GBP {required_savings:,.2f}"
    )
    return CheckFinding(
        check_code="CAT_D_CASH_SAVINGS_11A",
        group="financial_cat_d",
        status=status,
        formula_rendered=formula,
        summary=summary,
        govuk_ref=cfg["govuk_ref_savings"],
        govuk_url=rules["primary_source_url"],
        rule_verified_date=rules["last_verified_date"],
        consumes_fact_types=cat_d_fact_types,
        input_fact_ids=cat_d_fact_ids,
        input_hash=full_hash,
        client_action_text=("Cash savings check flagged issues: " + "; ".join(issues)) if issues else None,
    )


def _check_cohabitation(case: CaseAuditInput, rules: dict[str, Any]) -> CheckFinding:
    cfg = rules["cohabitation_flrm"]
    window_start = case.target_app_date - relativedelta(months=int(cfg["window_months"]))
    req_pairs = int(cfg["required_joint_items"])
    min_sources = int(cfg["min_independent_sources"])
    max_gap_months = int(cfg["max_gap_months"])

    issues: list[str] = []
    valid_items: list[CohabitationFact] = []
    seen_cohab: set[tuple[date, str, bool, str]] = set()
    for item in sorted(case.cohabitation_items, key=lambda i: (i.doc_date, i.fact_id)):
        clean_src = item.source_name.strip().lower()
        if not clean_src:
            issues.append(f"Cohabitation item {item.fact_id} is missing an issuing source name.")
            continue
        if not item.is_joint and item.party not in ("applicant", "partner"):
            issues.append(f"Cohabitation item {item.fact_id} is non-joint with invalid party '{item.party}'.")
            continue
        if item.doc_date > case.target_app_date:
            issues.append(f"Cohabitation item {item.fact_id} ({item.doc_date}) is dated after target application date {case.target_app_date}.")
            continue
        if window_start <= item.doc_date <= case.target_app_date:
            dedupe_key = (item.doc_date, clean_src, item.is_joint, "joint" if item.is_joint else item.party)
            if dedupe_key in seen_cohab:
                continue
            seen_cohab.add(dedupe_key)
            valid_items.append(item)

    fact_ids = [i.fact_id for i in case.cohabitation_items]
    joint_items = [i for i in valid_items if i.is_joint]
    applicant_items = sorted(
        [*joint_items, *(i for i in valid_items if not i.is_joint and i.party == "applicant")],
        key=lambda i: i.doc_date,
    )
    partner_items = sorted(
        [*joint_items, *(i for i in valid_items if not i.is_joint and i.party == "partner")],
        key=lambda i: i.doc_date,
    )

    applicant_indiv = sum(1 for i in valid_items if not i.is_joint and i.party == "applicant")
    partner_indiv = sum(1 for i in valid_items if not i.is_joint and i.party == "partner")
    effective_pairs = len(joint_items) + min(applicant_indiv, partner_indiv)
    distinct_sources = sorted({i.source_name.strip().lower() for i in valid_items})

    if effective_pairs < req_pairs:
        issues.append(f"Only {effective_pairs} joint/paired cohabitation item(s) within 24 months (recommended {req_pairs}).")
    if len(distinct_sources) < min_sources:
        issues.append(f"Only {len(distinct_sources)} independent source(s) found (minimum {min_sources}).")

    def _check_timeline_gaps(label: str, timeline: list[CohabitationFact]) -> None:
        if not timeline:
            issues.append(f"No cohabitation evidence within 24-month window for {label}.")
            return
        # Check boundary gaps (window_start -> first item, last item -> target_app_date) and internal gaps
        anchors = [window_start, *(i.doc_date for i in timeline), case.target_app_date]
        for a, b in itertools.pairwise(anchors):
            if b > a + relativedelta(months=max_gap_months):
                issues.append(f"{label} cohabitation spacing gap > {max_gap_months} months between {a} and {b}.")

    _check_timeline_gaps("Applicant", applicant_items)
    _check_timeline_gaps("Partner", partner_items)

    # C-02: Cohabitation counts (6 items / 3 sources / 5m gaps) are an advisory UKVI form evidence-strength heuristic,
    # NOT statutory specified evidence under E-LTRP.1.10 -> emit NEEDS_REVIEW at most (never statutory DISCREPANCY).
    status = CheckStatus.NEEDS_REVIEW if issues else CheckStatus.DATA_VERIFIED
    return CheckFinding(
        check_code="COHABITATION_FLRM_24M",
        group="cohabitation_flrm",
        status=status,
        formula_rendered=(
            f"Advisory UKVI form checklist: effective_pairs ({effective_pairs}) >= {req_pairs}, sources ({len(distinct_sources)}) >= {min_sources}, "
            f"per-party gaps <= {max_gap_months}m across {window_start}..{case.target_app_date}"
        ),
        summary=(
            "Advisory cohabitation strength check (not statutory specified evidence — confirm actual period since last grant under E-LTRP.1.10): "
            + " ".join(issues)
            if issues
            else (
                f"{effective_pairs} paired cohabitation items across {len(distinct_sources)} independent sources evenly spaced over 24 months "
                "(advisory FLR(M) checklist; verify coverage since last grant under E-LTRP.1.10)."
            )
        ),
        govuk_ref=cfg["govuk_ref"],
        govuk_url=rules["primary_source_url"],
        rule_verified_date=rules["last_verified_date"],
        consumes_fact_types=["cohabitation_item", "target_app_date"],
        input_fact_ids=sorted(set(fact_ids)),
        input_hash=_hash_inputs({
            "items": [i.model_dump() for i in sorted(case.cohabitation_items, key=lambda i: i.fact_id)],
            "target_app_date": case.target_app_date,
        }),
        client_action_text=(
            "Advisory: consider adding joint or paired address documents (council tax, utility, bank, NHS/HMRC) covering the period since last grant: "
            + "; ".join(issues)
            if issues
            else None
        ),
    )


def _check_threshold_override(case: CaseAuditInput, rules: dict[str, Any]) -> CheckFinding | None:
    """C-03: Surface custom threshold overrides honestly without hard-blocking editable thresholds."""
    std_mir = Decimal(str(rules["thresholds"]["standard_mir"]["amount"]))
    if case.threshold.amount == std_mir:
        return None
    app_norm = case.application_type.strip().upper()
    reason_txt = f" Recorded reason: '{case.threshold_override_reason}'." if case.threshold_override_reason.strip() else " No override reason recorded."
    if app_norm == "ENTRY CLEARANCE" and case.threshold.amount < std_mir:
        summary = (
            f"Custom threshold GBP {case.threshold.amount:,.2f} is below the statutory Entry Clearance MIR of "
            f"GBP {std_mir:,.2f} (Appendix FM E-ECP.3.1(a) has NO transitional GBP 18,600 limb).{reason_txt}"
        )
    else:
        summary = (
            f"Custom threshold override GBP {case.threshold.amount:,.2f} used instead of standard GBP {std_mir:,.2f} MIR; "
            f"confirm transitional eligibility (E-LTRP.3.5-3.8: GBP 18,600 + GBP 3,800 first child + GBP 2,400 each additional, "
            f"capped at GBP {std_mir:,.2f}) or exemption.{reason_txt}"
        )
    return CheckFinding(
        check_code="THRESHOLD_OVERRIDE_NOTICE",
        group="triage",
        status=CheckStatus.NEEDS_REVIEW,
        formula_rendered=f"case.threshold [GBP {case.threshold.amount:,.2f}] != standard_mir [GBP {std_mir:,.2f}] ({case.application_type})",
        summary=summary,
        govuk_ref=rules["thresholds"]["transitional_mir"]["govuk_ref"],
        govuk_url=rules["primary_source_url"],
        rule_verified_date=rules["last_verified_date"],
        consumes_fact_types=["threshold", "application_type"],
        input_fact_ids=[],
        input_hash=_hash_inputs({
            "threshold": case.threshold.model_dump(),
            "application_type": app_norm,
            "reason": case.threshold_override_reason,
            "standard_mir": str(std_mir),
        }),
    )


def evaluate_appendix_fm_v2026_12(
    case: CaseAuditInput,
    rules_path: Path = DEFAULT_RULES_YAML,
) -> AuditRunResult:
    """Run all deterministic Appendix FM-SE v2026_12 checks with explicit DAG hashes."""
    rules = load_rules_config(rules_path)
    findings: list[CheckFinding] = []

    triage_finding = _check_out_of_scope(case, rules)
    out_of_scope = triage_finding is not None
    if triage_finding is not None:
        findings.append(triage_finding)

    override_finding = _check_threshold_override(case, rules)
    if override_finding is not None:
        findings.append(override_finding)

    # Universal specified-evidence checks (para 1(l) 28-day freshness & para 1(a)(v) bank auth)
    # run even when automated category math is out of scope, so stale/unstamped docs are never silently dropped!
    findings.append(_check_28_day_freshness(case, rules))
    findings.append(_check_bank_authentication(case, rules))

    if not out_of_scope:
        employment_income = Decimal("0.00")
        cat_d_income_note: str | None = None
        if case.financial_category in CAT_A_ALL_CATS:
            cat_a_findings, employment_income = _check_cat_a(case, rules)
            findings.extend(cat_a_findings)
        elif case.financial_category in CAT_B_CATS:
            cat_b_findings, employment_income, cat_d_income_note = _check_cat_b(case, rules)
            findings.extend(cat_b_findings)

        if case.financial_category in SAVINGS_CATS:
            findings.append(_check_cat_d(case, rules, employment_income, income_reconciliation_note=cat_d_income_note))

    app_norm = case.application_type.strip().upper()
    # C-02: Run advisory FLR(M) cohabitation checklist by default for FLR(M); for ILR/SET(M), only run if items supplied
    # (Home Office 'Relationship with a partner' guidance notes settlement applicants aren't asked unless circumstances changed).
    if app_norm == "FLR(M)" or (app_norm in {"ILR", "SET(M)"} and case.cohabitation_items):
        findings.append(_check_cohabitation(case, rules))

    return AuditRunResult(
        jurisdiction=rules["jurisdiction"],
        route_pack_id=rules["route_pack_id"],
        rule_pack_version=rules["rule_pack_version"],
        rule_engine_version=rules["rule_engine_version"],
        rule_verified_date=rules["last_verified_date"],
        target_app_date=case.target_app_date,
        threshold=case.threshold,
        out_of_scope_financial=out_of_scope,
        findings=findings,
    )


def compute_invalidated_checks(previous: AuditRunResult, current: AuditRunResult) -> set[str]:
    """Dependency DAG diff: returns every check_code added, removed, or whose input_hash changed."""
    prev_map = {f.check_code: f.input_hash for f in previous.findings}
    curr_map = {f.check_code: f.input_hash for f in current.findings}
    return {
        code
        for code in prev_map.keys() | curr_map.keys()
        if prev_map.get(code) != curr_map.get(code)
    }
