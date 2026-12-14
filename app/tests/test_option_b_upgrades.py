"""Comprehensive tests for Appendix FM-SE Cat A Non-Salaried, Cat B Multi-Employer & Quote-Cited Case Q&A."""

from __future__ import annotations

import io
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from docx import Document
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.cases.store import CaseNotFoundError, FileCaseStore
from app.pipeline.context_assembler import (
    assemble_stage02_context,
    list_specialist_doc_types,
)
from app.pipeline.investigator import (
    CaseDocumentInput,
    LLMCaseInvestigator,
    LLMCaseQAResponse,
    LLMCitationItem,
    assemble_case_qa_context,
)
from app.pipeline.renderers import render_cover_letter_docx
from app.pipeline.verifiers.quotes import verify_quote_on_page
from app.rules.uk.appendix_fm.v2026_12 import (
    AuditRunResult,
    BankCreditFact,
    BankStatementMetaFact,
    CaseAuditInput,
    CheckStatus,
    EmployerLetterFact,
    MonetaryAmount,
    PayslipFact,
    SavingsAccountFact,
    compute_invalidated_checks,
    evaluate_appendix_fm_v2026_12,
)


def _make_pdf_bytes(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 780
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.showPage()
    c.save()
    return buf.getvalue()


def _mk_employer_letter(
    start_date: date,
    salary: Decimal = Decimal("32000.00"),
    entity_id: str = "employer_current",
    earner: str = "partner",
) -> EmployerLetterFact:
    return EmployerLetterFact(
        fact_id="emp_1",
        entity_id=entity_id,
        employer_name="Northbridge Logistics Ltd",
        letter_date=date(2026, 12, 1),
        start_date=start_date,
        gross_annual_salary=salary,
        period_at_current_salary="Since start date",
        employment_type="Permanent full-time",
        on_headed_paper=True,
        earner=earner,
    )


def _mk_bank_meta(stmt_date: date = date(2026, 12, 5)) -> BankStatementMetaFact:
    return BankStatementMetaFact(
        fact_id="bs_1",
        entity_id="bank_1234",
        bank_name="Barclays UK",
        account_last4="1234",
        statement_date=stmt_date,
        statement_format="official_stationery",
        is_stamped=True,
    )


def _mk_savings(balance: Decimal, stmt_date: date = date(2026, 12, 5)) -> SavingsAccountFact:
    return SavingsAccountFact(
        fact_id="sav_1",
        entity_id="savings_9999",
        bank_name="Nationwide",
        account_last4="9999",
        holder_role="joint",
        currency_code="GBP",
        immediately_accessible=True,
        signed_source_of_funds=True,
        holding_start_date=date(2026, 5, 1),
        statement_date=stmt_date,
        lowest_daily_balance_native=balance,
        statement_format="official_stationery",
        is_stamped=True,
    )


def _mk_payslips_and_credits(
    entries: list[tuple[str, date, Decimal, Decimal, str, bool]],
    earner: str = "partner",
) -> tuple[list[PayslipFact], list[BankCreditFact]]:
    payslips: list[PayslipFact] = []
    credits: list[BankCreditFact] = []
    for idx, (period, pdate, gross, net, entity_id, is_var) in enumerate(entries, start=1):
        payslips.append(
            PayslipFact(
                fact_id=f"ps_{idx}",
                entity_id=entity_id,
                period=period,
                pay_date=pdate,
                gross=gross,
                net=net,
                is_hourly_or_variable=is_var,
                earner=earner,
            )
        )
        credits.append(
            BankCreditFact(
                fact_id=f"cr_{idx}",
                entity_id="bank_1234",
                tx_date=pdate + timedelta(days=1),
                amount=net,
                description=f"SALARY {entity_id}",
            )
        )
    return payslips, credits


def test_cat_a_non_salaried_variable_passes_and_fails() -> None:
    # 6 variable monthly payslips summing to GBP 15,000 -> (15,000 / 6) * 12 = GBP 30,000 (>= 29,000)
    passing_entries = [
        ("2026-06", date(2026, 6, 28), Decimal("2000.00"), Decimal("1650.00"), "emp_a", True),
        ("2026-07", date(2026, 7, 28), Decimal("2800.00"), Decimal("2200.00"), "emp_a", True),
        ("2026-08", date(2026, 8, 28), Decimal("2400.00"), Decimal("1920.00"), "emp_a", True),
        ("2026-09", date(2026, 9, 28), Decimal("2600.00"), Decimal("2050.00"), "emp_a", True),
        ("2026-10", date(2026, 10, 28), Decimal("2500.00"), Decimal("1990.00"), "emp_a", True),
        ("2026-11", date(2026, 11, 28), Decimal("2700.00"), Decimal("2130.00"), "emp_a", True),
    ]
    payslips, credits = _mk_payslips_and_credits(passing_entries)
    emp = _mk_employer_letter(start_date=date(2025, 1, 10), entity_id="emp_a")

    # Under cat_a_non_salaried: passes with para 13(a) & 18(c) formula!
    res = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="NON-SAL-PASS",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 10),
            financial_category="cat_a_non_salaried",
            employer_letter=emp,
            payslips=payslips,
            bank_statements=[_mk_bank_meta()],
            bank_credits=credits,
        )
    )
    assert res.out_of_scope_financial is False
    by_code = {f.check_code: f for f in res.findings}
    assert by_code["CAT_A_NON_SALARIED_CALC_13A"].status == CheckStatus.DATA_VERIFIED
    assert "30,000.00" in by_code["CAT_A_NON_SALARIED_CALC_13A"].formula_rendered
    assert by_code["CAT_A_PAYSLIP_BANK_MATCH"].status == CheckStatus.DATA_VERIFIED

    # Under cat_a_salaried: hourly/variable flag still triggers OUT_OF_SCOPE_TRIAGE hinting cat_a_non_salaried
    sal_res = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="SAL-BLOCK-VAR",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 10),
            financial_category="cat_a_salaried",
            employer_letter=emp,
            payslips=payslips,
            bank_statements=[_mk_bank_meta()],
            bank_credits=credits,
        )
    )
    assert sal_res.out_of_scope_financial is True
    assert "cat_a_non_salaried" in sal_res.findings[0].summary

    # Lower 6m total (GBP 13,000 -> GBP 26,000 annualised < 29,000) -> DISCREPANCY
    low_entries = [
        (p, d, Decimal("2166.66"), Decimal("1750.00"), "emp_a", True)
        for p, d, *_ in passing_entries
    ]
    low_ps, low_cr = _mk_payslips_and_credits(low_entries)
    fail_res = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="NON-SAL-FAIL",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 10),
            financial_category="cat_a_non_salaried",
            employer_letter=emp,
            payslips=low_ps,
            bank_statements=[_mk_bank_meta()],
            bank_credits=low_cr,
        )
    )
    fail_by_code = {f.check_code: f for f in fail_res.findings}
    assert fail_by_code["CAT_A_NON_SALARIED_CALC_13A"].status == CheckStatus.DISCREPANCY


