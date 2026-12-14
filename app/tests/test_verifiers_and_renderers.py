"""Tests for quotes.py, bank continuity math, PII redaction, and Stage 04 renderers."""

from __future__ import annotations

import zipfile
from decimal import Decimal
from pathlib import Path

from docx import Document

from app.pipeline.renderers import (
    render_client_chase_checklist,
    render_cover_letter_docx,
    render_redacted_audit_export,
)
from app.pipeline.verifiers.continuity import (
    BankTxRow,
    StatementPeriodInput,
    verify_bank_continuity,
)
from app.pipeline.verifiers.quotes import redact_uk_pii, verify_quote_on_page
from app.rules.uk.appendix_fm.v2026_12 import evaluate_appendix_fm_v2026_12
from app.tests.test_appendix_fm_v2026_12 import _input_from_spec

FACTORY_ROOT = Path(__file__).resolve().parents[2] / "factory"


def test_quotes_verifier_passes_verbatim_and_blocks_dropped_negation() -> None:
    page = "This letter confirms the employee is not on unpaid leave and has permanent employment."
    ok = verify_quote_on_page("the employee is not on unpaid leave", page)
    assert ok.ok is True

    # Dropping 'not' inside an ellipsis cut MUST fail!
    bad = verify_quote_on_page("the employee is ... on unpaid leave", page)
    assert bad.ok is False
    assert bad.error is not None and "negation" in bad.error


def test_quotes_word_boundaries_prevent_substring_match() -> None:
    bad_substr = verify_quote_on_page("paid leave", "The employee is currently on unpaid leave.")
    assert bad_substr.ok is False


def test_uk_pii_redactor_masks_sort_code_account_nino_passport_iban() -> None:
    raw = (
        "IBAN GB29 NWBK 6016 1331 9268 19 Sort 20-45-18 Account 12345678 "
        "NI QQ 12 34 56 C Passport No: 543219876 Passport expired on 2026-01-01"
    )
    redacted = redact_uk_pii(raw)
    assert "GB29" not in redacted
    assert "[REDACTED-IBAN]" in redacted
    assert "20-45-18" not in redacted
    assert "12345678" not in redacted
    assert "****5678" in redacted
    assert "QQ 12 34 56 C" not in redacted
    assert "[REDACTED-NI]" in redacted
    assert "543219876" not in redacted
    # Non-PII prose & ISO date remain intact
    assert "Passport expired on 2026-01-01" in redacted


def test_bank_continuity_catches_ocr_digit_error_and_missing_or_duplicate_pages() -> None:
    clean = StatementPeriodInput(
        statement_id="s1",
        opening_balance=Decimal("1000.00"),
        closing_balance=Decimal("3145.40"),
        transactions=[
            BankTxRow("r1", "2026-10-28", Decimal("2145.40"), Decimal("0.00"), Decimal("3145.40"), page_num=1),
        ],
        page_footer_texts=["Page 1 of 1"],
    )
    assert verify_bank_continuity([clean]) == []

    broken = StatementPeriodInput(
        statement_id="s2",
        opening_balance=Decimal("1000.00"),
        closing_balance=Decimal("3145.40"),
        transactions=[
            BankTxRow("r1", "2026-10-28", Decimal("21454.00"), Decimal("0.00"), Decimal("3145.40"), page_num=1),
        ],
        page_footer_texts=["Page 1 of 3", "Page 3 of 3"],
    )
    codes = {i.code for i in verify_bank_continuity([broken])}
    assert {"ROW_RUNNING_BALANCE_MISMATCH", "CLOSING_BALANCE_MISMATCH", "MISSING_STATEMENT_PAGES"} <= codes

    conflicting = StatementPeriodInput(
        statement_id="s_conflict",
        opening_balance=Decimal("100.00"),
        closing_balance=Decimal("100.00"),
        transactions=[],
        page_footer_texts=["Page 1 of 2", "Page 2 of 3"],
    )
    assert "INVALID_PAGE_TOTAL_SEQUENCE" in {i.code for i in verify_bank_continuity([conflicting])}

    duplicate = StatementPeriodInput(
        statement_id="s_dup",
        opening_balance=Decimal("100.00"),
        closing_balance=Decimal("100.00"),
        transactions=[],
        page_footer_texts=["Page 1 of 2", "Page 1 of 2"],
    )
    dup_codes = {i.code for i in verify_bank_continuity([duplicate])}
    assert {"DUPLICATE_STATEMENT_PAGES", "MISSING_STATEMENT_PAGES"} <= dup_codes


def test_stage04_renderers_produce_clean_chase_docx_and_redacted_audit_zip(tmp_path: Path) -> None:
    case = _input_from_spec("cat-a-29day-breach")
    result = evaluate_appendix_fm_v2026_12(case)

    chase = render_client_chase_checklist(result, "Alex", "Sterling Immigration LLP", FACTORY_ROOT)
    assert "stamp every page" in chase
    assert "28 days" in chase

    docx_path = render_cover_letter_docx(
        result=result,
        case_ref=case.case_ref,
        application_type=case.application_type,
        financial_category=case.financial_category,
        evidence_index=["Employer Letter", "Payslips Jun–Nov 2026", "Monzo Bank Statement"],
        out_path=tmp_path / "cover_letter.docx",
        factory_root=FACTORY_ROOT,
    )
    doc = Document(str(docx_path))
    full_docx_text = "\n".join(p.text for p in doc.paragraphs)
    assert "[SOLICITOR TO DRAFT:" in full_docx_text

    payload, zip_path = render_redacted_audit_export(
        result=result,
        case_ref="CODA-2026-0002 (Sort 20-45-18)",
        check_run_id="run-001",
        zip_out_path=tmp_path / "audit_export.zip",
        factory_root=FACTORY_ROOT,
    )
    assert "20-45-18" not in payload["case_ref"]
    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        assert {"audit_data.json", "03_audit/check.md", "rules/fm_se_v2026_12.yaml"} <= names


