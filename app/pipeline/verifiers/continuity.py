"""Deterministic bank math continuity and page-sequence completeness verifier.

Catches silent OCR errors (e.g., £2,900 -> £29,000), reverse-chronological layouts,
negative credits/debits, and missing/corrupted statement pages before Stage 03 trusts bank math.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from app.pipeline.verifiers.quotes import (
    extract_canonical_dates,
    extract_canonical_decimals,
    extract_canonical_month_days,
    extract_canonical_years,
)

PAGE_OF_RE = re.compile(r"\b(?:page|sheet|p\.?)\s*(\d+)\s*(?:of|/)\s*(\d+)\b", re.IGNORECASE)
BARE_SLASH_PAGE_RE = re.compile(r"^\s*(\d{1,3})\s*/\s*(\d{1,3})\s*$")
MAX_PLAUSIBLE_STATEMENT_PAGES = 500


@dataclass(frozen=True)
class BankTxRow:
    row_id: str
    tx_date: str
    credit: Decimal
    debit: Decimal
    running_balance: Decimal | None = None
    page_num: int = 1


@dataclass(frozen=True)
class StatementPeriodInput:
    statement_id: str
    opening_balance: Decimal
    closing_balance: Decimal
    transactions: list[BankTxRow]
    page_footer_texts: list[str]


@dataclass(frozen=True)
class ContinuityIssue:
    code: str
    statement_id: str
    page_num: int | None
    message: str
    escalate_to_ocr: bool = True


def _eval_tx_order(
    stmt_id: str,
    opening: Decimal,
    closing: Decimal,
    txs: list[BankTxRow],
    tolerance: Decimal,
) -> list[ContinuityIssue]:
    issues: list[ContinuityIssue] = []
    running = opening
    net_total = opening
    for tx in txs:
        net_total = net_total + tx.credit - tx.debit
        running = running + tx.credit - tx.debit
        if tx.running_balance is not None and abs(running - tx.running_balance) > tolerance:
            issues.append(
                ContinuityIssue(
                    code="ROW_RUNNING_BALANCE_MISMATCH",
                    statement_id=stmt_id,
                    page_num=tx.page_num,
                    message=(
                        f"Row {tx.row_id} ({tx.tx_date}): expected running balance GBP {running:.2f}, "
                        f"extracted GBP {tx.running_balance:.2f}."
                    ),
                )
            )
            # Resync running balance so 1 OCR typo on page 1 does not cascade across pages 2..N
            running = tx.running_balance

    if abs(net_total - closing) > tolerance:
        issues.append(
            ContinuityIssue(
                code="CLOSING_BALANCE_MISMATCH",
                statement_id=stmt_id,
                page_num=None,
                message=(
                    f"Statement {stmt_id}: opening + credits - debits = GBP {net_total:.2f}, "
                    f"but closing balance extracted as GBP {closing:.2f}."
                ),
            )
        )
    return issues


def _parse_footer_page_pair(footer: str) -> tuple[int, int] | None:
    if m := PAGE_OF_RE.search(footer):
        return int(m.group(1)), int(m.group(2))
    if m := BARE_SLASH_PAGE_RE.match(footer):
        return int(m.group(1)), int(m.group(2))
    return None


def _tx_date_order(tx_list: Sequence[BankTxRow]) -> str:
    """Return 'asc', 'desc', 'unsorted', or 'unknown' based on parsed transaction dates."""
    parsed: list[date] = []
    for tx in tx_list:
        dts = extract_canonical_dates(tx.tx_date)
        if not dts:
            return "unknown"
        parsed.append(min(dts))
    if len(parsed) < 2:
        return "asc"
    is_asc = all(a <= b for a, b in itertools.pairwise(parsed))
    is_desc = all(a >= b for a, b in itertools.pairwise(parsed))
    if is_asc:
        return "asc"
    if is_desc:
        return "desc"
    return "unsorted"


def _select_chronological_order(
    statement_id: str,
    opening_balance: Decimal,
    closing_balance: Decimal,
    tx_list: Sequence[BankTxRow],
    tolerance: Decimal,
) -> tuple[list[BankTxRow], list[ContinuityIssue]]:
    """Choose true chronological order using tx_date first so reverse-chronological statements cannot mask Cat D dips."""
    txs = list(tx_list)
    order = _tx_date_order(txs)
    if order == "unsorted":
        fwd_issues = _eval_tx_order(statement_id, opening_balance, closing_balance, txs, tolerance)
        unsorted_issue = ContinuityIssue(
            code="UNSORTED_TRANSACTIONS",
            statement_id=statement_id,
            page_num=txs[0].page_num if txs else None,
            message=(
                f"Statement {statement_id} transaction dates are neither chronological nor reverse-chronological; "
                "verify true transaction order before relying on minimum daily balance."
            ),
            escalate_to_ocr=False,
        )
        return txs, [unsorted_issue, *fwd_issues]

    if order == "desc" and len(txs) >= 2:
        rev = list(reversed(txs))
        rev_issues = _eval_tx_order(statement_id, opening_balance, closing_balance, rev, tolerance)
        return rev, rev_issues

    fwd_issues = _eval_tx_order(statement_id, opening_balance, closing_balance, txs, tolerance)
    if fwd_issues and order == "unknown" and len(txs) >= 2:
        rev = list(reversed(txs))
        rev_issues = _eval_tx_order(statement_id, opening_balance, closing_balance, rev, tolerance)
        if len(rev_issues) < len(fwd_issues):
            return rev, rev_issues
    return txs, fwd_issues


def verify_bank_continuity(
    statements: list[StatementPeriodInput],
    tolerance: Decimal = Decimal("0.01"),
) -> list[ContinuityIssue]:
    """Verify row-level running balances, opening+credits-debits==closing, chaining, & Page X of Y."""
    issues: list[ContinuityIssue] = []

    prev_closing: Decimal | None = None
    prev_stmt_id: str | None = None

    for stmt in statements:
        if prev_closing is not None and abs(prev_closing - stmt.opening_balance) > tolerance:
            issues.append(
                ContinuityIssue(
                    code="STATEMENT_CHAIN_BREAK",
                    statement_id=stmt.statement_id,
                    page_num=1,
                    message=(
                        f"Previous statement ({prev_stmt_id}) closing balance GBP {prev_closing:.2f} "
                        f"does not match opening balance GBP {stmt.opening_balance:.2f}."
                    ),
                )
            )

        for tx in stmt.transactions:
            if tx.credit < 0 or tx.debit < 0:
                issues.append(
                    ContinuityIssue(
                        code="NEGATIVE_TX_AMOUNT",
                        statement_id=stmt.statement_id,
                        page_num=tx.page_num,
                        message=(
                            f"Row {tx.row_id} ({tx.tx_date}) has negative credit/debit "
                            f"(credit={tx.credit}, debit={tx.debit}); use non-negative amounts."
                        ),
                    )
                )

        _, order_issues = _select_chronological_order(
            stmt.statement_id, stmt.opening_balance, stmt.closing_balance, stmt.transactions, tolerance
        )
        issues.extend(order_issues)

        # Page X of Y / Sheet X of Y / X/Y integrity: catch conflicting totals, OOM bogus totals, duplicates, gaps, & ordering
        parsed_pages: list[tuple[int, int]] = []
        for footer in stmt.page_footer_texts:
            pair = _parse_footer_page_pair(footer)
            if pair is not None:
                parsed_pages.append(pair)

        if parsed_pages:
            declared_totals = {tot for _, tot in parsed_pages}
            if (
                len(declared_totals) > 1
                or any(tot < 1 or tot > MAX_PLAUSIBLE_STATEMENT_PAGES for tot in declared_totals)
            ):
                issues.append(
                    ContinuityIssue(
                        code="INVALID_PAGE_TOTAL_SEQUENCE",
                        statement_id=stmt.statement_id,
                        page_num=None,
                        message=f"Statement {stmt.statement_id} has conflicting or invalid page totals: {sorted(declared_totals)}.",
                        escalate_to_ocr=True,
                    )
                )
            else:
                expected_total = next(iter(declared_totals))
                page_nums = [pg for pg, _ in parsed_pages]
                invalid_nums = [pg for pg in page_nums if pg < 1 or pg > expected_total]
                if invalid_nums:
                    issues.append(
                        ContinuityIssue(
                            code="INVALID_PAGE_NUMBER",
                            statement_id=stmt.statement_id,
                            page_num=invalid_nums[0],
                            message=f"Statement {stmt.statement_id} contains out-of-range page number(s): {invalid_nums} (expected 1..{expected_total}).",
                            escalate_to_ocr=True,
                        )
                    )
                if len(set(page_nums)) < len(page_nums):
                    issues.append(
                        ContinuityIssue(
                            code="DUPLICATE_STATEMENT_PAGES",
                            statement_id=stmt.statement_id,
                            page_num=None,
                            message=f"Statement {stmt.statement_id} contains duplicate page numbers: {page_nums}.",
                            escalate_to_ocr=False,
                        )
                    )
                elif page_nums != sorted(page_nums):
                    issues.append(
                        ContinuityIssue(
                            code="OUT_OF_ORDER_STATEMENT_PAGES",
                            statement_id=stmt.statement_id,
                            page_num=page_nums[0],
                            message=f"Statement {stmt.statement_id} pages are out of order: {page_nums}.",
                            escalate_to_ocr=False,
                        )
                    )
                missing = sorted(set(range(1, expected_total + 1)) - set(page_nums))
                if missing:
                    issues.append(
                        ContinuityIssue(
                            code="MISSING_STATEMENT_PAGES",
                            statement_id=stmt.statement_id,
                            page_num=missing[0],
                            message=(
                                f"Statement {stmt.statement_id} declares {expected_total} pages, "
                                f"but page(s) {missing} are missing."
                            ),
                            escalate_to_ocr=False,
                        )
                    )

        prev_closing = stmt.closing_balance
        prev_stmt_id = stmt.statement_id

    return issues


def extract_page_footers_from_page_lines(pages: Sequence[Mapping[str, Any]]) -> list[str]:
    """Deterministically extract Page X of Y / Sheet X of Y / X/Y footers from page_lines.json."""
    footers: list[str] = []
    for page in pages:
        lines = [str(ln.get("text", "")).strip() for ln in (page.get("lines") or []) if str(ln.get("text", "")).strip()]
        if not lines:
            continue
        # Scan bottom 4 lines first (most UK bank statements), then top 3 header lines
        candidates = list(reversed(lines[-4:])) + lines[:3]
        for cand in candidates:
            if _parse_footer_page_pair(cand) is not None:
                footers.append(cand)
                break
    return footers


def compute_lowest_balance_from_statement(
    opening_balance: Decimal,
    closing_balance: Decimal,
    transactions: Sequence[BankTxRow],
    tolerance: Decimal = Decimal("0.01"),
) -> Decimal:
    """Deterministically derive the minimum balance observed across opening, closing, and chronologically ordered tx rows."""
    tx_list = list(transactions)
    chosen, _ = _select_chronological_order("_min", opening_balance, closing_balance, tx_list, tolerance)

    observed: list[Decimal] = [opening_balance, closing_balance]
    running = opening_balance
    for tx in chosen:
        running = running + tx.credit - tx.debit
        observed.append(running)
        if tx.running_balance is not None:
            observed.append(tx.running_balance)
            running = tx.running_balance
    return min(observed)


_SUMMARY_LINE_RE = re.compile(
    r"\b(?:opening\s+balance|closing\s+balance|brought\s+forward|carried\s+forward|"
    r"statement\s+date|statement\s+period|holding\s+start|account\s+ending|page\s+\d+\s+of\s+\d+)\b",
    re.IGNORECASE,
)
_MONETARY_2DP_RE = re.compile(r"\b\d+(?:,\d{2,3})*\.\d{2}\b")


def verify_statement_grounding(
    opening_balance: Decimal,
    closing_balance: Decimal,
    transactions: Sequence[BankTxRow],
    pages: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Deterministically verify opening/closing balances & imported transactions against page_lines.json (RT-CRIT-01)."""
    lines: list[str] = []
    for p in pages:
        for ln in p.get("lines") or []:
            txt = str(ln.get("text", "")).strip()
            if txt:
                lines.append(txt)
    if not lines:
        return ["Statement has no extractable digital text; verify opening/closing balances and transactions visually."]

    full_text = "\n".join(lines)
    doc_decimals = extract_canonical_decimals(full_text)
    doc_dates = extract_canonical_dates(full_text)
    doc_month_days = extract_canonical_month_days(full_text)
    doc_years = extract_canonical_years(full_text)
    issues: list[str] = []

    op_q = opening_balance.quantize(Decimal("0.01"))
    cl_q = closing_balance.quantize(Decimal("0.01"))
    if op_q not in doc_decimals:
        issues.append(f"Opening balance ({op_q}) not found verbatim in statement text.")
    if cl_q not in doc_decimals:
        issues.append(f"Closing balance ({cl_q}) not found verbatim in statement text.")

    ungrounded_tx_amt = 0
    ungrounded_tx_date = 0
    for tx in transactions:
        if tx.credit > 0 and tx.credit.quantize(Decimal("0.01")) not in doc_decimals:
            ungrounded_tx_amt += 1
        if (
            tx.debit > 0
            and tx.debit.quantize(Decimal("0.01")) not in doc_decimals
            and (-tx.debit).quantize(Decimal("0.01")) not in doc_decimals
        ):
            ungrounded_tx_amt += 1
        if tx.running_balance is not None and tx.running_balance.quantize(Decimal("0.01")) not in doc_decimals:
            ungrounded_tx_amt += 1
        tx_dts = extract_canonical_dates(tx.tx_date)
        if tx_dts:
            date_ok = bool(tx_dts & doc_dates) or any(
                dt.year in doc_years and (dt.month, dt.day) in doc_month_days for dt in tx_dts
            )
            if not date_ok:
                ungrounded_tx_date += 1

    if ungrounded_tx_amt:
        issues.append(
            f"{ungrounded_tx_amt} imported transaction amount/running-balance value(s) not found in statement text."
        )
    if ungrounded_tx_date:
        issues.append(f"{ungrounded_tx_date} imported transaction date(s) not found in statement text.")

    # Catch cherry-picking / omitted dip rows: count statement body lines with both a date/month-day and >=2 monetary (.dd) amounts
    tx_like_lines = 0
    for ln in lines:
        if _SUMMARY_LINE_RE.search(ln):
            continue
        if (extract_canonical_dates(ln) or extract_canonical_month_days(ln)) and len(
            _MONETARY_2DP_RE.findall(ln)
        ) >= 2:
            tx_like_lines += 1
    if tx_like_lines > len(transactions):
        issues.append(
            f"Statement text contains {tx_like_lines} transaction-like line(s), "
            f"but only {len(transactions)} transaction row(s) were supplied for continuity verification."
        )

    return issues