def test_cat_a_non_salaried_plus_d_bridges_shortfall() -> None:
    # Sum 6m = 13,000 -> annualised 26,000 (3,000 shortfall); Cat D floor = 16,000 + 2.5*3,000 = 23,500
    entries = [
        ("2026-06", date(2026, 6, 28), Decimal("2000.00"), Decimal("1650.00"), "emp_a", True),
        ("2026-07", date(2026, 7, 28), Decimal("2200.00"), Decimal("1790.00"), "emp_a", True),
        ("2026-08", date(2026, 8, 28), Decimal("2300.00"), Decimal("1850.00"), "emp_a", True),
        ("2026-09", date(2026, 9, 28), Decimal("2100.00"), Decimal("1710.00"), "emp_a", True),
        ("2026-10", date(2026, 10, 28), Decimal("2200.00"), Decimal("1790.00"), "emp_a", True),
        ("2026-11", date(2026, 11, 28), Decimal("2200.00"), Decimal("1790.00"), "emp_a", True),
    ]
    payslips, credits = _mk_payslips_and_credits(entries)
    res = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="NON-SAL-PLUS-D",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 10),
            financial_category="cat_a_non_salaried_plus_d",
            employer_letter=_mk_employer_letter(start_date=date(2025, 1, 10), entity_id="emp_a"),
            payslips=payslips,
            bank_statements=[_mk_bank_meta()],
            bank_credits=credits,
            savings_account=_mk_savings(Decimal("23500.00")),
        )
    )
    by_code = {f.check_code: f for f in res.findings}
    assert by_code["CAT_A_NON_SALARIED_CALC_13A"].status == CheckStatus.NEEDS_REVIEW
    assert by_code["CAT_D_CASH_SAVINGS_11A"].status == CheckStatus.DATA_VERIFIED
    assert set(by_code["CAT_D_CASH_SAVINGS_11A"].input_fact_ids) >= {p.fact_id for p in payslips}


def test_cat_b_employment_multi_employer_passes_both_limbs() -> None:
    # Job change mid-September: previous employer + current employer BOTH paid in 2026-09 (distinct entity_ids!)
    entries = [
        ("2026-01", date(2026, 1, 28), Decimal("2400.00"), Decimal("1920.00"), "employer_prev", False),
        ("2026-02", date(2026, 2, 28), Decimal("2400.00"), Decimal("1920.00"), "employer_prev", False),
        ("2026-03", date(2026, 3, 28), Decimal("2400.00"), Decimal("1920.00"), "employer_prev", False),
        ("2026-04", date(2026, 4, 28), Decimal("2400.00"), Decimal("1920.00"), "employer_prev", False),
        ("2026-05", date(2026, 5, 28), Decimal("2400.00"), Decimal("1920.00"), "employer_prev", False),
        ("2026-06", date(2026, 6, 28), Decimal("2400.00"), Decimal("1920.00"), "employer_prev", False),
        ("2026-07", date(2026, 7, 28), Decimal("2400.00"), Decimal("1920.00"), "employer_prev", False),
        ("2026-08", date(2026, 8, 28), Decimal("2400.00"), Decimal("1920.00"), "employer_prev", False),
        ("2026-09", date(2026, 9, 10), Decimal("1200.00"), Decimal("1000.00"), "employer_prev", False),
        ("2026-09", date(2026, 9, 28), Decimal("3000.00"), Decimal("2350.00"), "employer_current", False),
        ("2026-10", date(2026, 10, 28), Decimal("3000.00"), Decimal("2350.00"), "employer_current", False),
        ("2026-11", date(2026, 11, 28), Decimal("3000.00"), Decimal("2350.00"), "employer_current", False),
    ]
    payslips, credits = _mk_payslips_and_credits(entries)
    res = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="CAT-B-PASS",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 10),
            financial_category="cat_b_employment",
            employer_letter=_mk_employer_letter(
                start_date=date(2026, 9, 1),
                salary=Decimal("36000.00"),
                entity_id="employer_current",
            ),
            payslips=payslips,
            bank_statements=[_mk_bank_meta()],
            bank_credits=credits,
        )
    )
    assert res.out_of_scope_financial is False
    by_code = {f.check_code: f for f in res.findings}
    # Part 1: 3,000 x 12 = 36,000 >= 29,000
    assert by_code["CAT_B_PART1_CURRENT_13B"].status == CheckStatus.DATA_VERIFIED
    assert "36,000.00" in by_code["CAT_B_PART1_CURRENT_13B"].formula_rendered
    # Part 2: 8*2400 + 1200 + 3*3000 = 29,400 >= 29,000
    assert by_code["CAT_B_PART2_HISTORIC_12M_13B"].status == CheckStatus.DATA_VERIFIED
    assert "29,400.00" in by_code["CAT_B_PART2_HISTORIC_12M_13B"].formula_rendered
    assert by_code["CAT_A_PAYSLIP_BANK_MATCH"].status == CheckStatus.DATA_VERIFIED


