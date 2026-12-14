#!/usr/bin/env python3
"""Deterministic synthetic UK Appendix FM PDF fixture generator.

Reads JSON specs from fixtures/specs/*.json and renders realistic fake UK
bank statements, payslips, employer letters, and cohabitation bills into
.gitignored fixtures/.build/<case-slug>/. Zero real PII; zero binary PDFs in Git.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parents[2]
SPECS_DIR = ROOT / "fixtures" / "specs"
BUILD_DIR = ROOT / "fixtures" / ".build"


def _draw_bank_statement(out_path: Path, holder: str, stmt: dict[str, Any]) -> None:
    c = canvas.Canvas(str(out_path), pagesize=A4)
    _, h = A4
    y = h - 50
    c.setFont("Helvetica-Bold", 14)
    c.drawString(45, y, f"{stmt['bank_name']} — Personal Statement")
    y -= 20
    c.setFont("Helvetica", 10)
    c.drawString(45, y, f"Account Holder: {holder} | Account ending ****{stmt['account_last4']}")
    y -= 15
    c.drawString(45, y, f"Statement Date: {stmt['statement_date']} | Format: {stmt['statement_format']}")
    y -= 15
    if stmt.get("is_stamped"):
        c.drawString(45, y, "[OFFICIAL BANK BRANCH STAMP — VERIFIED]")
        y -= 15
    if stmt.get("holding_start_date"):
        acc = "Yes" if stmt.get("immediately_accessible", True) else "No"
        sof = "Yes" if stmt.get("signed_source_of_funds", True) else "No"
        c.drawString(
            45,
            y,
            f"Holding Start Date: {stmt['holding_start_date']} | Currency: {stmt.get('currency', 'GBP')} | "
            f"Holder: {stmt.get('holder_role', 'joint')} | Immediately Accessible: {acc} | Signed Source of Funds: {sof}",
        )
        y -= 15
    y -= 10

    bal = Decimal(stmt["opening_balance"])
    c.setFont("Helvetica-Bold", 9.5)
    c.drawString(45, y, f"Opening Balance: GBP {bal:,.2f}")
    y -= 18
    c.drawString(45, y, "Date")
    c.drawString(125, y, "Description")
    c.drawString(325, y, "Debit")
    c.drawString(400, y, "Credit")
    c.drawString(475, y, "Balance")
    y -= 14

    c.setFont("Helvetica", 9.5)
    for tx in stmt["transactions"]:
        cr = Decimal(tx["credit"])
        dr = Decimal(tx["debit"])
        bal = bal + cr - dr
        c.drawString(45, y, tx["date"])
        c.drawString(125, y, tx["desc"])
        c.drawString(325, y, f"{dr:,.2f}" if dr else "-")
        c.drawString(400, y, f"{cr:,.2f}" if cr else "-")
        c.drawString(475, y, f"{bal:,.2f}")
        y -= 14

    y -= 10
    c.setFont("Helvetica-Bold", 10)
    c.drawString(45, y, f"Closing Balance: GBP {bal:,.2f}")
    c.drawString(475, 30, "Page 1 of 1")
    c.showPage()
    c.save()


def _draw_payslip(out_path: Path, sponsor: str, employer_name: str, ps: dict[str, Any]) -> None:
    c = canvas.Canvas(str(out_path), pagesize=A4)
    _, h = A4
    y = h - 55
    c.setFont("Helvetica-Bold", 13)
    c.drawString(45, y, f"{employer_name} — PAYSLIP")
    y -= 22
    c.setFont("Helvetica", 10)
    c.drawString(45, y, f"Employee: {sponsor}")
    y -= 16
    c.drawString(45, y, f"Pay Period: {ps['period']} | Pay Date: {ps['pay_date']}")
    y -= 16
    c.drawString(45, y, f"Gross Pay: GBP {Decimal(ps['gross']):,.2f}")
    y -= 16
    c.drawString(45, y, f"Net Pay: GBP {Decimal(ps['net']):,.2f}")
    c.drawString(475, 30, "Page 1 of 1")
    c.showPage()
    c.save()


def _draw_employer_letter(out_path: Path, sponsor: str, emp: dict[str, Any]) -> None:
    c = canvas.Canvas(str(out_path), pagesize=A4)
    _, h = A4
    y = h - 55
    c.setFont("Helvetica-Bold", 13)
    c.drawString(45, y, f"{emp['name']} (Official Headed Paper)")
    y -= 24
    c.setFont("Helvetica", 10)
    c.drawString(45, y, f"Date: {emp['letter_date']}")
    y -= 22
    c.drawString(45, y, "To UK Visas and Immigration,")
    y -= 18
    lines = [
        f"This letter confirms that {sponsor} is employed by {emp['name']}.",
        f"Start Date: {emp['start_date']}.",
        f"Gross Annual Salary: GBP {Decimal(emp['gross_annual_salary']):,.2f}.",
        f"Period paid at current salary level: {emp['period_at_current_salary']}.",
    ]
    if emp.get("employment_type"):
        lines.append(f"Type of employment: {emp['employment_type']}.")
    for line in lines:
        c.drawString(45, y, line)
        y -= 16
    c.drawString(475, 30, "Page 1 of 1")
    c.showPage()
    c.save()


def _draw_cohabitation_bill(out_path: Path, sponsor: str, applicant: str, idx: int, item: dict[str, Any]) -> None:
    c = canvas.Canvas(str(out_path), pagesize=A4)
    _, h = A4
    y = h - 55
    c.setFont("Helvetica-Bold", 13)
    c.drawString(45, y, f"{item['source']} — Account Statement #{idx}")
    y -= 22
    c.setFont("Helvetica", 10)
    addressee = f"{sponsor} & {applicant}" if item["joint"] else sponsor
    c.drawString(45, y, f"Account Holder(s): {addressee}")
    y -= 16
    c.drawString(45, y, f"Address: {item['address']}")
    y -= 16
    c.drawString(45, y, f"Document Date: {item['date']}")
    c.drawString(475, 30, "Page 1 of 1")
    c.showPage()
    c.save()


def build_all() -> list[Path]:
    generated: list[Path] = []
    for spec_path in sorted(SPECS_DIR.glob("*.json")):
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        out_dir = BUILD_DIR / spec["case_slug"]
        out_dir.mkdir(parents=True, exist_ok=True)

        if emp := spec.get("employer"):
            p = out_dir / "employer_letter.pdf"
            _draw_employer_letter(p, spec["sponsor_name"], emp)
            generated.append(p)
            for ps in spec.get("payslips", []):
                pp = out_dir / f"payslip_{ps['period']}.pdf"
                _draw_payslip(pp, spec["sponsor_name"], emp["name"], ps)
                generated.append(pp)

        for i, stmt in enumerate(spec.get("bank_statements", []), start=1):
            bp = out_dir / f"bank_statement_{i}_{stmt['account_last4']}.pdf"
            _draw_bank_statement(bp, spec["sponsor_name"], stmt)
            generated.append(bp)

        if sav := spec.get("savings_account"):
            sp = out_dir / f"savings_statement_{sav['account_last4']}.pdf"
            _draw_bank_statement(sp, f"{spec['sponsor_name']} & {spec['applicant_name']}", sav)
            generated.append(sp)

        for i, item in enumerate(spec.get("cohabitation_items", []), start=1):
            cp = out_dir / f"cohab_{i:02d}_{item['date']}.pdf"
            _draw_cohabitation_bill(cp, spec["sponsor_name"], spec["applicant_name"], i, item)
            generated.append(cp)

    return generated


def _find_line(pages: list[dict[str, Any]], needle: str) -> dict[str, Any] | None:
    low = needle.lower()
    for p in pages:
        for ln in p.get("lines") or []:
            if low in str(ln.get("text", "")).lower():
                return {"page_num": int(p.get("page_num", 1)), **ln}
    return None


def build_demo_import_payload(
    filename: str,
    spec: dict[str, Any],
    pages: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a line-grounded `coda import-facts` JSON payload for a generated synthetic fixture PDF."""
    emp = spec.get("employer") or {}

    if filename == "employer_letter.pdf" and emp:
        date_ln = _find_line(pages, f"Date: {emp['letter_date']}")
        start_ln = _find_line(pages, f"Start Date: {emp['start_date']}")
        sal_ln = _find_line(pages, "Gross Annual Salary:")
        lids = [ln["line_id"] for ln in (date_ln, start_ln, sal_ln) if ln is not None]
        quote = sal_ln["text"] if sal_ln else ""
        return {
            "doc_type": "employer_letter",
            "title": f"Employer Letter — {emp['name']}",
            "summary": f"Employer confirmation letter from {emp['name']} dated {emp['letter_date']}.",
            "key_dates": [emp["letter_date"], emp["start_date"]],
            "quotes": [{"quote": quote, "source_line_ids": [sal_ln["line_id"]], "page_num": 1}] if sal_ln else [],
            "facts": [
                {
                    "fact_type": "employer_letter",
                    "source_page": 1,
                    "source_line_ids": lids,
                    "verbatim_quote": quote,
                    "payload": {
                        "employer_name": emp["name"],
                        "earner": "partner",
                        "letter_date": emp["letter_date"],
                        "start_date": emp["start_date"],
                        "gross_annual_salary": emp["gross_annual_salary"],
                        "period_at_current_salary": emp["period_at_current_salary"],
                        "employment_type": emp.get("employment_type"),
                        "is_current_employer": True,
                        "on_headed_paper": bool(emp.get("on_headed_paper", True)),
                    },
                }
            ],
        }

    if filename.startswith("payslip_") and filename.endswith(".pdf"):
        period = filename.removeprefix("payslip_").removesuffix(".pdf")
        ps = next((p for p in spec.get("payslips", []) if p["period"] == period), None)
        if ps:
            per_ln = _find_line(pages, f"Pay Period: {ps['period']}")
            gross_ln = _find_line(pages, "Gross Pay:")
            net_ln = _find_line(pages, "Net Pay:")
            lids = [ln["line_id"] for ln in (per_ln, gross_ln, net_ln) if ln is not None]
            quote = gross_ln["text"] if gross_ln else ""
            return {
                "doc_type": "payslip",
                "title": f"Payslip {ps['period']}",
                "summary": f"Monthly payslip for {ps['period']} (pay date {ps['pay_date']}).",
                "key_dates": [ps["pay_date"]],
                "quotes": [{"quote": quote, "source_line_ids": [gross_ln["line_id"]], "page_num": 1}] if gross_ln else [],
                "facts": [
                    {
                        "fact_type": "payslip",
                        "source_page": 1,
                        "source_line_ids": lids,
                        "verbatim_quote": quote,
                        "payload": {
                            "employer_name": emp.get("name"),
                            "earner": "partner",
                            "period": ps["period"],
                            "pay_date": ps["pay_date"],
                            "gross": ps["gross"],
                            "net": ps["net"],
                            "is_hourly_or_variable": False,
                        },
                    }
                ],
            }

    if filename.startswith("bank_statement_") and filename.endswith(".pdf"):
        for idx, stmt in enumerate(spec.get("bank_statements", []), start=1):
            if filename == f"bank_statement_{idx}_{stmt['account_last4']}.pdf":
                stmt_ln = _find_line(pages, f"Statement Date: {stmt['statement_date']}")
                bal = Decimal(stmt["opening_balance"])
                tx_payloads: list[dict[str, Any]] = []
                facts: list[dict[str, Any]] = [
                    {
                        "fact_type": "bank_statement_meta",
                        "source_page": 1,
                        "source_line_ids": [stmt_ln["line_id"]] if stmt_ln else [],
                        "verbatim_quote": stmt_ln["text"] if stmt_ln else "",
                        "payload": {
                            "bank_name": stmt["bank_name"],
                            "account_last4": stmt["account_last4"],
                            "account_holder_role": "partner",
                            "statement_date": stmt["statement_date"],
                            "statement_format": stmt["statement_format"],
                            "is_stamped": bool(stmt.get("is_stamped", False)),
                            "has_bank_letter": bool(stmt.get("has_bank_letter", False)),
                        },
                    }
                ]
                for tx in stmt["transactions"]:
                    cr = Decimal(tx["credit"])
                    dr = Decimal(tx["debit"])
                    bal = bal + cr - dr
                    tx_payloads.append({
                        "tx_date": tx["date"],
                        "credit": str(cr),
                        "debit": str(dr),
                        "running_balance": str(bal),
                        "page_num": 1,
                    })
                    if cr > 0:
                        tx_ln = _find_line(pages, f"{tx['date']} {tx['desc']}")
                        facts.append({
                            "fact_type": "bank_credit",
                            "source_page": 1,
                            "source_line_ids": [tx_ln["line_id"]] if tx_ln else [],
                            "verbatim_quote": tx_ln["text"] if tx_ln else "",
                            "payload": {
                                "tx_date": tx["date"],
                                "amount": str(cr),
                                "description": tx["desc"],
                            },
                        })
                return {
                    "doc_type": "bank_statement",
                    "title": f"{stmt['bank_name']} ****{stmt['account_last4']}",
                    "summary": f"Personal bank statement ({stmt['statement_date']}) with {len(tx_payloads)} transactions.",
                    "key_dates": [stmt["statement_date"]],
                    "opening_balance": stmt["opening_balance"],
                    "closing_balance": str(bal),
                    "transactions": tx_payloads,
                    "facts": facts,
                }

    if filename.startswith("cohab_") and filename.endswith(".pdf"):
        for idx, item in enumerate(spec.get("cohabitation_items", []), start=1):
            if filename == f"cohab_{idx:02d}_{item['date']}.pdf":
                date_ln = _find_line(pages, f"Document Date: {item['date']}")
                holder_ln = _find_line(pages, "Account Holder")
                lids = [ln["line_id"] for ln in (holder_ln, date_ln) if ln is not None]
                return {
                    "doc_type": "cohabitation",
                    "title": f"Cohabitation — {item['source']} ({item['date']})",
                    "summary": f"{'Joint' if item['joint'] else 'Individual'} address bill from {item['source']}.",
                    "key_dates": [item["date"]],
                    "facts": [
                        {
                            "fact_type": "cohabitation_item",
                            "source_page": 1,
                            "source_line_ids": lids,
                            "verbatim_quote": date_ln["text"] if date_ln else "",
                            "payload": {
                                "doc_date": item["date"],
                                "source_name": item["source"],
                                "is_joint": bool(item["joint"]),
                                "party": "joint" if item["joint"] else "partner",
                            },
                        }
                    ],
                }

    return {"doc_type": "supporting_doc", "title": filename, "summary": f"Supporting document ({filename}).", "facts": []}


if __name__ == "__main__":
    files = build_all()
    print(f"Generated {len(files)} synthetic UK PDF fixtures into {BUILD_DIR}")