def test_out_of_scope_chase_clearly_flags_manual_review() -> None:
    case = _input_from_spec("cat-b-out-of-scope")
    result = evaluate_appendix_fm_v2026_12(case)
    chase = render_client_chase_checklist(result, "Sam", "Local Review", FACTORY_ROOT)
    assert "No missing" not in chase
    assert "MANUAL REVIEW NEEDED" in chase


def test_4auditor_quotes_continuity_redaction_and_docx_c0_regressions(tmp_path: Path) -> None:
    # 1. quotes.py blocks cross-line sign hijacks, Unicode/spaced minus, parens, plain ints, slash dates & neg ellipses;
    #    allows verbatim hyphenated ranges & prefix tokens
    assert verify_quote_on_page("Closing Balance: £1,200.00", "Closing Balance: -£1,200.00\nDeposit: £1,200.00").ok is False
    assert verify_quote_on_page("Closing Balance: £2,500.00", "Closing Balance: \u2212£2,500.00").ok is False
    assert verify_quote_on_page("Closing Balance: £2,500.00", "Closing Balance: - £2,500.00").ok is False
    assert verify_quote_on_page("Closing Balance: £2,500.00", "Closing Balance: (£2,500.00)").ok is False
    assert verify_quote_on_page("Overdraft balance 500 GBP", "Overdraft balance -500 GBP").ok is False
    assert verify_quote_on_page("Date: 2026/12/01", "Date: 2026-12-01").ok is False
    assert verify_quote_on_page("Account balance ... as of today", "Account balance is -£5,000.00 as of today").ok is False
    assert verify_quote_on_page("Salary band: £28,000-£32,000", "Salary band: £28,000-£32,000").ok is True
    assert verify_quote_on_page("Payment BACS-2,450.00 received", "Payment BACS-2,450.00 received").ok is True

    # 2. continuity.py handles reverse-chronological statements, Sheet X of Y footers, negative tx, out-of-order & OOM totals
    rev = StatementPeriodInput(
        statement_id="monzo_rev",
        opening_balance=Decimal("1000.00"),
        closing_balance=Decimal("3000.00"),
        transactions=[
            BankTxRow("r1", "2026-11-28", Decimal("2500.00"), Decimal("0.00"), Decimal("3000.00"), page_num=1),
            BankTxRow("r2", "2026-11-10", Decimal("0.00"), Decimal("500.00"), Decimal("500.00"), page_num=2),
        ],
        page_footer_texts=["Sheet 1 of 4", "Sheet 3 of 4", "Sheet 4 of 4"],
    )
    assert {i.code for i in verify_bank_continuity([rev])} == {"MISSING_STATEMENT_PAGES"}

    bad_stmt = StatementPeriodInput(
        statement_id="bad_neg_oom",
        opening_balance=Decimal("100.00"),
        closing_balance=Decimal("100.00"),
        transactions=[BankTxRow("r1", "2026-11-10", Decimal("-50.00"), Decimal("0.00"), Decimal("50.00"))],
        page_footer_texts=["Page 1 of 20261214"],
    )
    assert {"NEGATIVE_TX_AMOUNT", "INVALID_PAGE_TOTAL_SEQUENCE"} <= {i.code for i in verify_bank_continuity([bad_stmt])}

    # 3. redact_uk_pii redacts DOBs while preserving DD-MM-YY payment dates, plus NI, IBAN, postcode, email & entities
    assert redact_uk_pii("Date of Birth: 15-04-92") == "Date of Birth: [REDACTED-DOB]"
    assert redact_uk_pii("Payment on 28-11-26 of GBP 2,800.00") == "Payment on 28-11-26 of GBP 2,800.00"
    red = redact_uk_pii(
        "NI QQ-12-34-56-C IBAN DE89 3704 0044 0532 0130 00 SW1A 2AA alice@example.com Acme Holdings Ltd",
        extra_terms=["Acme Holdings Ltd"],
    )
    assert "[REDACTED-NI]" in red and "[REDACTED-IBAN]" in red
    assert "[REDACTED-POSTCODE]" in red and "[REDACTED-EMAIL]" in red
    assert "Acme Holdings Ltd" not in red

    # 4. C0 control chars (e.g. pdfminer form feed \x0c) never crash python-docx cover letter generation
    case = _input_from_spec("cat-a-clean")
    result = evaluate_appendix_fm_v2026_12(case)
    out_docx = render_cover_letter_docx(
        result=result,
        case_ref="FM-2026\x0c-001",
        application_type="FLR(M)",
        financial_category="cat_a_salaried",
        evidence_index=["Payslip\x0bNov"],
        out_path=tmp_path / "c0_safe.docx",
        factory_root=FACTORY_ROOT,
    )
    assert out_docx.is_file()