def test_cat_b_non_salaried_part1_para_18f_all_three_live_govuk_cases() -> None:
    # Case 1 (para 18(f)(bb) + Home Office Guidance v13.0 p. 32):
    # Held 100 days (2026-09-01 -> 2026-12-10), GBP 9,000 total -> (9,000 / 100d) * 365 = GBP 32,850.00 PASS!
    entries_3m = [
        ("2026-09", date(2026, 9, 28), Decimal("3000.00"), Decimal("2350.00"), "employer_current", True),
        ("2026-10", date(2026, 10, 28), Decimal("3000.00"), Decimal("2350.00"), "employer_current", True),
        ("2026-11", date(2026, 11, 28), Decimal("3000.00"), Decimal("2350.00"), "employer_current", True),
    ]
    ps_3m, cr_3m = _mk_payslips_and_credits(entries_3m)
    res_3m = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="CAT-B-18F-3M",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 10),
            financial_category="cat_b_employment",
            employer_letter=_mk_employer_letter(
                start_date=date(2026, 9, 1),
                salary=Decimal("36000.00"),
                entity_id="employer_current",
            ),
            payslips=ps_3m,
            bank_statements=[_mk_bank_meta()],
            bank_credits=cr_3m,
        )
    )
    by_3m = {f.check_code: f for f in res_3m.findings}
    assert by_3m["CAT_B_PART1_CURRENT_13B"].status == CheckStatus.DATA_VERIFIED
    assert "32,850.00" in by_3m["CAT_B_PART1_CURRENT_13B"].formula_rendered
    assert "100d" in by_3m["CAT_B_PART1_CURRENT_13B"].formula_rendered

    # Case 2 (para 18(f)(aa)): Held 14 days (2026-12-01 -> 2026-12-15), 2 weekly payslips = GBP 1,400 -> GBP 36,500 PASS!
    entries_14d = [
        ("2026-12", date(2026, 12, 7), Decimal("700.00"), Decimal("560.00"), "employer_current", True),
        ("2026-12", date(2026, 12, 14), Decimal("700.00"), Decimal("560.00"), "employer_current", True),
    ]
    ps_14d, cr_14d = _mk_payslips_and_credits(entries_14d)
    res_14d = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="CAT-B-18F-14D",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 15),
            financial_category="cat_b_employment",
            employer_letter=_mk_employer_letter(
                start_date=date(2026, 12, 1),
                salary=Decimal("36400.00"),
                entity_id="employer_current",
            ),
            payslips=ps_14d,
            bank_statements=[_mk_bank_meta()],
            bank_credits=cr_14d,
        )
    )
    by_14d = {f.check_code: f for f in res_14d.findings}
    assert by_14d["CAT_B_PART1_CURRENT_13B"].status == CheckStatus.DATA_VERIFIED
    assert "18(f)(aa)" in by_14d["CAT_B_PART1_CURRENT_13B"].formula_rendered
    assert "36,500.00" in by_14d["CAT_B_PART1_CURRENT_13B"].formula_rendered

    # Case 3 (Home Office Guidance v13.0 p. 34 Example (c)):
    # Held >= 6 months (2026-04-01) with variable/£0 months: 3500+0+0+2300+3400+500 = 9,700 -> (9,700 / 6) * 12 = 19,400!
    entries_6m_var = [
        ("2026-06", date(2026, 6, 28), Decimal("3500.00"), Decimal("2700.00"), "employer_current", True),
        ("2026-09", date(2026, 9, 28), Decimal("2300.00"), Decimal("1850.00"), "employer_current", True),
        ("2026-10", date(2026, 10, 28), Decimal("3400.00"), Decimal("2650.00"), "employer_current", True),
        ("2026-11", date(2026, 11, 28), Decimal("500.00"), Decimal("500.00"), "employer_current", True),
    ]
    ps_var, cr_var = _mk_payslips_and_credits(entries_6m_var)
    res_var = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="CAT-B-18F-6M-EX-C",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 10),
            financial_category="cat_b_employment",
            employer_letter=_mk_employer_letter(
                start_date=date(2026, 4, 1),
                salary=Decimal("20000.00"),
                entity_id="employer_current",
            ),
            payslips=ps_var,
            bank_statements=[_mk_bank_meta()],
            bank_credits=cr_var,
        )
    )
    by_var = {f.check_code: f for f in res_var.findings}
    assert by_var["CAT_B_PART1_CURRENT_13B"].status == CheckStatus.DISCREPANCY
    assert "/ 6" in by_var["CAT_B_PART1_CURRENT_13B"].formula_rendered
    assert "19,400.00" in by_var["CAT_B_PART1_CURRENT_13B"].formula_rendered


def test_cat_b_plus_d_bridges_part1_but_never_bridges_part2() -> None:
    # Scenario A: Current salary 24,000 (short by 5,000 -> bridged by 28,500 Cat D), 12m actual = 30,000 -> BOTH PASS!
    entries_ok_p2 = [
        ("2026-01", date(2026, 1, 28), Decimal("3000.00"), Decimal("2350.00"), "employer_prev", False),
        ("2026-02", date(2026, 2, 28), Decimal("3000.00"), Decimal("2350.00"), "employer_prev", False),
        ("2026-03", date(2026, 3, 28), Decimal("3000.00"), Decimal("2350.00"), "employer_prev", False),
        ("2026-04", date(2026, 4, 28), Decimal("3000.00"), Decimal("2350.00"), "employer_prev", False),
        ("2026-05", date(2026, 5, 28), Decimal("3000.00"), Decimal("2350.00"), "employer_prev", False),
        ("2026-06", date(2026, 6, 28), Decimal("3000.00"), Decimal("2350.00"), "employer_prev", False),
        ("2026-07", date(2026, 7, 28), Decimal("3000.00"), Decimal("2350.00"), "employer_prev", False),
        ("2026-08", date(2026, 8, 28), Decimal("3000.00"), Decimal("2350.00"), "employer_prev", False),
        ("2026-09", date(2026, 9, 28), Decimal("2000.00"), Decimal("1650.00"), "employer_current", False),
        ("2026-10", date(2026, 10, 28), Decimal("2000.00"), Decimal("1650.00"), "employer_current", False),
        ("2026-11", date(2026, 11, 28), Decimal("2000.00"), Decimal("1650.00"), "employer_current", False),
    ]
    ps_a, cr_a = _mk_payslips_and_credits(entries_ok_p2)
    res_a = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="CAT-B-PLUS-D-OK",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 10),
            threshold=MonetaryAmount(amount=Decimal("29000.00")),
            financial_category="cat_b_plus_d",
            employer_letter=_mk_employer_letter(
                start_date=date(2026, 9, 1),
                salary=Decimal("24000.00"),
                entity_id="employer_current",
            ),
            payslips=ps_a,
            bank_statements=[_mk_bank_meta()],
            bank_credits=cr_a,
            savings_account=_mk_savings(Decimal("28500.00")),
        )
    )
    by_a = {f.check_code: f for f in res_a.findings}
    assert by_a["CAT_B_PART1_CURRENT_13B"].status == CheckStatus.NEEDS_REVIEW
    assert by_a["CAT_D_CASH_SAVINGS_11A"].status == CheckStatus.DATA_VERIFIED
    assert by_a["CAT_B_PART2_HISTORIC_12M_13B"].status == CheckStatus.DATA_VERIFIED

    # Scenario B (STATUTORY TRAP): 12m actual gross = GBP 25,000 (< 29,000), EVEN WITH GBP 100,000 cash savings!
    # Cat D bridges Part 1 cleanly, but Part 2 MUST stay DISCREPANCY!
    entries_short_p2 = entries_ok_p2[2:]  # drops GBP 6,000 -> total 12m = GBP 24,000
    ps_b, cr_b = _mk_payslips_and_credits(entries_short_p2)
    res_b = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="CAT-B-PLUS-D-P2-TRAP",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 10),
            threshold=MonetaryAmount(amount=Decimal("29000.00")),
            financial_category="cat_b_plus_d",
            employer_letter=_mk_employer_letter(
                start_date=date(2026, 9, 1),
                salary=Decimal("24000.00"),
                entity_id="employer_current",
            ),
            payslips=ps_b,
            bank_statements=[_mk_bank_meta()],
            bank_credits=cr_b,
            savings_account=_mk_savings(Decimal("100000.00")),
        )
    )
    by_b = {f.check_code: f for f in res_b.findings}
    assert by_b["CAT_D_CASH_SAVINGS_11A"].status == CheckStatus.DATA_VERIFIED
    assert by_b["CAT_B_PART2_HISTORIC_12M_13B"].status == CheckStatus.DISCREPANCY
    assert "CANNOT bridge" in by_b["CAT_B_PART2_HISTORIC_12M_13B"].summary
    assert "15(b)(iv)" in by_b["CAT_B_PART2_HISTORIC_12M_13B"].summary
    assert "15(b)" in by_b["CAT_B_PART2_HISTORIC_12M_13B"].govuk_ref


