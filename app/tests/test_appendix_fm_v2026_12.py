"""Tests for immutable Appendix FM-SE v2026_12 deterministic evaluator & Dependency DAG."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from app.rules.uk.appendix_fm.v2026_12 import (
    BankCreditFact,
    BankStatementMetaFact,
    CaseAuditInput,
    CheckStatus,
    CohabitationFact,
    EmployerLetterFact,
    MonetaryAmount,
    PayslipFact,
    SavingsAccountFact,
    compute_invalidated_checks,
    evaluate_appendix_fm_v2026_12,
)

SPECS_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "specs"


def _input_from_spec(slug: str) -> CaseAuditInput:
    spec = json.loads((SPECS_DIR / f"{slug}.json").read_text(encoding="utf-8"))
    emp = None
    if e := spec.get("employer"):
        emp = EmployerLetterFact(
            fact_id="emp_1",
            employer_name=e["name"],
            letter_date=date.fromisoformat(e["letter_date"]),
            start_date=date.fromisoformat(e["start_date"]),
            gross_annual_salary=Decimal(e["gross_annual_salary"]),
            period_at_current_salary=e["period_at_current_salary"],
            employment_type=e["employment_type"],
            on_headed_paper=e["on_headed_paper"],
        )

    payslips = [
        PayslipFact(
            fact_id=f"ps_{i}",
            period=p["period"],
            pay_date=date.fromisoformat(p["pay_date"]),
            gross=Decimal(p["gross"]),
            net=Decimal(p["net"]),
        )
        for i, p in enumerate(spec.get("payslips", []), start=1)
    ]

    bank_stmts: list[BankStatementMetaFact] = []
    bank_credits: list[BankCreditFact] = []
    for i, b in enumerate(spec.get("bank_statements", []), start=1):
        bank_stmts.append(
            BankStatementMetaFact(
                fact_id=f"bs_{i}",
                bank_name=b["bank_name"],
                account_last4=b["account_last4"],
                statement_date=date.fromisoformat(b["statement_date"]),
                statement_format=b["statement_format"],
                is_stamped=b["is_stamped"],
                has_bank_letter=b["has_bank_letter"],
            )
        )
        for j, tx in enumerate(b["transactions"], start=1):
            cr = Decimal(tx["credit"])
            if cr > 0:
                bank_credits.append(
                    BankCreditFact(
                        fact_id=f"bc_{i}_{j}",
                        tx_date=date.fromisoformat(tx["date"]),
                        amount=cr,
                        description=tx["desc"],
                    )
                )

    sav = None
    if s := spec.get("savings_account"):
        bal = Decimal(s["opening_balance"])
        lowest = bal
        for tx in s["transactions"]:
            bal = bal + Decimal(tx["credit"]) - Decimal(tx["debit"])
            lowest = min(lowest, bal)
        sav = SavingsAccountFact(
            fact_id="sav_1",
            bank_name=s["bank_name"],
            account_last4=s["account_last4"],
            holder_role=s["holder_role"],
            currency_code=s["currency"],
            immediately_accessible=s["immediately_accessible"],
            signed_source_of_funds=s["signed_source_of_funds"],
            holding_start_date=date.fromisoformat(s["holding_start_date"]),
            statement_date=date.fromisoformat(s["statement_date"]),
            lowest_daily_balance_native=lowest,
            statement_format=s["statement_format"],
            is_stamped=s["is_stamped"],
            has_bank_letter=s["has_bank_letter"],
        )

    cohab = [
        CohabitationFact(
            fact_id=f"cohab_{i}",
            doc_date=date.fromisoformat(c["date"]),
            source_name=c["source"],
            is_joint=c["joint"],
        )
        for i, c in enumerate(spec.get("cohabitation_items", []), start=1)
    ]

    return CaseAuditInput(
        case_ref=spec["case_ref"],
        application_type=spec["application_type"],
        target_app_date=date.fromisoformat(spec["target_app_date"]),
        threshold=MonetaryAmount(amount=Decimal(spec["threshold_amount"]), currency_code=spec["threshold_currency"]),
        financial_category=spec["financial_category"],
        employer_letter=emp,
        payslips=payslips,
        bank_statements=bank_stmts,
        bank_credits=bank_credits,
        savings_account=sav,
        cohabitation_items=cohab,
    )


def test_cat_a_clean_all_verified_and_uses_lowest_month() -> None:
    case = _input_from_spec("cat-a-clean")
    res = evaluate_appendix_fm_v2026_12(case)
    assert res.out_of_scope_financial is False
    by_code = {f.check_code: f for f in res.findings}
    assert all(f.status == CheckStatus.DATA_VERIFIED for f in res.findings)
    # para 13(a): lowest monthly gross was 2650 (NOT 2800 raise) -> 2650 x 12 = 31,800
    assert "31,800.00" in by_code["CAT_A_SALARIED_CALC_13A"].formula_rendered
    assert "COHABITATION_FLRM_24M" in by_code


def test_cat_a_29day_breach_catches_all_four_traps() -> None:
    case = _input_from_spec("cat-a-29day-breach")
    res = evaluate_appendix_fm_v2026_12(case)
    by_code = {f.check_code: f for f in res.findings}

    # 1. para 1(l) 28-day breach (30 days stale)
    assert by_code["FRESHNESS_28_DAY"].status == CheckStatus.DISCREPANCY
    # 2. para 1(a)(v) unstamped electronic Monzo PDF
    assert by_code["BANK_STATEMENT_AUTH_1AV"].status == CheckStatus.DISCREPANCY
    # 3. para 2(b) employer letter missing type of employment
    assert by_code["CAT_A_EMPLOYER_LETTER_2B"].status == CheckStatus.DISCREPANCY
    assert "type of employment" in by_code["CAT_A_EMPLOYER_LETTER_2B"].summary
    # 4. £10 payslip vs bank credit mismatch in 2026-09
    assert by_code["CAT_A_PAYSLIP_BANK_MATCH"].status == CheckStatus.DISCREPANCY
    assert "2026-09" in by_code["CAT_A_PAYSLIP_BANK_MATCH"].summary


def test_cat_d_1day_dip_below_88500_caught() -> None:
    case = _input_from_spec("cat-d-dip-below-floor")
    res = evaluate_appendix_fm_v2026_12(case)
    by_code = {f.check_code: f for f in res.findings}

    # Lowest balance dipped to 90000 + 150 - 2950 = 87200 (< 88500 required)
    cat_d = by_code["CAT_D_CASH_SAVINGS_11A"]
    assert cat_d.status == CheckStatus.DISCREPANCY
    assert "87,200.00" in cat_d.formula_rendered
    assert "88,500.00" in cat_d.formula_rendered
    assert "1,300.00" in cat_d.summary


def test_cat_d_foreign_currency_requires_oanda_rate() -> None:
    case = _input_from_spec("cat-d-dip-below-floor")
    assert case.savings_account is not None
    case.savings_account.currency_code = "USD"
    case.savings_account.oanda_closing_spot_rate_to_gbp = None
    res = evaluate_appendix_fm_v2026_12(case)
    by_code = {f.check_code: f for f in res.findings}
    assert by_code["CAT_D_CASH_SAVINGS_11A"].status == CheckStatus.NEEDS_REVIEW
    assert "OANDA" in by_code["CAT_D_CASH_SAVINGS_11A"].summary


def test_cat_b_out_of_scope_triage_blocks_cat_a_math_but_keeps_universal_checks() -> None:
    case = _input_from_spec("cat-b-out-of-scope")
    res = evaluate_appendix_fm_v2026_12(case)
    assert res.out_of_scope_financial is True
    codes = {f.check_code for f in res.findings}
    assert codes == {"OUT_OF_SCOPE_TRIAGE", "FRESHNESS_28_DAY", "BANK_STATEMENT_AUTH_1AV"}
    assert res.findings[0].status == CheckStatus.OUT_OF_SCOPE_MANUAL
    assert "CAT_A_SALARIED_CALC_13A" not in codes

    # Hourly/variable payslip under cat_a_salaried triggers triage AND still catches stale docs + unstamped statements!
    stale_hourly = _input_from_spec("cat-a-29day-breach")
    stale_hourly.payslips[0].is_hourly_or_variable = True
    res2 = evaluate_appendix_fm_v2026_12(stale_hourly)
    by_code = {f.check_code: f for f in res2.findings}
    assert res2.out_of_scope_financial is True
    assert by_code["OUT_OF_SCOPE_TRIAGE"].status == CheckStatus.OUT_OF_SCOPE_MANUAL
    assert by_code["FRESHNESS_28_DAY"].status == CheckStatus.DISCREPANCY
    assert by_code["BANK_STATEMENT_AUTH_1AV"].status == CheckStatus.DISCREPANCY


def test_dependency_dag_invalidates_only_affected_checks() -> None:
    base_case = _input_from_spec("cat-a-clean")
    run_1 = evaluate_appendix_fm_v2026_12(base_case)

    # Scenario A: Change one payslip -> invalidates Cat A & Bank match, NOT Cohabitation or Bank Auth!
    mod_case = base_case.model_copy(deep=True)
    mod_case.payslips[0].gross = Decimal("2500.00")
    run_2 = evaluate_appendix_fm_v2026_12(mod_case)
    invalidated = compute_invalidated_checks(run_1, run_2)
    assert "CAT_A_SALARIED_CALC_13A" in invalidated
    assert "CAT_A_PAYSLIP_BANK_MATCH" in invalidated
    assert "COHABITATION_FLRM_24M" not in invalidated
    assert "BANK_STATEMENT_AUTH_1AV" not in invalidated

    # Scenario B: Shift target_app_date -> invalidates Freshness & Cohabitation!
    shifted_case = base_case.model_copy(deep=True)
    shifted_case.target_app_date = date(2026, 12, 20)
    run_3 = evaluate_appendix_fm_v2026_12(shifted_case)
    invalidated_date = compute_invalidated_checks(run_1, run_3)
    assert "FRESHNESS_28_DAY" in invalidated_date
    assert "COHABITATION_FLRM_24M" in invalidated_date
    assert "BANK_STATEMENT_AUTH_1AV" not in invalidated_date

    # Scenario C: Change financial_category -> invalidates Cat A, Freshness & Bank Auth
    cat_changed = base_case.model_copy(deep=True)
    cat_changed.financial_category = "cat_a_plus_d"
    run_4 = evaluate_appendix_fm_v2026_12(cat_changed)
    invalidated_cat = compute_invalidated_checks(run_1, run_4)
    assert {"CAT_A_SALARIED_CALC_13A", "FRESHNESS_28_DAY", "BANK_STATEMENT_AUTH_1AV"} <= invalidated_cat


def test_cat_d_penny_below_88500_never_rounds_up_to_pass() -> None:
    case = _input_from_spec("cat-d-dip-below-floor")
    assert case.savings_account is not None
    case.savings_account.lowest_daily_balance_native = Decimal("88499.99")
    res = evaluate_appendix_fm_v2026_12(case)
    by_code = {f.check_code: f for f in res.findings}
    assert by_code["CAT_D_CASH_SAVINGS_11A"].status == CheckStatus.DISCREPANCY


def test_cat_a_non_consecutive_payslips_rejected() -> None:
    case = _input_from_spec("cat-a-clean")
    # Replace 2026-08 with 2026-05 -> still 6 payslips, but breaks 6-month consecutive window
    case.payslips[2].period = "2026-05"
    res = evaluate_appendix_fm_v2026_12(case)
    by_code = {f.check_code: f for f in res.findings}
    assert by_code["CAT_A_SALARIED_CALC_13A"].status == CheckStatus.DISCREPANCY
    assert "2026-08" in by_code["CAT_A_SALARIED_CALC_13A"].summary


def test_unknown_financial_category_hits_strict_allowlist_triage() -> None:
    case = _input_from_spec("cat-a-clean")
    case.financial_category = "cat_c_non_employment_typo"
    res = evaluate_appendix_fm_v2026_12(case)
    assert res.out_of_scope_financial is True
    assert res.findings[0].check_code == "OUT_OF_SCOPE_TRIAGE"
    assert res.findings[0].status == CheckStatus.OUT_OF_SCOPE_MANUAL


def test_cat_d_holding_period_anchored_to_statement_date() -> None:
    case = _input_from_spec("cat-d-dip-below-floor")
    assert case.savings_account is not None
    case.savings_account.lowest_daily_balance_native = Decimal("90000.00")
    case.savings_account.statement_date = date(2026, 11, 20)
    # Earlier than target_app_date - 6m (2026-06-10), but LATER than statement_date - 6m (2026-05-20)
    case.savings_account.holding_start_date = date(2026, 5, 25)
    res = evaluate_appendix_fm_v2026_12(case)
    by_code = {f.check_code: f for f in res.findings}
    assert by_code["CAT_D_CASH_SAVINGS_11A"].status == CheckStatus.DISCREPANCY
    assert "2026-11-20" in by_code["CAT_D_CASH_SAVINGS_11A"].summary


def test_cohabitation_catches_boundary_gap_and_invalid_non_joint_party() -> None:
    case = _input_from_spec("cat-a-clean")
    # Drop early 2025 item so window_start (2024-12-10) -> 2025-09-18 exceeds 5 months
    case.cohabitation_items = case.cohabitation_items[2:]
    case.cohabitation_items.append(
        CohabitationFact(
            fact_id="cohab_bad_party",
            doc_date=date(2026, 11, 1),
            source_name="NHS",
            is_joint=False,
            party="joint",
        )
    )
    res = evaluate_appendix_fm_v2026_12(case)
    by_code = {f.check_code: f for f in res.findings}
    cohab = by_code["COHABITATION_FLRM_24M"]
    assert cohab.status == CheckStatus.NEEDS_REVIEW
    assert "gap > 5 months" in cohab.summary
    assert "invalid party" in cohab.summary


def test_empty_required_docs_never_vacuously_verify() -> None:
    empty_case = CaseAuditInput(
        case_ref="CODA-EMPTY-001",
        application_type="Entry Clearance",
        target_app_date=date(2026, 12, 10),
        financial_category="cat_a_salaried",
    )
    res = evaluate_appendix_fm_v2026_12(empty_case)
    assert res.out_of_scope_financial is False
    by_code = {f.check_code: f for f in res.findings}
    for code in (
        "FRESHNESS_28_DAY",
        "BANK_STATEMENT_AUTH_1AV",
        "CAT_A_EMPLOYER_LETTER_2B",
        "CAT_A_SALARIED_CALC_13A",
        "CAT_A_PAYSLIP_BANK_MATCH",
    ):
        assert by_code[code].status == CheckStatus.DISCREPANCY


def test_dag_hashes_order_invariant_and_symmetric_invalidation_and_cat_a_plus_d_deps() -> None:
    base = _input_from_spec("cat-a-clean")
    run_1 = evaluate_appendix_fm_v2026_12(base)

    # Shuffling DB query row order MUST NOT falsely invalidate Partner sign-off hashes
    shuffled = base.model_copy(deep=True)
    shuffled.payslips.reverse()
    shuffled.bank_credits.reverse()
    shuffled.cohabitation_items.reverse()
    run_2 = evaluate_appendix_fm_v2026_12(shuffled)
    assert compute_invalidated_checks(run_1, run_2) == set()

    # Toggling out-of-scope removes financial checks -> symmetric diff catches removed codes
    triage_case = base.model_copy(deep=True)
    triage_case.financial_category = "cat_f_self_employment"
    run_3 = evaluate_appendix_fm_v2026_12(triage_case)
    inv = compute_invalidated_checks(run_1, run_3)
    assert {"OUT_OF_SCOPE_TRIAGE", "CAT_A_SALARIED_CALC_13A", "FRESHNESS_28_DAY"} <= inv

    # Combined Cat A + Cat D records payslip fact_ids on CAT_D_CASH_SAVINGS_11A
    combo = base.model_copy(deep=True)
    combo.financial_category = "cat_a_plus_d"
    cat_d_spec = _input_from_spec("cat-d-dip-below-floor")
    combo.savings_account = cat_d_spec.savings_account
    res_combo = evaluate_appendix_fm_v2026_12(combo)
    cat_d = next(f for f in res_combo.findings if f.check_code == "CAT_D_CASH_SAVINGS_11A")
    assert "sav_1" in cat_d.input_fact_ids
    assert "ps_1" in cat_d.input_fact_ids


def test_4auditor_fmse_hardening_regressions() -> None:
    # 1. Fail-closed SavingsAccountFact.is_stamped=False catches unstamped electronic PDFs
    sav = SavingsAccountFact(
        fact_id="s1",
        bank_name="Monzo",
        account_last4="1234",
        holder_role="joint",
        holding_start_date=date(2026, 5, 1),
        statement_date=date(2026, 12, 1),
        lowest_daily_balance_native=Decimal("90000.00"),
        statement_format="electronic_pdf",
    )
    assert sav.is_stamped is False
    r_sav = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="SAV-UNSTAMPED",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 10),
            financial_category="cat_d_cash_savings",
            savings_account=sav,
        )
    )
    by_sav = {f.check_code: f for f in r_sav.findings}
    assert by_sav["BANK_STATEMENT_AUTH_1AV"].status == CheckStatus.DISCREPANCY

    # 2. Cat A rejects previous employer's payslip inside the 6-month window
    ps_mixed = [
        PayslipFact(fact_id="p0", entity_id="emp_old", period="2026-06", pay_date=date(2026, 6, 10), gross=Decimal(2500), net=Decimal(2000)),
        *[
            PayslipFact(fact_id=f"p{i}", entity_id="emp_new", period=f"2026-{m:02d}", pay_date=date(2026, m, 28), gross=Decimal(2500), net=Decimal(2000))
            for i, m in enumerate([7, 8, 9, 10, 11], 1)
        ],
    ]
    r_cat_a = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="CATA-OLD-EMP",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 15),
            financial_category="cat_a_salaried",
            employer_letter=EmployerLetterFact(
                fact_id="e1",
                entity_id="emp_new",
                employer_name="New Co",
                letter_date=date(2026, 12, 1),
                start_date=date(2026, 6, 15),
                gross_annual_salary=Decimal(30000),
                period_at_current_salary="6 months",
                employment_type="Permanent",
            ),
            payslips=ps_mixed,
        )
    )
    assert {f.check_code: f for f in r_cat_a.findings}["CAT_A_SALARIED_CALC_13A"].status == CheckStatus.DISCREPANCY

    # 3. Cat B end-aligned window blocks 7-payslip (2026-09-30) and 13-payslip (2026-10-30 UK Fri shift) inflation
    ps_7 = [
        PayslipFact(fact_id=f"p{i}", entity_id="emp_a", period=f"2026-{m:02d}", pay_date=d, gross=Decimal(2100), net=Decimal(1700), is_hourly_or_variable=True)
        for i, (m, d) in enumerate(
            [(3, date(2026, 3, 31)), (4, date(2026, 4, 30)), (5, date(2026, 5, 31)), (6, date(2026, 6, 30)), (7, date(2026, 7, 31)), (8, date(2026, 8, 31)), (9, date(2026, 9, 30))],
            1,
        )
    ]
    r_7 = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="CATB-7PS",
            application_type="Entry Clearance",
            target_app_date=date(2026, 9, 30),
            financial_category="cat_b_employment",
            employer_letter=EmployerLetterFact(
                fact_id="e1", entity_id="emp_a", employer_name="A", letter_date=date(2026, 9, 25),
                start_date=date(2025, 1, 1), gross_annual_salary=Decimal(25200),
                period_at_current_salary="1y", employment_type="Permanent",
            ),
            payslips=ps_7,
        )
    )
    p1_7 = {f.check_code: f for f in r_7.findings}["CAT_B_PART1_CURRENT_13B"]
    assert p1_7.status == CheckStatus.DISCREPANCY
    assert "25,200.00" in p1_7.formula_rendered

    # 4. Deterministic sorted payslip<->bank matching works identically on reverse-chronological credits
    ps_wk = [
        PayslipFact(fact_id="w1", period="2026-11", pay_date=date(2026, 11, 6), gross=Decimal(700), net=Decimal(550)),
        PayslipFact(fact_id="w2", period="2026-11", pay_date=date(2026, 11, 13), gross=Decimal(700), net=Decimal(550)),
    ]
    cr_fwd = [
        BankCreditFact(fact_id="c1", tx_date=date(2026, 11, 6), amount=Decimal(550), description="PAY"),
        BankCreditFact(fact_id="c2", tx_date=date(2026, 11, 13), amount=Decimal(550), description="PAY"),
    ]
    emp_wk = EmployerLetterFact(
        fact_id="e1", employer_name="A", letter_date=date(2026, 11, 14), start_date=date(2026, 10, 1),
        gross_annual_salary=Decimal(36000), period_at_current_salary="1m", employment_type="Permanent",
    )
    r_fwd = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(case_ref="H3", application_type="Entry Clearance", target_app_date=date(2026, 11, 20), financial_category="cat_b_employment", employer_letter=emp_wk, payslips=ps_wk, bank_credits=cr_fwd)
    )
    r_rev = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(case_ref="H3", application_type="Entry Clearance", target_app_date=date(2026, 11, 20), financial_category="cat_b_employment", employer_letter=emp_wk, payslips=ps_wk, bank_credits=list(reversed(cr_fwd)))
    )
    assert {f.check_code: f for f in r_fwd.findings}["CAT_A_PAYSLIP_BANK_MATCH"].status == CheckStatus.DATA_VERIFIED
    assert {f.check_code: f for f in r_rev.findings}["CAT_A_PAYSLIP_BANK_MATCH"].status == CheckStatus.DATA_VERIFIED
    assert compute_invalidated_checks(r_fwd, r_rev) == set()

    # 5. Cat B flags missing previous employer letter under para 2(b)
    r_missing_prev = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="CATB-NO-PREV-LETTER",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 10),
            financial_category="cat_b_employment",
            employer_letter=EmployerLetterFact(
                fact_id="e1", entity_id="emp_new", employer_name="NewCo", letter_date=date(2026, 12, 1),
                start_date=date(2026, 9, 1), gross_annual_salary=Decimal(36000),
                period_at_current_salary="3m", employment_type="Permanent",
            ),
            payslips=[
                PayslipFact(fact_id="p_old", entity_id="emp_old", employer_name="OldCo", period="2026-06", pay_date=date(2026, 6, 28), gross=Decimal(20000), net=Decimal(15000)),
                PayslipFact(fact_id="p_new", entity_id="emp_new", employer_name="NewCo", period="2026-11", pay_date=date(2026, 11, 28), gross=Decimal(10000), net=Decimal(8000)),
            ],
        )
    )
    emp_finding = {f.check_code: f for f in r_missing_prev.findings}["CAT_A_EMPLOYER_LETTER_2B"]
    assert emp_finding.status == CheckStatus.DISCREPANCY
    assert "OldCo" in emp_finding.summary
