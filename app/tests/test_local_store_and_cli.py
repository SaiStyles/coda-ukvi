"""End-to-end tests for pure-ICM FileCaseStore, Agent-Native `coda` CLI & Local Ollama provider."""

from __future__ import annotations

import io
import json
import os
import random
import subprocess
import sys
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pikepdf
import pytest
from docx import Document
from PIL import Image
from pydantic import ValidationError
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.cases.store import CaseNotFoundError, FileCaseStore
from app.cli import main as cli_main
from app.pipeline.extractors import (
    ExtractedFactCandidate,
    ExtractedQuote,
    LLMClassificationSchema,
    LLMInstructorExtractor,
    LLMWindowExtractionSchema,
)
from app.pipeline.investigator import (
    CaseDocumentInput,
    LLMCaseInvestigator,
    LLMCaseQAResponse,
    LLMCitationItem,
)


def _pdf_bytes(lines: list[str], *, password: str | None = None) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 780
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.showPage()
    c.save()
    raw = buf.getvalue()
    if not password:
        return raw
    out = io.BytesIO()
    with pikepdf.open(io.BytesIO(raw)) as pdf:
        pdf.save(out, encryption=pikepdf.Encryption(user=password, owner=password))
    return out.getvalue()


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (400, 200), color=(240, 244, 248)).save(buf, format="PNG")
    return buf.getvalue()