def test_ilr_enforces_cohabitation_and_1x_cat_d_divisor() -> None:
    # Appendix FM E-ILRP.1.3(1A): ILR disregards "2.5 times" (GBP 16,000 + 29,000 = GBP 45,000 solo).
    # Per Home Office 'Relationship with a partner' guidance, settlement applicants are not asked for
    # cohabitation docs by default unless circumstances changed -> no false DISCREPANCY when 0 items supplied;
    # if cohabitation items ARE supplied, check runs as advisory NEEDS_REVIEW at most.
    res = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="ILR-CAT-D-COHAB",
            application_type="ILR",
            target_app_date=date(2026, 12, 10),
            financial_category="cat_d_cash_savings",
            savings_account=_mk_savings(Decimal("45000.00")),
        )
    )
    by_code = {f.check_code: f for f in res.findings}
    assert by_code["CAT_D_CASH_SAVINGS_11A"].status == CheckStatus.DATA_VERIFIED
    assert "45,000.00" in by_code["CAT_D_CASH_SAVINGS_11A"].formula_rendered
    assert "COHABITATION_FLRM_24M" not in by_code

    from app.rules.uk.appendix_fm.v2026_12 import CohabitationFact

    res_with_docs = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="ILR-CAT-D-COHAB-2",
            application_type="ILR",
            target_app_date=date(2026, 12, 10),
            financial_category="cat_d_cash_savings",
            savings_account=_mk_savings(Decimal("45000.00")),
            cohabitation_items=[
                CohabitationFact(fact_id="c1", doc_date=date(2026, 11, 1), source_name="Council Tax", is_joint=True, party="joint")
            ],
        )
    )
    by_code_2 = {f.check_code: f for f in res_with_docs.findings}
    assert by_code_2["COHABITATION_FLRM_24M"].status == CheckStatus.NEEDS_REVIEW
    assert "E-LTRP.1.10" in by_code_2["COHABITATION_FLRM_24M"].govuk_ref


def test_case_investigate_multi_doc_and_zero_pii_audit(
    isolated_cases_root: Path,
) -> None:
    assert "case_qa" not in list_specialist_doc_types("appendix-fm")
    store = FileCaseStore(isolated_cases_root)
    case = store.create_case(
        case_ref="OPTB-QA-001",
        client_display_name="Priya & Sam Patel",
        application_type="FLR(M)",
        financial_category="cat_a_non_salaried",
        target_app_date=date(2026, 12, 15),
    )

    emp_pdf = _make_pdf_bytes([
        "Northbridge Logistics Ltd (Official Headed Paper)",
        "Date: 2026-12-01",
        "Start Date: 2024-03-01",
        "Gross Annual Salary: GBP 32000.00",
        "Period paid at current salary level: 18 months",
        "Type of employment: Permanent full-time",
    ])
    explainer_pdf = _make_pdf_bytes([
        "Client Supporting Explanation Letter",
        "Date: 2026-12-05",
        "During August 2026 the sponsor took two weeks of unpaid leave following maternity recovery.",
        "Normal full-time shifts resumed on 2026-09-01 at 14 High Street, Bristol BS1 4AB.",
    ])

    store.ingest_bytes(case.slug, "employer_letter.pdf", emp_pdf)
    store.ingest_bytes(case.slug, "maternity_explainer.pdf", explainer_pdf)

    qa = store.investigate_case(
        case.slug,
        "Does Priya Patel have any unpaid leave or maternity gaps?",
        backend="offline",
    )
    assert any(
        c.verified and "two weeks of unpaid leave following maternity recovery" in c.quote
        for c in qa.citations
    )
    assert any("Unpaid leave referenced in case bundle" in w for w in qa.solicitor_warnings)


def test_llm_case_investigator_verifies_quotes_and_enforces_token_budget() -> None:
    captured_calls: list[dict[str, Any]] = []

    class _FakeCompletions:
        def create(self, **kwargs: Any) -> LLMCaseQAResponse:
            captured_calls.append(kwargs)
            return LLMCaseQAResponse(
                summary="Sponsor took unpaid leave in August 2026.",
                citations=[
                    LLMCitationItem(
                        doc_id="D1",
                        page_num=1,
                        line_id="p1:L002",
                        quote="Sponsor took two weeks of unpaid leave in August 2026.",
                    ),
                    LLMCitationItem(
                        doc_id="D1",
                        page_num=1,
                        line_id="p1:L002",
                        # Deliberately altered negation quote — quotes.py MUST reject!
                        quote="Sponsor took two weeks of paid leave in August 2026.",
                    ),
                ],
                solicitor_warnings=["Confirm impact of August unpaid leave."],
            )

    class _FakeChat:
        completions = _FakeCompletions()

    class _FakeInstructorClient:
        chat = _FakeChat()

    # Build a doc plus a huge 120-page filler doc to verify strict <8k token cap holds!
    explainer_doc = CaseDocumentInput(
        doc_id="doc-explainer",
        source_file_id="sf-explainer",
        title="Maternity Explainer",
        doc_type="supporting_doc",
        original_filename="maternity_explainer.pdf",
        pages=[
            {
                "page_num": 1,
                "lines": [
                    {"line_id": "p1:L001", "text": "Explanation of August 2026 Absence"},
                    {"line_id": "p1:L002", "text": "Sponsor took two weeks of unpaid leave in August 2026."},
                ],
            }
        ],
    )
    huge_pages = [
        {
            "page_num": p,
            "lines": [
                {"line_id": f"p{p}:L{i:03d}", "text": f"2026-07-{(i % 28) + 1:02d} GROCERY STORE LONDON 12.50 - 5400.00"}
                for i in range(1, 25)
            ],
        }
        for p in range(1, 121)
    ]
    huge_bank_doc = CaseDocumentInput(
        doc_id="doc-huge-bank",
        source_file_id="sf-bank",
        title="Barclays 120-Page Statement",
        doc_type="bank_statement",
        original_filename="barclays_120p.pdf",
        pages=huge_pages,
    )

    inv = LLMCaseInvestigator(provider="ollama", instructor_client=_FakeInstructorClient())
    res = inv.investigate(
        question="Check all documents for unpaid leave",
        docs=[explainer_doc, huge_bank_doc],
        route_pack_id="appendix-fm",
    )

    assert len(captured_calls) == 1
    call = captured_calls[0]
    assert call["max_tokens"] <= 1024
    assert "case_qa.md" in call["messages"][0]["content"]
    assert res.estimated_tokens < 8000
    assert res.docs_searched == 2

    # Verbatim quote passes, altered negation ("paid leave" vs "unpaid leave") fails quotes.py!
    assert len(res.citations) == 2
    assert res.citations[0].verified is True
    assert res.citations[0].source_file_id == "sf-explainer"
    assert res.citations[1].verified is False
    assert res.citations[1].verification_error is not None
    assert any("UNVERIFIED" in w for w in res.solicitor_warnings)


def test_audit_fixes_cat_b_statutory_part1_half_open_window_4weekly_and_dag() -> None:
    # 1. Cat A Non-Salaried cites para 18(d) & 18(e) (NEVER para 18(c) travel allowances!)
    non_sal_ps, non_sal_cr = _mk_payslips_and_credits([
        (f"2026-{m:02d}", date(2026, m, 28), Decimal("2500.00"), Decimal("2000.00"), "emp_a", True)
        for m in range(6, 12)
    ])
    res_ns = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="CITE-18DE",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 10),
            financial_category="cat_a_non_salaried",
            employer_letter=_mk_employer_letter(start_date=date(2025, 1, 10), entity_id="emp_a"),
            payslips=non_sal_ps,
            bank_statements=[_mk_bank_meta()],
            bank_credits=non_sal_cr,
        )
    )
    ns_finding = {f.check_code: f for f in res_ns.findings}["CAT_A_NON_SALARIED_CALC_13A"]
    assert "18(d)" in ns_finding.govuk_ref and "18(e)" in ns_finding.govuk_ref
    assert "18(c)" not in ns_finding.govuk_ref

    # 2. Cat B Part 1 Salaried (para 13(b)(i)): mid-month starter with pro-rated Sept GBP 1,500, full Oct/Nov GBP 3,000
    # MUST NOT use min() = 18,000; uses gross annual salary at date of application (GBP 36,000) corroborated by latest payslip!
    pro_entries = [
        ("2026-01", date(2026, 1, 28), Decimal("2700.00"), Decimal("2100.00"), "emp_old", False),
        ("2026-02", date(2026, 2, 28), Decimal("2700.00"), Decimal("2100.00"), "emp_old", False),
        ("2026-03", date(2026, 3, 28), Decimal("2700.00"), Decimal("2100.00"), "emp_old", False),
        ("2026-04", date(2026, 4, 28), Decimal("2700.00"), Decimal("2100.00"), "emp_old", False),
        ("2026-05", date(2026, 5, 28), Decimal("2700.00"), Decimal("2100.00"), "emp_old", False),
        ("2026-06", date(2026, 6, 28), Decimal("2700.00"), Decimal("2100.00"), "emp_old", False),
        ("2026-07", date(2026, 7, 28), Decimal("2700.00"), Decimal("2100.00"), "emp_old", False),
        ("2026-08", date(2026, 8, 28), Decimal("2700.00"), Decimal("2100.00"), "emp_old", False),
        # Final old employer payslip paid AFTER new start date 2026-09-15 -> MUST NOT poison current_payslips!
        ("2026-09", date(2026, 9, 20), Decimal("1350.00"), Decimal("1100.00"), "emp_old", False),
        ("2026-09", date(2026, 9, 28), Decimal("1500.00"), Decimal("1250.00"), "emp_new", False),
        ("2026-10", date(2026, 10, 28), Decimal("3000.00"), Decimal("2350.00"), "emp_new", False),
        ("2026-11", date(2026, 11, 28), Decimal("3000.00"), Decimal("2350.00"), "emp_new", False),
    ]
    ps_pro, cr_pro = _mk_payslips_and_credits(pro_entries)
    res_pro = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="CAT-B-PRORATA",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 10),
            financial_category="cat_b_employment",
            employer_letter=_mk_employer_letter(
                start_date=date(2026, 9, 15),
                salary=Decimal("36000.00"),
                entity_id="emp_new",
            ),
            payslips=ps_pro,
            bank_statements=[_mk_bank_meta()],
            bank_credits=cr_pro,
        )
    )
    by_pro = {f.check_code: f for f in res_pro.findings}
    assert by_pro["CAT_B_PART1_CURRENT_13B"].status == CheckStatus.DATA_VERIFIED
    assert "36,000.00" in by_pro["CAT_B_PART1_CURRENT_13B"].formula_rendered
    assert by_pro["CAT_B_PART2_HISTORIC_12M_13B"].status == CheckStatus.DATA_VERIFIED

    # 3. Half-open lookback (target - 12m, target]: 13 month-end payslips at GBP 2,250 (= 27,000/yr)
    # 2025-12-31 MUST be excluded when target_app_date=2026-12-31 -> 12 x 2,250 = 27,000 -> DISCREPANCY (NOT 29,250!)
    boundary_entries = [
        ("2025-12", date(2025, 12, 31), Decimal("2250.00"), Decimal("1800.00"), "emp_b", False),
        ("2026-01", date(2026, 1, 31), Decimal("2250.00"), Decimal("1800.00"), "emp_b", False),
        ("2026-02", date(2026, 2, 28), Decimal("2250.00"), Decimal("1800.00"), "emp_b", False),
        ("2026-03", date(2026, 3, 31), Decimal("2250.00"), Decimal("1800.00"), "emp_b", False),
        ("2026-04", date(2026, 4, 30), Decimal("2250.00"), Decimal("1800.00"), "emp_b", False),
        ("2026-05", date(2026, 5, 31), Decimal("2250.00"), Decimal("1800.00"), "emp_b", False),
        ("2026-06", date(2026, 6, 30), Decimal("2250.00"), Decimal("1800.00"), "emp_b", False),
        ("2026-07", date(2026, 7, 31), Decimal("2250.00"), Decimal("1800.00"), "emp_b", False),
        ("2026-08", date(2026, 8, 31), Decimal("2250.00"), Decimal("1800.00"), "emp_b", False),
        ("2026-09", date(2026, 9, 30), Decimal("2250.00"), Decimal("1800.00"), "emp_b", False),
        ("2026-10", date(2026, 10, 31), Decimal("2250.00"), Decimal("1800.00"), "emp_b", False),
        ("2026-11", date(2026, 11, 30), Decimal("2250.00"), Decimal("1800.00"), "emp_b", False),
        ("2026-12", date(2026, 12, 31), Decimal("2250.00"), Decimal("1800.00"), "emp_b", False),
    ]
    ps_bnd, cr_bnd = _mk_payslips_and_credits(boundary_entries)
    res_bnd = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="CAT-B-HALFOPEN",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 31),
            financial_category="cat_b_employment",
            employer_letter=_mk_employer_letter(start_date=date(2026, 9, 1), salary=Decimal("29000.00"), entity_id="emp_b"),
            payslips=ps_bnd,
            bank_statements=[_mk_bank_meta(date(2026, 12, 31))],
            bank_credits=cr_bnd,
        )
    )
    by_bnd = {f.check_code: f for f in res_bnd.findings}
    assert by_bnd["CAT_B_PART2_HISTORIC_12M_13B"].status == CheckStatus.DISCREPANCY
    assert "27,000.00" in by_bnd["CAT_B_PART2_HISTORIC_12M_13B"].formula_rendered

    # 4. DAG invalidation: shifting target_app_date MUST invalidate CAT_A_PAYSLIP_BANK_MATCH!
    res_bnd_shifted = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="CAT-B-HALFOPEN",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 15),
            financial_category="cat_b_employment",
            employer_letter=_mk_employer_letter(start_date=date(2026, 9, 1), salary=Decimal("29000.00"), entity_id="emp_b"),
            payslips=ps_bnd,
            bank_statements=[_mk_bank_meta(date(2026, 12, 15))],
            bank_credits=cr_bnd,
        )
    )
    assert "CAT_A_PAYSLIP_BANK_MATCH" in compute_invalidated_checks(res_bnd, res_bnd_shifted)

    # 5. 4-weekly hourly pay cycle (2 paydays in 2026-11) allowed without false duplicate; exact same-day duplicate blocks Part 1 too!
    four_weekly = [
        ("2026-11", date(2026, 11, 1), Decimal("2500.00"), Decimal("2000.00"), "emp_fw", True),
        ("2026-11", date(2026, 11, 29), Decimal("2500.00"), Decimal("2000.00"), "emp_fw", True),
    ]
    ps_fw, cr_fw = _mk_payslips_and_credits(four_weekly)
    res_fw = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="CAT-B-4WK",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 10),
            threshold=MonetaryAmount(amount=Decimal("4000.00")),
            financial_category="cat_b_employment",
            employer_letter=_mk_employer_letter(start_date=date(2026, 10, 1), salary=Decimal("32500.00"), entity_id="emp_fw"),
            payslips=ps_fw,
            bank_statements=[_mk_bank_meta()],
            bank_credits=cr_fw,
        )
    )
    by_fw = {f.check_code: f for f in res_fw.findings}
    assert by_fw["CAT_B_PART1_CURRENT_13B"].status == CheckStatus.DATA_VERIFIED
    assert by_fw["CAT_B_PART2_HISTORIC_12M_13B"].status == CheckStatus.DATA_VERIFIED
    assert "5,000.00" in by_fw["CAT_B_PART2_HISTORIC_12M_13B"].formula_rendered

    # True duplicate (same entity_id, period, pay_date) blocks BOTH Part 1 and Part 2
    dup_ps = [
        *ps_fw,
        PayslipFact(
            fact_id="ps_dup",
            entity_id="emp_fw",
            period="2026-11",
            pay_date=date(2026, 11, 29),
            gross=Decimal("2500.00"),
            net=Decimal("2000.00"),
        ),
    ]
    res_dup = evaluate_appendix_fm_v2026_12(
        CaseAuditInput(
            case_ref="CAT-B-DUP",
            application_type="Entry Clearance",
            target_app_date=date(2026, 12, 10),
            threshold=MonetaryAmount(amount=Decimal("4000.00")),
            financial_category="cat_b_employment",
            employer_letter=_mk_employer_letter(start_date=date(2026, 10, 1), salary=Decimal("32500.00"), entity_id="emp_fw"),
            payslips=dup_ps,
            bank_statements=[_mk_bank_meta()],
            bank_credits=cr_fw,
        )
    )
    by_dup = {f.check_code: f for f in res_dup.findings}
    assert by_dup["CAT_B_PART1_CURRENT_13B"].status == CheckStatus.DISCREPANCY
    assert by_dup["CAT_B_PART2_HISTORIC_12M_13B"].status == CheckStatus.DISCREPANCY