def test_agent_native_cli_workflow_ingest_import_facts_audit_bundle_export_and_demo(
    isolated_cases_root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. `coda init`
    rc = cli_main([
        "--cases-root",
        str(isolated_cases_root),
        "init",
        "FM-CLI-001",
        "--client",
        "Patel Matter",
        "--app-type",
        "Entry Clearance",
        "--category",
        "cat_a_salaried",
        "--target-date",
        "2026-12-10",
    ])
    assert rc == 0
    slug = json.loads(capsys.readouterr().out)["slug"]
    assert slug == "fm-cli-001"

    # 2. `coda ingest --ingest-only` (lazy PNGs: extracts text fast without pre-rendering digital pages!)
    emp_pdf = tmp_path / "hr_letter.pdf"
    emp_pdf.write_bytes(
        _pdf_bytes([
            "Acme Engineering Ltd (Official Headed Paper)",
            "Date: 2026-12-01",
            "Start Date: 2024-02-01",
            "Gross Annual Salary: GBP 34000.00",
            "Period paid at current salary level: 22 months",
            "Type of employment: Permanent full-time (eligible for annual bonus)",
        ])
    )
    rc = cli_main([
        "--cases-root",
        str(isolated_cases_root),
        "ingest",
        slug,
        "--ingest-only",
        str(emp_pdf),
    ])
    assert rc == 0
    ing_out = json.loads(capsys.readouterr().out)
    assert len(ing_out) == 1
    file_id = ing_out[0]["file_id"]
    assert Path(ing_out[0]["page_lines_json"]).is_file()
    # Digital page was NOT pre-rendered until needed for a crop
    assert not (isolated_cases_root / slug / "01_ingest" / file_id / "pages" / "page_0001.png").exists()

    # 3. Coding agent submits extracted JSON to `coda import-facts` -> Pydantic + quotes.py + on-demand PNG crop + audit!
    agent_json = tmp_path / "agent_facts.json"
    agent_json.write_text(
        json.dumps({
            "doc_type": "employer_letter",
            "title": "Employer Letter — Acme Engineering Ltd",
            "summary": "Confirmed permanent salary GBP 34,000.00; eligible for annual bonus.",
            "quotes": [
                {
                    "quote": "Gross Annual Salary: GBP 34000.00",
                    "page_num": 1,
                    "source_line_ids": ["p1:L004"],
                }
            ],
            "facts": [
                {
                    "fact_type": "employer_letter",
                    "source_page": 1,
                    "source_line_ids": ["p1:L002", "p1:L003", "p1:L004"],
                    "verbatim_quote": "Gross Annual Salary: GBP 34000.00",
                    "payload": {
                        "employer_name": "Acme Engineering Ltd",
                        "letter_date": "2026-12-01",
                        "start_date": "2024-02-01",
                        "gross_annual_salary": "34000.00",
                        "period_at_current_salary": "22 months",
                        "employment_type": "Permanent full-time",
                        "is_current_employer": True,
                        "on_headed_paper": True,
                    },
                }
            ],
        }),
        encoding="utf-8",
    )
    rc = cli_main([
        "--cases-root",
        str(isolated_cases_root),
        "import-facts",
        slug,
        file_id,
        str(agent_json),
    ])
    assert rc == 0
    imp_out = json.loads(capsys.readouterr().out)
    assert imp_out["facts_imported"] == 1

    # Normal text is NOT mangled by nanny censorship, and zoomed PNG proof crop was rendered on demand!
    store = FileCaseStore(isolated_cases_root)
    docs = store.list_logical_documents(slug)
    assert "eligible for annual bonus" in docs[0].dossier_card["summary"]
    facts = store.list_facts(slug)
    assert len(facts) == 1
    assert facts[0].crop_rel_path
    crop_file = isolated_cases_root / slug / facts[0].crop_rel_path
    assert crop_file.is_file() and crop_file.read_bytes()[:4] == b"\x89PNG"

    # 4. `coda audit --json`, `coda ask --json`, `coda bundle`, `coda export` + strict ICM `03_audit/check.md`
    assert cli_main(["--cases-root", str(isolated_cases_root), "audit", slug, "--json"]) == 0
    audit_json = json.loads(capsys.readouterr().out)
    by_code = {f["check_code"]: f for f in audit_json["findings"]}
    assert by_code["CAT_A_EMPLOYER_LETTER_2B"]["status"] == "DATA_VERIFIED"
    check_md_path = isolated_cases_root / slug / "03_audit" / "check.md"
    assert check_md_path.is_file()
    check_md_lines = check_md_path.read_text(encoding="utf-8").splitlines()
    assert check_md_lines[0].startswith(("pass", "fail: "))
    assert "CAT_A_EMPLOYER_LETTER_2B" in "\n".join(check_md_lines)

    assert cli_main(["--cases-root", str(isolated_cases_root), "ask", slug, "salary", "--json"]) == 0
    ask_json = json.loads(capsys.readouterr().out)
    assert any(c["verified"] and "34000.00" in c["quote"] for c in ask_json["citations"])

    out_dir = tmp_path / "exports"
    assert cli_main(["--cases-root", str(isolated_cases_root), "bundle", slug, "--out", str(out_dir)]) == 0
    assert (out_dir / "FM-CLI-001_ukvi_bundle.pdf").is_file()

    assert cli_main(["--cases-root", str(isolated_cases_root), "export", slug, "--out", str(out_dir)]) == 0
    assert (out_dir / "FM-CLI-001_cover_letter_skeleton.docx").is_file()
    assert (out_dir / "redacted_audit_pack.zip").is_file()

    # 5. Optional `coda demo` & `coda delete`
    assert cli_main(["--cases-root", str(isolated_cases_root), "demo"]) == 0
    demo_run = store.get_latest_run("demo-flrm-cat-a")
    assert demo_run is not None
    demo_codes = {f["check_code"]: f["status"] for f in demo_run.result_payload["findings"]}
    assert demo_codes["CAT_A_SALARIED_CALC_13A"] == "DATA_VERIFIED"

    assert cli_main(["--cases-root", str(isolated_cases_root), "delete", "demo-flrm-cat-a", "--yes"]) == 0
    assert not (isolated_cases_root / "demo-flrm-cat-a").exists()


def test_local_store_ram_unlock_error_reporting_and_exports(
    isolated_cases_root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FileCaseStore(isolated_cases_root)
    case = store.create_case(
        case_ref="LOCAL-LIFE-01",
        client_display_name="Alex & Sam Taylor",
        application_type="Entry Clearance",
        financial_category="cat_a_salaried",
        target_app_date=date(2026, 12, 10),
        threshold_amount=Decimal("29000.00"),
    )
    slug = case.slug

    locked_pdf = tmp_path / "locked_hr.pdf"
    locked_pdf.write_bytes(
        _pdf_bytes(
            [
                "Northbridge Ltd (Official Headed Paper)",
                "Date: 2026-12-01",
                "Start Date: 2024-03-01",
                "Gross Annual Salary: GBP 31000.00",
                "Period paid at current salary level: 18 months",
                "Type of employment: Permanent full-time",
            ],
            password="BankSecret!2026",
        )
    )
    scan_png = tmp_path / "scan_receipt.png"
    scan_png.write_bytes(_png_bytes())

    assert (
        cli_main([
            "--cases-root",
            str(isolated_cases_root),
            "ingest",
            slug,
            str(locked_pdf),
            str(scan_png),
        ])
        == 0
    )
    ing_items = json.loads(capsys.readouterr().out)
    locked_item = next(x for x in ing_items if x["filename"] == "locked_hr.pdf")
    assert locked_item["status"] == "PASSWORD_REQUIRED"
    assert "error" in locked_item and "Password-protected" in locked_item["error"]

    # Wrong password exits 1 cleanly; right password unlocks strictly in RAM via stdin & NEVER persists password!
    monkeypatch.setattr(sys, "stdin", io.StringIO("wrong\n"))
    assert (
        cli_main([
            "--cases-root",
            str(isolated_cases_root),
            "unlock",
            slug,
            locked_item["file_id"],
            "--password-stdin",
        ])
        == 1
    )
    assert "Error:" in capsys.readouterr().err

    monkeypatch.setattr(sys, "stdin", io.StringIO("BankSecret!2026\n"))
    assert (
        cli_main([
            "--cases-root",
            str(isolated_cases_root),
            "unlock",
            slug,
            locked_item["file_id"],
            "--password-stdin",
        ])
        == 0
    )
    _ = capsys.readouterr()
    assert store.get_source_file(slug, locked_item["file_id"]).ingest_status == "READY"
    for p in (isolated_cases_root / slug).rglob("*.json"):
        assert "BankSecret!2026" not in p.read_text(encoding="utf-8")

    store.import_agent_facts(
        slug,
        locked_item["file_id"],
        {
            "doc_type": "employer_letter",
            "title": "Employer Letter — Northbridge Ltd",
            "facts": [
                {
                    "fact_type": "employer_letter",
                    "source_page": 1,
                    "source_line_ids": ["p1:L002", "p1:L003", "p1:L004"],
                    "verbatim_quote": "Gross Annual Salary: GBP 31000.00",
                    "payload": {
                        "employer_name": "Northbridge Ltd",
                        "earner": "partner",
                        "letter_date": "2026-12-01",
                        "start_date": "2024-03-01",
                        "gross_annual_salary": "31000.00",
                        "period_at_current_salary": "18 months",
                        "employment_type": "Permanent full-time",
                        "on_headed_paper": True,
                    },
                }
            ],
        },
    )

    # Zoomed PNG proof crop exists on disk (rendered lazily on demand during import-facts)
    emp_fact = store.list_facts(slug)[0]
    crop_path = isolated_cases_root / slug / emp_fact.crop_rel_path
    assert crop_path.is_file() and crop_path.read_bytes()[:4] == b"\x89PNG"

    # Exports work immediately without solicitor sign-off gates
    _, mime, bun_bytes, parts = store.build_ukvi_bundle_bytes(slug)
    assert parts >= 1 and mime in ("application/pdf", "application/zip") and len(bun_bytes) > 0

    docx_bytes = store.build_cover_letter_docx_bytes(slug)
    doc = Document(io.BytesIO(docx_bytes))
    assert any("LOCAL-LIFE-01" in cell.text for t in doc.tables for r in t.rows for cell in r.cells)

    zip_bytes = store.build_redacted_audit_zip_bytes(slug)
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        assert {"audit_data.json", "03_audit/check.md"} <= set(zf.namelist())

    store.delete_case(slug)
    assert not (isolated_cases_root / slug).exists()


def test_path_traversal_and_ollama_provider_wiring(
    isolated_cases_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FileCaseStore(isolated_cases_root)
    with pytest.raises(CaseNotFoundError):
        store.get_case("../etc")

    class _FakeOllamaCompletions:
        def create(self, **kwargs: Any) -> Any:
            model_cls = kwargs["response_model"]
            if model_cls is LLMClassificationSchema:
                return LLMClassificationSchema(doc_type="payslip", title="Payslip 2026-11")
            if model_cls is LLMWindowExtractionSchema:
                return LLMWindowExtractionSchema(
                    title="Payslip 2026-11",
                    summary="Monthly payslip gross GBP 3,000.00.",
                    quotes=[ExtractedQuote(quote="Gross Pay: GBP 3,000.00", page_num=1, source_line_ids=["p1:L002"])],
                    facts=[
                        ExtractedFactCandidate(
                            fact_type="payslip",
                            source_page=1,
                            source_line_ids=["p1:L002"],
                            verbatim_quote="Gross Pay: GBP 3,000.00",
                            payload={
                                "employer_name": "Local Llama Ltd",
                                "period": "2026-11",
                                "pay_date": "2026-11-28",
                                "gross": "3000.00",
                                "net": "2350.00",
                            },
                        )
                    ],
                )
            return LLMCaseQAResponse(
                summary="Payslip shows GBP 3,000.00.",
                citations=[
                    LLMCitationItem(doc_id="D1", page_num=1, line_id="p1:L002", quote="Gross Pay: GBP 3,000.00")
                ],
                solicitor_warnings=[],
            )

    fake_client = type("C", (), {"chat": type("Ch", (), {"completions": _FakeOllamaCompletions()})()})()
    pages = [
        {
            "page_num": 1,
            "lines": [
                {"line_id": "p1:L001", "text": "Local Llama Ltd — Payslip"},
                {"line_id": "p1:L002", "text": "Gross Pay: GBP 3,000.00"},
            ],
        }
    ]
    ext = LLMInstructorExtractor(provider="ollama", instructor_client=fake_client)
    out = ext.classify_and_extract(pages=pages, filename="ps.pdf")
    assert out.doc_type == "payslip"
    assert out.facts[0].entity_key == "emp_local_llama"
    assert Decimal(str(out.facts[0].payload["gross"])) == Decimal("3000.00")

    inv = LLMCaseInvestigator(provider="ollama", instructor_client=fake_client)
    qa = inv.investigate(
        question="What is the gross pay?",
        docs=[
            CaseDocumentInput(
                doc_id="doc1",
                source_file_id="sf1",
                title="Payslip 2026-11",
                doc_type="payslip",
                original_filename="ps.pdf",
                pages=pages,
            )
        ],
    )
    assert qa.backend_used == "ollama"
    assert qa.citations[0].verified is True

    # Ollama reads CODA_OLLAMA_BASE_URL (ignores CODA_AI_BASE_URL bleed) AND permits LAN Ollama hosts cleanly
    monkeypatch.setenv("CODA_AI_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.delenv("CODA_OLLAMA_BASE_URL", raising=False)
    assert LLMInstructorExtractor(provider="ollama").base_url == "http://localhost:11434/v1"
    assert LLMCaseInvestigator(provider="ollama").base_url == "http://localhost:11434/v1"
    lan_ext = LLMInstructorExtractor(provider="ollama", base_url="http://192.168.1.50:11434/v1")
    assert lan_ext.base_url == "http://192.168.1.50:11434/v1"


def test_regressions_nested_import_newline_filename_slug_and_large_image_bundle(
    isolated_cases_root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = FileCaseStore(isolated_cases_root)

    # 1. Invalid thresholds rejected cleanly
    with pytest.raises(ValueError, match="threshold_amount"):
        store.create_case(
            case_ref="BAD-THR",
            client_display_name="Bad",
            target_app_date=date(2026, 12, 10),
            threshold_amount=Decimal("NaN"),
        )
    assert (
        cli_main(["--cases-root", str(isolated_cases_root), "init", "BAD-CLI", "--threshold", "-5"])
        == 1
    )
    assert "Error:" in capsys.readouterr().err

    # 2. Nested `dossier_card` + `continuity` with `credit: null` + literal newline in filename cleaned!
    case = store.create_case(
        case_ref="FM-REG-01",
        client_display_name="Regression Case",
        target_app_date=date(2026, 12, 10),
    )
    stmt_pdf = _pdf_bytes([
        "Barclays Bank Statement",
        "Statement Date: 2026-12-02",
        "Opening Balance: 1000.00",
        "2026-11-10 Debit: 50.00",
        "Closing Balance: 950.00",
    ])
    sf = store.ingest_bytes(case.slug, "Barclays\nStatement 2026.pdf", stmt_pdf, run_extractor=False)
    assert sf.original_filename == "Barclays Statement 2026.pdf"

    doc_rec, fact_recs, _run = store.import_agent_facts(
        case.slug,
        sf.id,
        {
            "doc_type": "bank_statement",
            "dossier_card": {
                "summary": "Statement matches opening - debit = closing.",
                "key_dates": ["2026-12-02"],
                "verified_quotes": [
                    {"quote": "Closing Balance: 950.00", "page_num": 1, "source_line_ids": ["p1:L005"]}
                ],
            },
            "continuity": {
                "opening_balance": "1000.00",
                "closing_balance": "950.00",
                "transactions": [{"tx_date": "2026-11-10", "credit": None, "debit": "50.00", "running_balance": "950.00"}],
            },
            "facts": [
                {
                    "fact_type": "bank_statement_meta",
                    "source_page": 1,
                    "source_line_ids": ["p1:L002"],
                    "verbatim_quote": "Statement Date: 2026-12-02",
                    "payload": {
                        "bank_name": "Barclays",
                        "account_last4": "1234",
                        "statement_date": "2026-12-02",
                        "statement_format": "electronic_pdf",
                        "is_stamped": True,
                    },
                }
            ],
        },
    )
    assert doc_rec.dossier_card["verified_quotes"][0]["verified"] is True
    assert doc_rec.dossier_card["solicitor_flags"] == []
    assert len(fact_recs) == 1

    # 3. Uppercase CLI case_slug writes into canonical lowercase `fm-reg-01/04_exports/`
    assert cli_main(["--cases-root", str(isolated_cases_root), "bundle", "FM-REG-01"]) == 0
    assert (isolated_cases_root / "fm-reg-01" / "04_exports" / "FM-REG-01_ukvi_bundle.pdf").is_file()
    assert not (isolated_cases_root / "FM-REG-01").exists()

    # 4. Oversized noisy smartphone photo (3000x4000) downscales & bundles cleanly under 4.5 MB
    rng = random.Random(7)
    big_img = Image.frombytes("RGB", (3000, 4000), rng.randbytes(3000 * 4000 * 3))
    buf = io.BytesIO()
    big_img.save(buf, format="JPEG", quality=92)
    store.ingest_bytes(case.slug, "phone_photo.jpg", buf.getvalue(), run_extractor=False)
    _fname, _mime, b_bytes, parts = store.build_ukvi_bundle_bytes(case.slug, max_part_bytes=int(4.5 * 1024 * 1024))
    assert parts >= 1
    assert 0 < len(b_bytes) <= int(4.5 * 1024 * 1024)

    # 5. ExtractedFactCandidate rejects source_page < 1
    with pytest.raises(ValidationError):
        ExtractedFactCandidate(fact_type="payslip", payload={}, source_page=0)

    # 6. Executable `./coda` launcher works from outside the repo root
    coda_bin = Path(__file__).resolve().parents[2] / "coda"
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    proc = subprocess.run(
        [str(coda_bin), "--help"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "Coda UKVI" in proc.stdout


def test_empirical_cli_upgrades_what_if_audit_custom_bbox_stale_crop_cleanup_and_mock_notice(
    isolated_cases_root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = FileCaseStore(isolated_cases_root)
    case = store.create_case(
        case_ref="EMP-UPG-01",
        client_display_name="Empirical Upgrade Test",
        application_type="FLR(M)",
        financial_category="cat_a_salaried",
        target_app_date=date(2026, 12, 20),
        threshold_amount=Decimal("29000.00"),
    )

    # 1. Pure digital PDF ingested with --render forces page PNG & surfaces rendered_pngs;
    #    retired `--provider mock` is rejected cleanly by CLI argparse!
    digital_pdf = tmp_path / "digital.pdf"
    digital_pdf.write_bytes(_pdf_bytes(["Barclays Bank Statement", "Statement Date: 2026-12-01"]))
    with pytest.raises(SystemExit) as exc_mock:
        cli_main(["--cases-root", str(isolated_cases_root), "ingest", case.slug, "--provider", "mock", str(digital_pdf)])
    assert exc_mock.value.code == 2
    _ = capsys.readouterr()

    rc = cli_main([
        "--cases-root",
        str(isolated_cases_root),
        "ingest",
        case.slug,
        "--render",
        str(digital_pdf),
    ])
    assert rc == 0
    captured = capsys.readouterr()
    ing_items = json.loads(captured.out)
    assert len(ing_items[0]["rendered_pngs"]) == 1
    assert Path(ing_items[0]["rendered_pngs"][0]).is_file()
    fid = ing_items[0]["file_id"]

    # 2. Custom bbox_norm in import-facts crops exact scan region AND re-import cleans stale crops!
    payload_v1 = {
        "doc_type": "savings_account",
        "title": "Savings Statement",
        "facts": [
            {
                "fact_type": "savings_account",
                "source_page": 1,
                "source_line_ids": [],
                "bbox_norm": [0.1, 0.3, 0.9, 0.7],
                "payload": {
                    "bank_name": "NatWest",
                    "account_last4": "5678",
                    "holder_role": "applicant",
                    "currency_code": "GBP",
                    "holding_start_date": "2026-01-01",
                    "statement_date": "2026-12-01",
                    "lowest_daily_balance_native": "65000.00",
                    "statement_format": "official_stationery",
                    "immediately_accessible": True,
                    "signed_source_of_funds": True,
                },
            }
        ],
    }
    _, facts_v1, _ = store.import_agent_facts(case.slug, fid, payload_v1)
    assert facts_v1[0].bbox_norm == [0.1, 0.3, 0.9, 0.7]
    crop_v1 = isolated_cases_root / case.slug / facts_v1[0].crop_rel_path
    assert crop_v1.is_file()

    # Re-importing the same file MUST delete old crop_v1 so zero stale crops pile up!
    _, facts_v2, _ = store.import_agent_facts(case.slug, fid, payload_v1)
    assert not crop_v1.exists()
    crops_left = list((isolated_cases_root / case.slug / "02_extract" / fid / "crops").glob("crop_*.png"))
    assert len(crops_left) == 1
    assert facts_v2[0].crop_rel_path.endswith(crops_left[0].name)

    # 3. Non-destructive what-if `./coda audit --category cat_d_cash_savings --threshold 18600.00`
    #    evaluates Cat D against £18,600 transitional MIR (floor £62,500 -> £65,000 PASSES!) without mutating case.json!
    rc = cli_main([
        "--cases-root",
        str(isolated_cases_root),
        "audit",
        case.slug,
        "--category",
        "cat_d_cash_savings",
        "--threshold",
        "18600.00",
        "--json",
    ])
    assert rc == 0
    what_if_out = json.loads(capsys.readouterr().out)
    by_code = {f["check_code"]: f for f in what_if_out["findings"]}
    # Image-only scan without continuity transaction rows stays NEEDS_REVIEW (never silent DATA_VERIFIED)
    assert by_code["CAT_D_CASH_SAVINGS_11A"]["status"] == "NEEDS_REVIEW"
    assert "65,000.00" in by_code["CAT_D_CASH_SAVINGS_11A"]["formula_rendered"]
    assert what_if_out["threshold"]["amount"] == "18600.00"
    # Stored case.json & latest_run.json remain untouched at cat_a_salaried / £29,000!
    assert store.get_case(case.slug).financial_category == "cat_a_salaried"
    assert store.get_case(case.slug).threshold_amount == Decimal("29000.00")
    latest = store.get_latest_run(case.slug)
    assert latest is not None and latest.input_snapshot["financial_category"] == "cat_a_salaried"


def test_4auditor_cli_store_and_llm_contract_regressions(
    isolated_cases_root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from app.pipeline.extractors import _merge_multi_window_facts
    from app.pipeline.investigator import _extract_query_terms

    # 1. SET(M) accepted by init + ./coda update persists changes + ./coda files lists statuses
    assert (
        cli_main([
            "--cases-root",
            str(isolated_cases_root),
            "init",
            "SETM-001",
            "--app-type",
            "SET(M)",
            "--category",
            "cat_d_cash_savings",
            "--target-date",
            "2026-12-10",
        ])
        == 0
    )
    slug = json.loads(capsys.readouterr().out)["slug"]
    assert (
        cli_main([
            "--cases-root",
            str(isolated_cases_root),
            "update",
            slug,
            "--threshold",
            "18600.00",
            "--oanda",
            "0.7850",
        ])
        == 0
    )
    upd = json.loads(capsys.readouterr().out)
    assert upd["threshold_amount"] == "18600.00"
    assert upd["oanda_spot_rate"] == "0.7850"

    # 2. Image-only PNG upload + float bbox_norm (1/3) + verbatim_quote keeps high confidence (no false quotes.py fail!)
    scan_png = tmp_path / "scan_savings.png"
    scan_png.write_bytes(_png_bytes())
    assert (
        cli_main([
            "--cases-root",
            str(isolated_cases_root),
            "ingest",
            slug,
            "--ingest-only",
            str(scan_png),
        ])
        == 0
    )
    fid = json.loads(capsys.readouterr().out)[0]["file_id"]
    assert cli_main(["--cases-root", str(isolated_cases_root), "files", slug, "--json"]) == 0
    files_list = json.loads(capsys.readouterr().out)
    assert files_list[0]["file_id"] == fid and files_list[0]["status"] == "READY"

    store = FileCaseStore(isolated_cases_root)
    doc, facts, _ = store.import_agent_facts(
        slug,
        fid,
        {
            "doc_type": "savings_account",
            "title": "USD Savings Scan",
            "summary": "USD savings account held 6+ months.",
            "facts": [
                {
                    "fact_type": "savings_account",
                    "source_page": 1,
                    "bbox_norm": [1 / 3, 0.2, 2 / 3, 0.8],
                    "verbatim_quote": "Lowest Balance USD 60,000.00",
                    "confidence": "0.970",
                    "payload": {
                        "bank_name": "Chase US",
                        "account_last4": "4321",
                        "holder_role": "joint",
                        "currency_code": "USD",
                        "oanda_closing_spot_rate_to_gbp": "0.7850",
                        "holding_start_date": "2026-05-01",
                        "statement_date": "2026-12-01",
                        "lowest_daily_balance_native": "60000.00",
                        "statement_format": "official_stationery",
                        "immediately_accessible": True,
                        "signed_source_of_funds": True,
                    },
                }
            ],
        },
    )
    # Image-only PNG scan facts MUST stay flagged needs_review for visual crop inspection (HIGH-02), without false quote errors
    assert facts[0].needs_review is True
    assert facts[0].confidence == Decimal("0.500")
    assert facts[0].payload["oanda_closing_spot_rate_to_gbp"] == "0.7850"
    assert not any("Quote check flagged" in fl for fl in doc.dossier_card["solicitor_flags"])

    # 3. FAILED ingest does NOT permanently lock out duplicate SHA-256 retry
    sample_pdf = tmp_path / "retry_me.pdf"
    sample_pdf.write_bytes(_pdf_bytes(["Employer Letter Acme Ltd", "Date: 2026-12-01"]))
    # Force an error via offline OpenAI without API key (returns exit 1 + FAILED status)
    rc_fail = cli_main([
        "--cases-root",
        str(isolated_cases_root),
        "ingest",
        slug,
        "--provider",
        "openai",
        str(sample_pdf),
    ])
    assert rc_fail == 1
    assert json.loads(capsys.readouterr().out)[0]["status"] == "FAILED"
    # Retry cleanly with --ingest-only succeeds (no duplicate lockout!)
    rc_retry = cli_main([
        "--cases-root",
        str(isolated_cases_root),
        "ingest",
        slug,
        "--ingest-only",
        str(sample_pdf),
    ])
    assert rc_retry == 0
    assert json.loads(capsys.readouterr().out)[0]["status"] == "READY"

    # 4. LLMWindowExtractionSchema flattens nested continuity/dossier_card & merges multi-window singletons
    nested = LLMWindowExtractionSchema.model_validate({
        "title": "Barclays Savings",
        "dossier_card": {"summary": "6m savings", "solicitor_flags": ["Check stamp"]},
        "continuity": {"opening_balance": "£50,000.00", "closing_balance": "£55,000.00"},
    })
    assert nested.summary == "6m savings"
    assert nested.opening_balance == Decimal("50000.00")
    assert nested.closing_balance == Decimal("55000.00")

    merged = _merge_multi_window_facts([
        ExtractedFactCandidate(
            fact_type="savings_account",
            payload={"bank_name": "Barclays", "account_last4": "1111", "lowest_daily_balance_native": "90000.00", "holding_start_date": "2026-06-01", "statement_date": "2026-08-31"},
        ),
        ExtractedFactCandidate(
            fact_type="savings_account",
            payload={"bank_name": "Barclays", "account_last4": "1111", "lowest_daily_balance_native": "87000.00", "holding_start_date": "2026-05-01", "statement_date": "2026-12-01"},
        ),
    ])
    assert len(merged) == 1
    assert merged[0].payload["lowest_daily_balance_native"] == "87000.00"
    assert merged[0].payload["holding_start_date"] == "2026-06-01"  # fail-closed shorter holding period on conflict
    assert merged[0].payload["statement_date"] == "2026-12-01"
    assert merged[0].needs_review is True

    # 5. Investigator excludes 2-letter stopwords ("or", "in", "of") from README example query
    core_terms, _, _ = _extract_query_terms("Check for unpaid leave or address mismatches in UK")
    assert "or" not in core_terms and "in" not in core_terms
    assert {"unpaid", "leave", "address", "mismatches"} <= core_terms