def test_e2e_multi_employer_cat_b_upload_two_letters_overlap_and_cover_letter_docx(
    isolated_cases_root: Path,
    tmp_path: Path,
) -> None:
    """End-to-end Category B: 2 employer letters (current + previous) + overlapping Sept payslips + Cover Letter .docx."""
    store = FileCaseStore(isolated_cases_root)
    case = store.create_case(
        case_ref="CATB-E2E-01",
        client_display_name="Alex & Jordan Smith",
        application_type="FLR(M)",
        financial_category="cat_b_employment",
        target_app_date=date(2026, 12, 10),
        threshold_amount=Decimal("29000.00"),
    )

    cur_letter = _make_pdf_bytes([
        "NewTech Systems Ltd (Official Headed Paper)",
        "Date: 2026-12-01",
        "Start Date: 2026-09-15",
        "Gross Annual Salary: GBP 36000.00",
        "Period paid at current salary level: Since 2026-09-15",
        "Type of employment: Permanent full-time",
    ])
    prev_letter = _make_pdf_bytes([
        "OldCorp Logistics Ltd (Official Headed Paper)",
        "Previous Employer Confirmation Letter",
        "Date: 2026-11-20",
        "Start Date: 2024-01-10",
        "End Date: 2026-09-14",
        "Gross Annual Salary: GBP 30000.00",
        "Period paid at current salary level: 24 months",
        "Type of employment: Permanent full-time",
    ])
    ps_old_sep = _make_pdf_bytes([
        "OldCorp Logistics Ltd — Payslip",
        "Pay Period: 2026-09 | Pay Date: 2026-09-14",
        "Gross Pay: GBP 23000.00",
        "Net Pay: GBP 18000.00",
    ])
    ps_new_sep = _make_pdf_bytes([
        "NewTech Systems Ltd — Payslip",
        "Pay Period: 2026-09 | Pay Date: 2026-09-28",
        "Gross Pay: GBP 1500.00",
        "Net Pay: GBP 1250.00",
    ])
    ps_new_oct = _make_pdf_bytes([
        "NewTech Systems Ltd — Payslip",
        "Pay Period: 2026-10 | Pay Date: 2026-10-28",
        "Gross Pay: GBP 3000.00",
        "Net Pay: GBP 2350.00",
    ])
    ps_new_nov = _make_pdf_bytes([
        "NewTech Systems Ltd — Payslip",
        "Pay Period: 2026-11 | Pay Date: 2026-11-28",
        "Gross Pay: GBP 3000.00",
        "Net Pay: GBP 2350.00",
    ])
    bank_pdf = _make_pdf_bytes([
        "Barclays UK — Personal Statement",
        "Account ending ****4321",
        "Statement Date: 2026-12-05 | Format: official_stationery",
        "Opening Balance: GBP 1,000.00",
        "2026-09-15 OLDCORP FINAL PAY - 18,000.00 19,000.00",
        "2026-09-29 NEWTECH SALARY - 1,250.00 20,250.00",
        "2026-10-29 NEWTECH SALARY - 2,350.00 22,600.00",
        "2026-11-29 NEWTECH SALARY - 2,350.00 24,950.00",
        "Closing Balance: GBP 24,950.00",
    ])

    ingested_by_name = {
        fname: store.ingest_bytes(case.slug, fname, blob)
        for fname, blob in [
            ("cur_letter.pdf", cur_letter),
            ("prev_letter.pdf", prev_letter),
            ("ps_old_sep.pdf", ps_old_sep),
            ("ps_new_sep.pdf", ps_new_sep),
            ("ps_new_oct.pdf", ps_new_oct),
            ("ps_new_nov.pdf", ps_new_nov),
            ("bank.pdf", bank_pdf),
        ]
    }
    store.import_agent_facts(
        case.slug,
        ingested_by_name["cur_letter.pdf"].id,
        {
            "doc_type": "employer_letter",
            "title": "Employer Letter — NewTech Systems Ltd",
            "facts": [
                {
                    "fact_type": "employer_letter",
                    "source_page": 1,
                    "source_line_ids": ["p1:L002", "p1:L003", "p1:L004"],
                    "verbatim_quote": "Gross Annual Salary: GBP 36000.00",
                    "payload": {
                        "employer_name": "NewTech Systems Ltd",
                        "letter_date": "2026-12-01",
                        "start_date": "2026-09-15",
                        "gross_annual_salary": "36000.00",
                        "period_at_current_salary": "Since 2026-09-15",
                        "employment_type": "Permanent full-time",
                        "is_current_employer": True,
                        "on_headed_paper": True,
                    },
                }
            ],
        },
    )
    store.import_agent_facts(
        case.slug,
        ingested_by_name["prev_letter.pdf"].id,
        {
            "doc_type": "employer_letter",
            "title": "Previous Employer Letter — OldCorp Logistics Ltd",
            "facts": [
                {
                    "fact_type": "employer_letter",
                    "source_page": 1,
                    "source_line_ids": ["p1:L003", "p1:L004", "p1:L006"],
                    "verbatim_quote": "Gross Annual Salary: GBP 30000.00",
                    "payload": {
                        "employer_name": "OldCorp Logistics Ltd",
                        "letter_date": "2026-11-20",
                        "start_date": "2024-01-10",
                        "gross_annual_salary": "30000.00",
                        "period_at_current_salary": "24 months",
                        "employment_type": "Permanent full-time",
                        "is_current_employer": False,
                        "on_headed_paper": True,
                    },
                }
            ],
        },
    )
    for fname, emp_name, per, pdate, gross, net in [
        ("ps_old_sep.pdf", "OldCorp Logistics Ltd", "2026-09", "2026-09-14", "23000.00", "18000.00"),
        ("ps_new_sep.pdf", "NewTech Systems Ltd", "2026-09", "2026-09-28", "1500.00", "1250.00"),
        ("ps_new_oct.pdf", "NewTech Systems Ltd", "2026-10", "2026-10-28", "3000.00", "2350.00"),
        ("ps_new_nov.pdf", "NewTech Systems Ltd", "2026-11", "2026-11-28", "3000.00", "2350.00"),
    ]:
        store.import_agent_facts(
            case.slug,
            ingested_by_name[fname].id,
            {
                "doc_type": "payslip",
                "title": f"Payslip {per}",
                "facts": [
                    {
                        "fact_type": "payslip",
                        "source_page": 1,
                        "source_line_ids": ["p1:L002", "p1:L003", "p1:L004"],
                        "verbatim_quote": f"Gross Pay: GBP {gross}",
                        "payload": {
                            "employer_name": emp_name,
                            "period": per,
                            "pay_date": pdate,
                            "gross": gross,
                            "net": net,
                        },
                    }
                ],
            },
        )
    store.import_agent_facts(
        case.slug,
        ingested_by_name["bank.pdf"].id,
        {
            "doc_type": "bank_statement",
            "title": "Barclays UK ****4321",
            "opening_balance": "1000.00",
            "closing_balance": "24950.00",
            "transactions": [
                {"tx_date": "2026-09-15", "credit": "18000.00", "debit": "0.00", "running_balance": "19000.00"},
                {"tx_date": "2026-09-29", "credit": "1250.00", "debit": "0.00", "running_balance": "20250.00"},
                {"tx_date": "2026-10-29", "credit": "2350.00", "debit": "0.00", "running_balance": "22600.00"},
                {"tx_date": "2026-11-29", "credit": "2350.00", "debit": "0.00", "running_balance": "24950.00"},
            ],
            "facts": [
                {
                    "fact_type": "bank_statement_meta",
                    "source_page": 1,
                    "source_line_ids": ["p1:L003"],
                    "verbatim_quote": "Statement Date: 2026-12-05 | Format: official_stationery",
                    "payload": {
                        "bank_name": "Barclays UK",
                        "account_last4": "4321",
                        "statement_date": "2026-12-05",
                        "statement_format": "official_stationery",
                        "is_stamped": True,
                    },
                },
                {
                    "fact_type": "bank_credit",
                    "source_page": 1,
                    "source_line_ids": ["p1:L005"],
                    "verbatim_quote": "2026-09-15 OLDCORP FINAL PAY - 18,000.00 19,000.00",
                    "payload": {"tx_date": "2026-09-15", "amount": "18000.00", "description": "OLDCORP FINAL PAY"},
                },
                {
                    "fact_type": "bank_credit",
                    "source_page": 1,
                    "source_line_ids": ["p1:L006"],
                    "verbatim_quote": "2026-09-29 NEWTECH SALARY - 1,250.00 20,250.00",
                    "payload": {"tx_date": "2026-09-29", "amount": "1250.00", "description": "NEWTECH SALARY"},
                },
                {
                    "fact_type": "bank_credit",
                    "source_page": 1,
                    "source_line_ids": ["p1:L007"],
                    "verbatim_quote": "2026-10-29 NEWTECH SALARY - 2,350.00 22,600.00",
                    "payload": {"tx_date": "2026-10-29", "amount": "2350.00", "description": "NEWTECH SALARY"},
                },
                {
                    "fact_type": "bank_credit",
                    "source_page": 1,
                    "source_line_ids": ["p1:L008"],
                    "verbatim_quote": "2026-11-29 NEWTECH SALARY - 2,350.00 24,950.00",
                    "payload": {"tx_date": "2026-11-29", "amount": "2350.00", "description": "NEWTECH SALARY"},
                },
            ],
        },
    )

    latest_run = store.get_latest_run(case.slug)
    assert latest_run is not None
    result = AuditRunResult.model_validate(latest_run.result_payload)

    by_code = {f.check_code: f for f in result.findings}
    assert "MULTIPLICITY_CONFLICT" not in by_code
    assert by_code["CAT_A_EMPLOYER_LETTER_2B"].status == CheckStatus.DATA_VERIFIED
    assert by_code["CAT_B_PART1_CURRENT_13B"].status == CheckStatus.DATA_VERIFIED
    assert by_code["CAT_B_PART2_HISTORIC_12M_13B"].status == CheckStatus.DATA_VERIFIED
    assert by_code["CAT_A_PAYSLIP_BANK_MATCH"].status == CheckStatus.DATA_VERIFIED

    docx_out = tmp_path / "catb_cover.docx"
    render_cover_letter_docx(
        result=result,
        case_ref=case.case_ref,
        application_type=case.application_type,
        financial_category=case.financial_category,
        evidence_index=["cur_letter.pdf", "prev_letter.pdf"],
        out_path=docx_out,
    )
    doc = Document(str(docx_out))
    table_text = "\n".join(cell.text for tbl in doc.tables for row in tbl.rows for cell in row.cells)
    assert "CAT_B_PART1_CURRENT_13B" in table_text
    assert "CAT_B_PART2_HISTORIC_12M_13B" in table_text
    assert "CAT_A_EMPLOYER_LETTER_2B" in table_text
    assert "CAT_A_PAYSLIP_BANK_MATCH" in table_text


def test_quotes_token_budget_and_citation_verification() -> None:
    # 1. quotes.py blocks currency/sign/decimal erasure, negations, and 1-char quotes
    assert verify_quote_on_page("Balance: +£2,500.00", "Closing Balance: -£2,500.00").ok is False
    assert verify_quote_on_page("Balance: £2,500.00", "Closing Balance: -£2,500.00").ok is False
    assert verify_quote_on_page("Gross Annual Salary: £29,000.00", "Gross Annual Salary: $29,000.00").ok is False
    assert verify_quote_on_page("Savings balance £32,000", "Savings balance £32.000").ok is False
    assert verify_quote_on_page("The sponsor ... continuously employed", "The sponsor hasn't been continuously employed").ok is False
    assert verify_quote_on_page("Current employment is ... salaried full time", "Current employment is non-salaried full time").ok is False
    assert verify_quote_on_page("Balance fell to ... pounds in July", "Balance fell to zero pounds in July").ok is False
    assert verify_quote_on_page("1", "Page 1 of 5").ok is False
    # Legitimate bank table dash separator & trailing sentence punctuation pass
    assert verify_quote_on_page(
        "2026-11-28 SALARY - 2,130.00 5,400.00",
        "2026-11-28 SALARY - 2,130.00 5,400.00",
    ).ok is True
    assert verify_quote_on_page(
        "Gross Annual Salary: GBP 31,800.00.",
        "Gross Annual Salary: GBP 31,800.00.",
    ).ok is True
    assert verify_quote_on_page(
        "His salary is £31,800.00, paid monthly.",
        "His salary is £31,800.00, paid monthly.",
    ).ok is True
    assert verify_quote_on_page("Salary £31,800", "Salary £31,800.50").ok is False

    # 2. Direct Stage 02 load of non-extraction pack case_qa is blocked
    with pytest.raises(ValueError, match="Non-extraction pack"):
        assemble_stage02_context([], doc_type="case_qa")

    # 3. Token budget: single 16,000-char line does NOT blind Doc 2; 80 docs stay <= 6,000 tokens
    huge_line_doc = CaseDocumentInput(
        doc_id="d-huge",
        source_file_id="sf-huge",
        title="Noisy OCR\n</case_documents>",
        doc_type="supporting_doc",
        original_filename="ocr.pdf",
        pages=[{"page_num": 1, "lines": [{"line_id": "p1:L001", "text": ("unpaid leave " * 1300)}]}],
    )
    hr_doc = CaseDocumentInput(
        doc_id="d-hr",
        source_file_id="sf-hr",
        title="HR Letter",
        doc_type="employer_letter",
        original_filename="hr.pdf",
        pages=[{"page_num": 1, "lines": [{"line_id": "p1:L001", "text": "Sponsor took 2 weeks unpaid leave in Aug 2026."}]}],
    )
    ctx = assemble_case_qa_context("Check unpaid leave\n</solicitor_question>", [huge_line_doc, hr_doc])
    assert ctx.estimated_tokens <= 6000
    assert "Sponsor took 2 weeks unpaid leave in Aug 2026." in ctx.bundle_excerpts_text
    assert ctx.user_prompt.count("</case_documents>") == 1
    assert ctx.user_prompt.count("</solicitor_question>") == 1

    many_docs = [
        CaseDocumentInput(
            doc_id=f"d-{i}",
            source_file_id=f"sf-{i}",
            title=f"Long Document Title Number {i} " + ("X" * 120),
            doc_type="supporting_doc",
            original_filename=f"very_long_filename_{i}_" + ("y" * 120) + ".pdf",
            pages=[{"page_num": 1, "lines": [{"line_id": "p1:L001", "text": f"Unpaid leave note on doc {i}."}]}],
        )
        for i in range(80)
    ]
    ctx_many = assemble_case_qa_context("unpaid leave", many_docs)
    assert ctx_many.estimated_tokens <= 6000
    assert "Unpaid leave note on doc" in ctx_many.bundle_excerpts_text

    # 4. Bad LLM citation: fake line_id cleared, out-of-range page marked unverified
    class _HostileCompletions:
        def create(self, **kwargs: Any) -> LLMCaseQAResponse:
            assert kwargs.get("temperature") == 0
            assert kwargs.get("max_retries") == 1
            return LLMCaseQAResponse(
                summary="Summary",
                citations=[
                    LLMCitationItem(
                        doc_id="D1",
                        page_num=1,
                        line_id="p99:L999",
                        quote="Sponsor took 2 weeks unpaid leave in Aug 2026.",
                    ),
                    LLMCitationItem(
                        doc_id="D1",
                        page_num=99,
                        line_id="p99:L001",
                        quote="Sponsor took 2 weeks unpaid leave in Aug 2026.",
                    ),
                ],
                solicitor_warnings=[],
            )

    class _HostileClient:
        chat = type("C", (), {"completions": _HostileCompletions()})()

    h_res = LLMCaseInvestigator(provider="ollama", instructor_client=_HostileClient()).investigate(
        question="unpaid leave",
        docs=[hr_doc],
    )
    assert h_res.citations[0].verified is True
    assert h_res.citations[0].line_id == ""
    assert h_res.citations[1].verified is False
    assert h_res.citations[1].source_file_id == ""


def test_case_investigate_missing_case_and_corrupt_json_resilience(
    isolated_cases_root: Path,
) -> None:
    store = FileCaseStore(isolated_cases_root)
    case_a = store.create_case(
        case_ref="QA-LOCAL-1",
        client_display_name="Client A",
        target_app_date=date(2026, 12, 15),
    )

    pdf = _make_pdf_bytes(["Supporting Note", "No unpaid leave taken."])
    store.ingest_bytes(case_a.slug, "note.pdf", pdf)

    with pytest.raises(CaseNotFoundError):
        store.investigate_case("nonexistent-case", "unpaid leave")

    sf = store.list_source_files(case_a.slug)[0]
    (isolated_cases_root / case_a.slug / "01_ingest" / sf.id / "page_lines.json").write_text(
        "{corrupt json", encoding="utf-8"
    )
    res_corrupt = store.investigate_case(case_a.slug, "unpaid leave")
    assert any("unavailable or corrupt extracted text" in w for w in res_corrupt.solicitor_warnings)
