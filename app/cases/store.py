"""Pure-ICM Local File & Folder Case Store (`store.py`).

Zero web server. Zero Postgres. Zero SQLite. Every case is a transparent folder inside
`.local_storage/cases/<case_slug>/` (strictly .gitignored):

    <cases_root>/<case_slug>/
    ├── case.json                # Case parameters (route, category, target_app_date, threshold, OANDA)
    ├── 00_raw/                  # Raw uploaded PDFs / images (SHA-256 deduped)
    ├── 01_ingest/<file_id>/     # meta.json, sanitized.pdf, page_lines.json ([p1:L001]), pages/*.png (lazy)
    ├── 02_extract/<file_id>/    # dossier.json, facts.json, crops/*.png
    ├── 03_audit/
    │   ├── latest_run.json      # Deterministic Appendix FM-SE v2026_12 snapshot
    │   └── check.md             # Strict ICM check artifact (line 1: `pass` or `fail: <why>`)
    └── 04_exports/              # Generated <5 MB VFS bundles, .docx cover letters, audit packs
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import math
import os
import re
import shutil
import sys
import tempfile
import uuid
import zipfile
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import filetype
from PIL import Image, ImageOps
from pydantic import BaseModel, Field

from app.paths import resolve_default_cases_root, resolve_sandbox_cli_path
from app.pipeline.context_assembler import DEFAULT_FACTORY_ROOT
from app.pipeline.extractors import (
    DossierCardPayload,
    ExtractedFactCandidate,
    ExtractedQuote,
    get_extractor,
)
from app.pipeline.investigator import (
    CaseDocumentInput,
    CaseInvestigationResult,
    investigate_case_documents,
)
from app.pipeline.renderers import (
    render_client_chase_checklist,
    render_cover_letter_docx,
    render_redacted_audit_export,
)
from app.pipeline.verifiers.continuity import (
    BankTxRow,
    StatementPeriodInput,
    compute_lowest_balance_from_statement,
    extract_page_footers_from_page_lines,
    verify_bank_continuity,
    verify_statement_grounding,
)
from app.pipeline.verifiers.quotes import verify_payload_values_in_text, verify_quote_on_page
from app.rules.uk.appendix_fm.v2026_12 import (
    CAT_B_CATS,
    AuditRunResult,
    BankCreditFact,
    BankStatementMetaFact,
    CaseAuditInput,
    CheckFinding,
    CheckStatus,
    CohabitationFact,
    EmployerLetterFact,
    MonetaryAmount,
    PayslipFact,
    SavingsAccountFact,
    default_standard_mir,
    employer_entity_key,
    evaluate_appendix_fm_v2026_12,
    load_rules_config,
)

SANDBOX_CLI_PATH = resolve_sandbox_cli_path()
DEFAULT_CASES_ROOT = resolve_default_cases_root()

SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{4,64}$")
ALLOWED_UPLOAD_MIMES = frozenset({"application/pdf", "image/jpeg", "image/png"})
STANDARD_MIR = default_standard_mir()
MAX_THRESHOLD_GBP = Decimal("9999999999.99")
MAX_OANDA_RATE = Decimal("999999.999999")

APPLICATION_TYPE_VALUES = frozenset({"Entry Clearance", "FLR(M)", "ILR", "SET(M)"})

FINANCIAL_CATEGORY_VALUES = frozenset({
    "cat_a_salaried",
    "cat_a_non_salaried",
    "cat_d_cash_savings",
    "cat_a_plus_d",
    "cat_a_non_salaried_plus_d",
    "cat_b_employment",
    "cat_b_plus_d",
    "cat_f_self_employment",
    "cat_g_company_director",
    "adequate_maintenance",
})

PERIOD_YYYY_MM_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
ISO_CURRENCY_3_RE = re.compile(r"^[A-Z]{3}$")
_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_UNSAFE_TEXT_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff\ufdd0-\ufdef\ufffe\uffff]")

# Strict document-type -> permitted extracted fact types (prevents supporting_doc injecting financial facts)
ALLOWED_FACT_TYPES_BY_DOC_TYPE: dict[str, frozenset[str]] = {
    "payslip": frozenset({"payslip"}),
    "employer_letter": frozenset({"employer_letter"}),
    "bank_statement": frozenset({"bank_statement_meta", "bank_credit"}),
    "savings_account": frozenset({"savings_account", "bank_statement_meta"}),
    "cohabitation": frozenset({"cohabitation_item"}),
    "supporting_doc": frozenset(),
}

# Typed 6-fact field registry enforcing deterministic Appendix FM-SE schemas on import
FACT_FIELD_SPECS: dict[str, list[dict[str, Any]]] = {
    "payslip": [
        {"name": "employer_name", "type": "text", "required": False},
        {"name": "period", "type": "period", "required": True},
        {"name": "pay_date", "type": "date", "required": True},
        {"name": "gross", "type": "decimal", "required": True},
        {"name": "net", "type": "decimal", "required": True},
        {"name": "is_hourly_or_variable", "type": "bool", "required": False},
        {"name": "earner", "type": "select", "required": False, "choices": ("partner", "applicant", "unknown"), "default": "unknown"},
        {"name": "employment_country", "type": "text", "required": False, "default": "UK"},
        {"name": "currency_code", "type": "currency", "required": False, "default": "GBP"},
        {
            "name": "payslip_format",
            "type": "select",
            "required": False,
            "choices": ("formal", "electronic_authenticated", "electronic_unauthenticated", "unknown"),
            "default": "unknown",
        },
    ],
    "bank_statement_meta": [
        {"name": "bank_name", "type": "text", "required": True},
        {"name": "account_last4", "type": "text", "required": True},
        {"name": "statement_date", "type": "date", "required": True},
        {"name": "statement_format", "type": "select", "required": True, "choices": ("official_stationery", "electronic_pdf")},
        {"name": "is_stamped", "type": "bool", "required": False},
        {"name": "has_bank_letter", "type": "bool", "required": False},
        {
            "name": "account_holder_role",
            "type": "select",
            "required": False,
            "choices": ("partner", "applicant", "joint", "third_party", "unknown"),
            "default": "unknown",
        },
    ],
    "bank_credit": [
        {"name": "tx_date", "type": "date", "required": True},
        {"name": "amount", "type": "decimal", "required": True},
        {"name": "description", "type": "text", "required": True},
    ],
    "employer_letter": [
        {"name": "employer_name", "type": "text", "required": True},
        {"name": "letter_date", "type": "date", "required": True},
        {"name": "start_date", "type": "date", "required": True},
        {"name": "gross_annual_salary", "type": "decimal", "required": False},
        {"name": "period_at_current_salary", "type": "text", "required": False},
        {"name": "employment_type", "type": "text", "required": False},
        {"name": "is_current_employer", "type": "bool", "required": False, "default": True},
        {"name": "on_headed_paper", "type": "bool", "required": False},
        {"name": "earner", "type": "select", "required": False, "choices": ("partner", "applicant", "unknown"), "default": "unknown"},
        {"name": "employment_country", "type": "text", "required": False, "default": "UK"},
        {"name": "currency_code", "type": "currency", "required": False, "default": "GBP"},
    ],
    "savings_account": [
        {"name": "bank_name", "type": "text", "required": True},
        {"name": "account_last4", "type": "text", "required": True},
        {
            "name": "holder_role",
            "type": "select",
            "required": True,
            "choices": ("joint", "applicant", "partner", "dependent_child_18_plus", "third_party"),
        },
        {"name": "currency_code", "type": "currency", "required": True},
        {"name": "oanda_closing_spot_rate_to_gbp", "type": "decimal", "required": False},
        {"name": "holding_start_date", "type": "date", "required": True},
        {"name": "statement_date", "type": "date", "required": True},
        {"name": "lowest_daily_balance_native", "type": "decimal", "required": True},
        {"name": "derived_lowest_balance_native", "type": "decimal", "required": False},
        {"name": "statement_format", "type": "select", "required": True, "choices": ("official_stationery", "electronic_pdf")},
        {"name": "immediately_accessible", "type": "bool", "required": False},
        {"name": "signed_source_of_funds", "type": "bool", "required": False},
        {"name": "is_stamped", "type": "bool", "required": False},
        {"name": "has_bank_letter", "type": "bool", "required": False},
    ],
    "cohabitation_item": [
        {"name": "doc_date", "type": "date", "required": True},
        {"name": "source_name", "type": "text", "required": True},
        {"name": "is_joint", "type": "bool", "required": False},
        {"name": "party", "type": "select", "required": True, "choices": ("joint", "applicant", "partner")},
    ],
}


def sanitize_text(raw: Any, max_len: int = 255) -> str:
    """Strip ANSI escape sequences, surrogates, Unicode non-characters, and C0/C1 control bytes."""
    text = str(raw or "")
    text = _ANSI_ESCAPE_RE.sub("", text)
    text = _UNSAFE_TEXT_CHARS_RE.sub("", text)
    return text.strip()[:max_len]


class CaseNotFoundError(FileNotFoundError):
    """Raised when a case slug or file/fact ID does not exist in local storage."""


class CaseRecord(BaseModel):
    slug: str
    case_ref: str
    client_display_name: str
    jurisdiction: str = "UK"
    route_pack_id: str = "appendix-fm"
    application_type: str = "FLR(M)"
    financial_category: str = "cat_a_salaried"
    target_app_date: date
    threshold_amount: Decimal = Field(default_factory=default_standard_mir)
    threshold_currency: str = "GBP"
    threshold_override_reason: str = ""
    oanda_spot_rate: Decimal | None = None
    created_at: str = ""
    updated_at: str = ""


class SourceFileRecord(BaseModel):
    id: str
    raw_filename: str
    original_filename: str
    mime_type: str
    byte_size: int
    sha256: str
    ingest_status: str = "READY"  # READY | PASSWORD_REQUIRED | FAILED | PENDING
    ingest_error: str = ""
    stripped_pdf_keys: list[str] = Field(default_factory=list)
    page_count: int = 0
    page_manifest: list[dict[str, Any]] = Field(default_factory=list)
    created_at: str = ""


class LogicalDocumentRecord(BaseModel):
    id: str
    source_file_id: str
    doc_type: str = "supporting_doc"
    title: str
    page_start: int = 1
    page_end: int = 1
    dossier_card: dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""


class ExtractedFactRecord(BaseModel):
    id: str
    source_file_id: str
    logical_document_id: str
    entity_key: str = "employer_primary"
    fact_type: str
    payload: dict[str, Any]
    confidence: Decimal = Decimal("0.980")
    source_page: int = 1
    bbox_norm: list[float] = Field(default_factory=list)
    crop_rel_path: str = ""
    status: str = "PENDING"  # PENDING | CONFIRMED | OVERRIDDEN
    override_reason: str = ""
    superseded_by: str | None = None
    schema_valid: bool = True
    needs_review: bool = False
    quote_verified: bool | None = None
    value_bound: bool | None = None
    continuity_ok: bool | None = None
    trust_flags: list[str] = Field(default_factory=list)
    provenance: str = "agent"  # agent | llm | mock
    created_at: str = ""


class CheckRunRecord(BaseModel):
    id: str
    rule_pack_version: str
    rule_engine_version: str
    rule_verified_date: str
    input_snapshot: dict[str, Any] = Field(default_factory=dict)
    result_payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def load_sandbox_cli() -> Any:
    """Import stateless zero-AGPL pdf-sandbox CLI module once."""
    mod_name = "coda_sandbox_cli"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, SANDBOX_CLI_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load sandbox_cli at {SANDBOX_CLI_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def slugify_case_ref(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")[:64]
    if not slug or not SAFE_SLUG_RE.match(slug):
        raise ValueError(f"Invalid case reference / slug: {raw!r}")
    return slug


def safe_filename_slug(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", raw.strip()).strip("_")
    return cleaned[:64] or "coda_case"


def _clean_display_filename(raw: str) -> str:
    name = sanitize_text(Path(raw).name, max_len=255)
    cleaned = " ".join(name.replace("\r", " ").replace("\n", " ").replace("\t", " ").split())
    return cleaned[:255] or "document"


_BANNED_TITLE_VERDICT_RE = re.compile(
    r"\b(?:eligible|ineligible|ready\s+to\s+file|approved|guaranteed|will\s+succeed|"
    r"qualif(?:y|ies|ied)|grant(?:ed)?|recommended|compliant|meets?\s+requirements?|"
    r"satisf(?:y|ies|ied)|successful|pass(?:es|ed)?|fail(?:s|ed)?)\b",
    re.IGNORECASE,
)


def _safe_document_title(raw_title: Any, doc_type: str, fallback_filename: str) -> str:
    """Sanitize logical document titles so model verdict phrases or control chars never reach UKVI bundles."""
    clean = sanitize_text(raw_title, max_len=160)
    if not clean or _BANNED_TITLE_VERDICT_RE.search(clean):
        label = doc_type.replace("_", " ").strip().title() or "Document"
        return sanitize_text(f"{label} — {fallback_filename}", max_len=160) or "Document"
    return clean


_LINE_PAGE_PREFIX_RE = re.compile(r"^p(\d+):L\d+$", re.IGNORECASE)


def _infer_page_num(line_ids: list[str], explicit_page: Any) -> int:
    if explicit_page not in (None, ""):
        return max(1, int(explicit_page))
    for lid in line_ids:
        if m := _LINE_PAGE_PREFIX_RE.match(str(lid).strip()):
            return max(1, int(m.group(1)))
    return 1


def _parse_bbox_norm(raw_bbox: Any) -> list[float]:
    if not isinstance(raw_bbox, list) or len(raw_bbox) != 4:
        raise ValueError("Fact 'bbox_norm' must be a list of 4 normalized floats [x0, y0, x1, y1].")
    coords: list[float] = []
    for v in raw_bbox:
        if isinstance(v, bool):
            raise TypeError("Fact 'bbox_norm' values must be numeric floats, not booleans.")
        try:
            fv = float(v)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid 'bbox_norm' coordinate: {v!r}") from exc
        if not math.isfinite(fv):
            raise ValueError("Fact 'bbox_norm' coordinates must be finite numbers.")
        coords.append(max(0.0, min(1.0, fv)))
    if coords[2] <= coords[0] or coords[3] <= coords[1]:
        raise ValueError("Fact 'bbox_norm' must satisfy x0 < x1 and y0 < y1 within 0..1.")
    return coords


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp_path.write_bytes(data)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, data: Any) -> None:
    _atomic_write_text(path, json.dumps(data, indent=2, default=str))


def _render_stage03_check_md(case: CaseRecord, result: AuditRunResult) -> str:
    """Render strict ICM `03_audit/check.md` (line 1 strictly `pass` or `fail: <why>`)."""
    flagged = [f for f in result.findings if f.status != CheckStatus.DATA_VERIFIED]
    if not flagged:
        first_line = "pass"
    else:
        codes = ", ".join(f.check_code for f in flagged)
        first_line = f"fail: {len(flagged)} check(s) require attention ({codes})"

    lines = [
        first_line,
        "",
        f"# Stage 03 Mechanical Check — {case.case_ref}",
        "",
        f"- **Application Type:** {case.application_type}",
        f"- **Financial Category:** {case.financial_category}",
        f"- **Target Application Date:** {case.target_app_date.isoformat()}",
        f"- **Threshold:** {result.threshold.currency_code} {result.threshold.amount}",
        f"- **Rule Pack:** `{result.rule_pack_version}` (GOV.UK verified {result.rule_verified_date})",
        "",
        "> Mechanical verification only — never a legal eligibility verdict. Verify every flagged item against zoomed PNG crops in `02_extract/<file_id>/crops/`.",
        "",
        "| Status | Check | Formula | Summary | GOV.UK Reference |",
        "|---|---|---|---|---|",
    ]
    for f in result.findings:
        summary = f.summary.replace("|", "/").replace("\n", " ")
        formula = f.formula_rendered.replace("|", "/").replace("\n", " ")
        ref = f.govuk_ref.replace("|", "/")
        lines.append(f"| `{f.status.value}` | `{f.check_code}` | {formula} | {summary} | {ref} |")
    lines.append("")
    return "\n".join(lines)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_strict_bool(val: Any, field: str) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in {"true", "1", "yes", "on"}:
            return True
        if low in {"false", "0", "no", "off", ""}:
            return False
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    raise ValueError(f"'{field}' must be a boolean (true/false), got {val!r}.")


def _parse_finite_decimal(val: Any, field: str, allow_negative: bool = False) -> Decimal:
    raw = str(val).strip()
    if not raw:
        raise ValueError(f"'{field}' is required.")
    try:
        dec = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError(f"'{field}' must be a plain decimal number (no currency symbol): {raw!r}.") from exc
    if not dec.is_finite():
        raise ValueError(f"'{field}' must be a finite number.")
    if not allow_negative and dec < 0:
        raise ValueError(f"'{field}' cannot be negative.")
    if dec.as_tuple().exponent < -6 or abs(dec) >= Decimal(10000000000):
        raise ValueError(f"'{field}' is out of allowed numeric bounds.")
    return dec


def _parse_iso_date(val: Any, field: str) -> date:
    raw = str(val or "").strip()
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"'{field}' must be an ISO date YYYY-MM-DD (got {raw!r}).") from exc


def _build_typed_fact(
    fid: str,
    entity_key: str,
    fact_type: str,
    p: Mapping[str, Any],
    oanda_fallback: Decimal | None,
) -> Any:
    """Construct a typed Appendix FM-SE Pydantic model with strictly FAIL-CLOSED defaults."""
    if fact_type == "employer_letter":
        sal = p.get("gross_annual_salary")
        emp_name = sanitize_text(p["employer_name"], max_len=255)
        if not emp_name:
            raise ValueError("'employer_name' is required.")
        resolved_key = employer_entity_key(emp_name)
        cur = sanitize_text(p.get("currency_code") or "GBP", max_len=8).upper()
        if not ISO_CURRENCY_3_RE.match(cur):
            raise ValueError(f"Invalid currency_code: {cur!r}")
        return EmployerLetterFact(
            fact_id=fid,
            entity_id=resolved_key,
            employer_name=emp_name,
            letter_date=_parse_iso_date(p["letter_date"], "letter_date"),
            start_date=_parse_iso_date(p["start_date"], "start_date"),
            gross_annual_salary=_parse_finite_decimal(sal, "gross_annual_salary") if sal not in (None, "") else None,
            period_at_current_salary=sanitize_text(p.get("period_at_current_salary"), max_len=255) or None,
            employment_type=sanitize_text(p.get("employment_type"), max_len=120) or None,
            is_current_employer=_parse_strict_bool(p.get("is_current_employer", True), "is_current_employer"),
            on_headed_paper=_parse_strict_bool(p.get("on_headed_paper", False), "on_headed_paper"),
            earner=sanitize_text(p.get("earner") or "unknown", max_len=32).lower(),
            employment_country=sanitize_text(p.get("employment_country") or "UK", max_len=64) or "UK",
            currency_code=cur,
        )
    if fact_type == "payslip":
        ps_emp = sanitize_text(p.get("employer_name"), max_len=255) or None
        resolved_key = employer_entity_key(ps_emp) if ps_emp else entity_key
        period = sanitize_text(p["period"], max_len=32)
        if not PERIOD_YYYY_MM_RE.match(period):
            raise ValueError(f"'period' must match YYYY-MM (got {period!r}).")
        cur = sanitize_text(p.get("currency_code") or "GBP", max_len=8).upper()
        if not ISO_CURRENCY_3_RE.match(cur):
            raise ValueError(f"Invalid currency_code: {cur!r}")
        return PayslipFact(
            fact_id=fid,
            entity_id=resolved_key,
            employer_name=ps_emp,
            period=period,
            pay_date=_parse_iso_date(p["pay_date"], "pay_date"),
            gross=_parse_finite_decimal(p["gross"], "gross"),
            net=_parse_finite_decimal(p["net"], "net"),
            is_hourly_or_variable=_parse_strict_bool(p.get("is_hourly_or_variable", False), "is_hourly_or_variable"),
            earner=sanitize_text(p.get("earner") or "unknown", max_len=32).lower(),
            employment_country=sanitize_text(p.get("employment_country") or "UK", max_len=64) or "UK",
            currency_code=cur,
            payslip_format=sanitize_text(p.get("payslip_format") or "unknown", max_len=40).lower(),
        )
    if fact_type == "bank_statement_meta":
        return BankStatementMetaFact(
            fact_id=fid,
            entity_id=entity_key,
            bank_name=sanitize_text(p["bank_name"], max_len=255),
            account_last4=sanitize_text(p["account_last4"], max_len=16),
            statement_date=_parse_iso_date(p["statement_date"], "statement_date"),
            statement_format=sanitize_text(p.get("statement_format") or "electronic_pdf", max_len=32),
            is_stamped=_parse_strict_bool(p.get("is_stamped", False), "is_stamped"),
            has_bank_letter=_parse_strict_bool(p.get("has_bank_letter", False), "has_bank_letter"),
            account_holder_role=sanitize_text(p.get("account_holder_role") or "unknown", max_len=32).lower(),
        )
    if fact_type == "bank_credit":
        return BankCreditFact(
            fact_id=fid,
            entity_id=entity_key,
            tx_date=_parse_iso_date(p["tx_date"], "tx_date"),
            amount=_parse_finite_decimal(p["amount"], "amount"),
            description=sanitize_text(p.get("description") or "", max_len=255),
        )
    if fact_type == "savings_account":
        raw_cur = sanitize_text(p.get("currency_code"), max_len=8).upper()
        if not ISO_CURRENCY_3_RE.match(raw_cur):
            raise ValueError(f"'currency_code' must be a valid 3-letter ISO code (got {raw_cur!r}).")
        fx_rate = p.get("oanda_closing_spot_rate_to_gbp")
        resolved_fx = _parse_finite_decimal(fx_rate, "oanda_closing_spot_rate_to_gbp") if fx_rate not in (None, "") else oanda_fallback
        derived_low = p.get("derived_lowest_balance_native")
        resolved_derived = (
            _parse_finite_decimal(derived_low, "derived_lowest_balance_native", allow_negative=True)
            if derived_low not in (None, "")
            else None
        )
        return SavingsAccountFact(
            fact_id=fid,
            entity_id=entity_key,
            bank_name=sanitize_text(p["bank_name"], max_len=255),
            account_last4=sanitize_text(p["account_last4"], max_len=16),
            holder_role=sanitize_text(p.get("holder_role") or "third_party", max_len=32).lower(),
            currency_code=raw_cur,
            oanda_closing_spot_rate_to_gbp=resolved_fx,
            immediately_accessible=_parse_strict_bool(p.get("immediately_accessible", False), "immediately_accessible"),
            signed_source_of_funds=_parse_strict_bool(p.get("signed_source_of_funds", False), "signed_source_of_funds"),
            holding_start_date=_parse_iso_date(p["holding_start_date"], "holding_start_date"),
            statement_date=_parse_iso_date(p["statement_date"], "statement_date"),
            lowest_daily_balance_native=_parse_finite_decimal(p["lowest_daily_balance_native"], "lowest_daily_balance_native"),
            derived_lowest_balance_native=resolved_derived,
            statement_format=sanitize_text(p.get("statement_format") or "electronic_pdf", max_len=32),
            is_stamped=_parse_strict_bool(p.get("is_stamped", False), "is_stamped"),
            has_bank_letter=_parse_strict_bool(p.get("has_bank_letter", False), "has_bank_letter"),
        )
    if fact_type == "cohabitation_item":
        return CohabitationFact(
            fact_id=fid,
            doc_date=_parse_iso_date(p["doc_date"], "doc_date"),
            source_name=sanitize_text(p["source_name"], max_len=255),
            is_joint=_parse_strict_bool(p.get("is_joint", False), "is_joint"),
            party=sanitize_text(p.get("party") or "partner", max_len=32).lower(),
        )
    raise ValueError(f"Unknown fact_type: {fact_type}")


def validate_fact_payload(fact_type: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    """Strictly validate and sanitize a fact payload against Appendix FM-SE schemas before persisting."""
    if fact_type not in FACT_FIELD_SPECS:
        raise ValueError(f"Unsupported fact_type: {fact_type!r}")
    if not isinstance(raw, Mapping):
        raise TypeError("Fact payload must be a mapping.")

    cleaned: dict[str, Any] = {}
    for spec in FACT_FIELD_SPECS[fact_type]:
        name = spec["name"]
        ftype = spec["type"]
        required = spec["required"]
        val = raw.get(name)

        if ftype == "bool":
            default_bool = spec.get("default", False)
            cleaned[name] = _parse_strict_bool(default_bool if val is None else val, name)
        elif ftype == "date":
            if val in (None, "") and not required:
                cleaned[name] = None
            else:
                cleaned[name] = _parse_iso_date(val, name).isoformat()
        elif ftype == "decimal":
            if val in (None, "") and not required:
                cleaned[name] = None
            else:
                allow_neg = name == "derived_lowest_balance_native"
                cleaned[name] = str(_parse_finite_decimal(val, name, allow_negative=allow_neg))
        elif ftype == "period":
            text = sanitize_text(val, max_len=32)
            if not PERIOD_YYYY_MM_RE.match(text):
                raise ValueError(f"'{name}' must match YYYY-MM (e.g. '2026-11'), got {text!r}.")
            cleaned[name] = text
        elif ftype == "currency":
            raw_cur = val if val not in (None, "") else spec.get("default")
            text = sanitize_text(raw_cur, max_len=8).upper()
            if required and not text:
                raise ValueError(f"'{name}' is required.")
            if text and not ISO_CURRENCY_3_RE.match(text):
                raise ValueError(f"'{name}' must be a 3-letter ISO currency code (e.g. GBP, USD), got {text!r}.")
            cleaned[name] = text or None
        elif ftype == "select":
            raw_sel = val if val not in (None, "") else spec.get("default")
            text = sanitize_text(raw_sel, max_len=40)
            allowed = set(spec["choices"])
            if text not in allowed:
                raise ValueError(f"'{name}' must be one of {sorted(allowed)}.")
            cleaned[name] = text
        else:
            raw_txt = val if val not in (None, "") else spec.get("default")
            text = sanitize_text(raw_txt, max_len=255)
            if required and not text:
                raise ValueError(f"'{name}' is required.")
            cleaned[name] = text if text else None

    if fact_type == "cohabitation_item":
        if cleaned["is_joint"]:
            cleaned["party"] = "joint"
        elif cleaned["party"] not in ("applicant", "partner"):
            raise ValueError("Non-joint cohabitation items must select 'applicant' or 'partner'.")

    _build_typed_fact("validation_probe", "primary", fact_type, cleaned, oanda_fallback=None)
    return cleaned


def _union_bbox(
    line_ids: list[str],
    source_page: int,
    bbox_by_id: dict[str, list[float]],
) -> tuple[float, float, float, float]:
    prefix = f"p{source_page}:"
    boxes = [
        bbox_by_id[lid]
        for lid in line_ids
        if lid.startswith(prefix) and lid in bbox_by_id and len(bbox_by_id[lid]) == 4
    ]
    if not boxes:
        return (0.02, 0.02, 0.98, 0.25)
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


class FileCaseStore:
    """Pure file-and-folder local ICM case store rooted at `cases_root`."""

    def __init__(self, cases_root: Path | None = None) -> None:
        if cases_root is None:
            env_root = os.environ.get("CODA_CASES_ROOT")
            cases_root = Path(env_root) if env_root else DEFAULT_CASES_ROOT
        self.root = Path(cases_root).resolve()

    def _case_dir(self, case_slug: str, *, must_exist: bool = True) -> Path:
        clean = case_slug.strip().lower()
        if not SAFE_SLUG_RE.match(clean):
            raise CaseNotFoundError(f"Invalid case slug: {case_slug!r}")
        cdir = (self.root / clean).resolve()
        if not cdir.is_relative_to(self.root):
            raise CaseNotFoundError("Case path escaped store root.")
        if must_exist and not (cdir / "case.json").is_file():
            raise CaseNotFoundError(f"Case '{clean}' not found.")
        return cdir

    def _validate_id(self, raw_id: str, label: str) -> str:
        clean = raw_id.strip()
        if not SAFE_ID_RE.match(clean):
            raise CaseNotFoundError(f"Invalid {label}: {raw_id!r}")
        return clean

    # ------------------------------------------------------------------
    # Cases CRUD
    # ------------------------------------------------------------------
    def list_cases(self) -> list[CaseRecord]:
        if not self.root.is_dir():
            return []
        records: list[CaseRecord] = []
        for child in sorted(self.root.iterdir()):
            case_file = child / "case.json"
            if child.is_dir() and case_file.is_file():
                try:
                    records.append(CaseRecord.model_validate(_read_json(case_file)))
                except Exception:  # noqa: BLE001, S112 — skip malformed case folder cleanly
                    continue
        records.sort(key=lambda c: c.created_at, reverse=True)
        return records

    def get_case(self, case_slug: str) -> CaseRecord:
        cdir = self._case_dir(case_slug, must_exist=True)
        return CaseRecord.model_validate(_read_json(cdir / "case.json"))

    def _validate_case_fields(
        self,
        *,
        application_type: str,
        financial_category: str,
        threshold_amount: Decimal,
        oanda_spot_rate: Decimal | None,
    ) -> tuple[Decimal, Decimal | None]:
        if application_type not in APPLICATION_TYPE_VALUES:
            raise ValueError(f"Unsupported application_type: {application_type!r}")
        if financial_category not in FINANCIAL_CATEGORY_VALUES:
            raise ValueError(f"Unsupported financial_category: {financial_category!r}")
        clean_thresh = _parse_finite_decimal(threshold_amount, "threshold_amount")
        if clean_thresh <= 0 or clean_thresh > MAX_THRESHOLD_GBP or clean_thresh.as_tuple().exponent < -2:
            raise ValueError("threshold_amount must be a positive GBP amount (up to 2 decimal places).")
        clean_oanda: Decimal | None = None
        if oanda_spot_rate is not None:
            clean_oanda = _parse_finite_decimal(oanda_spot_rate, "oanda_spot_rate")
            if clean_oanda <= 0 or clean_oanda > MAX_OANDA_RATE:
                raise ValueError("oanda_spot_rate must be a positive finite rate.")
        return clean_thresh.quantize(Decimal("0.01")), clean_oanda

    def create_case(
        self,
        *,
        case_ref: str,
        client_display_name: str,
        target_app_date: date,
        application_type: str = "FLR(M)",
        financial_category: str = "cat_a_salaried",
        threshold_amount: Decimal = STANDARD_MIR,
        threshold_override_reason: str = "",
        oanda_spot_rate: Decimal | None = None,
    ) -> CaseRecord:
        clean_thresh, clean_oanda = self._validate_case_fields(
            application_type=application_type,
            financial_category=financial_category,
            threshold_amount=threshold_amount,
            oanda_spot_rate=oanda_spot_rate,
        )
        slug = slugify_case_ref(case_ref)
        cdir = self._case_dir(slug, must_exist=False)
        if (cdir / "case.json").is_file():
            raise ValueError(f"A case with reference '{case_ref}' (folder '{slug}') already exists.")

        for sub in ("00_raw", "01_ingest", "02_extract", "03_audit", "04_exports"):
            (cdir / sub).mkdir(parents=True, exist_ok=True)

        now = _now_iso()
        clean_ref = sanitize_text(case_ref, max_len=64) or slug
        clean_client = sanitize_text(client_display_name, max_len=160) or clean_ref
        rec = CaseRecord(
            slug=slug,
            case_ref=clean_ref,
            client_display_name=clean_client,
            application_type=application_type,
            financial_category=financial_category,
            target_app_date=target_app_date,
            threshold_amount=clean_thresh,
            threshold_override_reason=sanitize_text(threshold_override_reason, max_len=255),
            oanda_spot_rate=clean_oanda,
            created_at=now,
            updated_at=now,
        )
        _atomic_write_json(cdir / "case.json", rec.model_dump(mode="json"))
        return rec

    def update_case(
        self,
        case_slug: str,
        *,
        application_type: str | None = None,
        financial_category: str | None = None,
        target_app_date: date | None = None,
        threshold_amount: Decimal | None = None,
        threshold_override_reason: str | None = None,
        oanda_spot_rate: Decimal | None = None,
        clear_oanda: bool = False,
    ) -> CaseRecord:
        """Persist edits to `case.json` and immediately recalculate Stage 03 audit."""
        cdir = self._case_dir(case_slug, must_exist=True)
        case = self.get_case(case_slug)
        new_app_type = application_type if application_type is not None else case.application_type
        new_cat = financial_category if financial_category is not None else case.financial_category
        new_target = target_app_date if target_app_date is not None else case.target_app_date
        new_thresh = threshold_amount if threshold_amount is not None else case.threshold_amount
        new_reason = (
            sanitize_text(threshold_override_reason, max_len=255)
            if threshold_override_reason is not None
            else case.threshold_override_reason
        )
        new_oanda = None if clear_oanda else (oanda_spot_rate if oanda_spot_rate is not None else case.oanda_spot_rate)

        clean_thresh, clean_oanda = self._validate_case_fields(
            application_type=new_app_type,
            financial_category=new_cat,
            threshold_amount=new_thresh,
            oanda_spot_rate=new_oanda,
        )
        updated = case.model_copy(
            update={
                "application_type": new_app_type,
                "financial_category": new_cat,
                "target_app_date": new_target,
                "threshold_amount": clean_thresh,
                "threshold_override_reason": new_reason,
                "oanda_spot_rate": clean_oanda,
                "updated_at": _now_iso(),
            }
        )
        _atomic_write_json(cdir / "case.json", updated.model_dump(mode="json"))
        if self.list_source_files(case_slug):
            self.run_audit(case_slug)
        return updated

    def delete_case(self, case_slug: str) -> None:
        cdir = self._case_dir(case_slug, must_exist=True)
        shutil.rmtree(cdir)

    def remove_source_file(self, case_slug: str, file_id: str) -> SourceFileRecord:
        """Delete a single ingested/failed/pending source file and recalculate Stage 03 audit."""
        cdir = self._case_dir(case_slug, must_exist=True)
        sf = self.get_source_file(case_slug, file_id)
        (cdir / "00_raw" / sf.raw_filename).unlink(missing_ok=True)
        shutil.rmtree(cdir / "01_ingest" / sf.id, ignore_errors=True)
        shutil.rmtree(cdir / "02_extract" / sf.id, ignore_errors=True)
        self.run_audit(case_slug)
        return sf

    # ------------------------------------------------------------------
    # Files, Ingestion, Unlock, & Agent-Native `import_facts`
    # ------------------------------------------------------------------
    def list_source_files(self, case_slug: str) -> list[SourceFileRecord]:
        cdir = self._case_dir(case_slug, must_exist=True)
        ingest_root = cdir / "01_ingest"
        if not ingest_root.is_dir():
            return []
        items: list[SourceFileRecord] = []
        for child in sorted(ingest_root.iterdir()):
            meta = child / "meta.json"
            if child.is_dir() and meta.is_file():
                items.append(SourceFileRecord.model_validate(_read_json(meta)))
        items.sort(key=lambda sf: sf.created_at)
        return items

    def get_source_file(self, case_slug: str, file_id: str) -> SourceFileRecord:
        cdir = self._case_dir(case_slug, must_exist=True)
        fid = self._validate_id(file_id, "file_id")
        meta = cdir / "01_ingest" / fid / "meta.json"
        if not meta.is_file():
            raise CaseNotFoundError(f"Source file '{fid}' not found.")
        return SourceFileRecord.model_validate(_read_json(meta))

    def list_logical_documents(self, case_slug: str) -> list[LogicalDocumentRecord]:
        cdir = self._case_dir(case_slug, must_exist=True)
        ext_root = cdir / "02_extract"
        if not ext_root.is_dir():
            return []
        docs: list[LogicalDocumentRecord] = []
        for child in sorted(ext_root.iterdir()):
            dfile = child / "dossier.json"
            if child.is_dir() and dfile.is_file():
                docs.append(LogicalDocumentRecord.model_validate(_read_json(dfile)))
        docs.sort(key=lambda d: d.created_at)
        return docs

    def list_facts(self, case_slug: str, *, active_only: bool = True) -> list[ExtractedFactRecord]:
        cdir = self._case_dir(case_slug, must_exist=True)
        ext_root = cdir / "02_extract"
        if not ext_root.is_dir():
            return []
        facts: list[ExtractedFactRecord] = []
        for child in sorted(ext_root.iterdir()):
            ffile = child / "facts.json"
            if child.is_dir() and ffile.is_file():
                raw_list = _read_json(ffile)
                for row in raw_list:
                    rec = ExtractedFactRecord.model_validate(row)
                    if active_only and rec.superseded_by is not None:
                        continue
                    facts.append(rec)
        facts.sort(key=lambda f: (f.created_at, f.id))
        return facts

    def _load_page_lines(self, cdir: Path, file_id: str) -> list[dict[str, Any]]:
        pfile = cdir / "01_ingest" / file_id / "page_lines.json"
        if not pfile.is_file():
            return []
        data = _read_json(pfile)
        return [p for p in data if isinstance(p, dict)] if isinstance(data, list) else []

    def ingest_bytes(
        self,
        case_slug: str,
        filename: str,
        raw: bytes,
        *,
        run_extractor: bool = False,
        extractor_backend: str | None = None,
        render_all_pages: bool = False,
    ) -> SourceFileRecord:
        """Sanitize, extract `[p1:L001]` lines (auto-rendering scans & large raster pages), optionally run Stage 02 + 03."""
        cdir = self._case_dir(case_slug, must_exist=True)
        display_name = _clean_display_filename(filename)
        if not raw:
            raise ValueError(f"{display_name}: file is empty.")
        kind = filetype.guess(raw)
        if kind is None or kind.mime not in ALLOWED_UPLOAD_MIMES:
            detected = kind.mime if kind else "unknown"
            raise ValueError(f"{display_name}: unsupported file type ({detected}). Upload PDF, JPEG, or PNG only.")

        digest = hashlib.sha256(raw).hexdigest()
        existing = self.list_source_files(case_slug)
        retryable_statuses = {"FAILED", "PENDING"}
        active_dup = next((sf for sf in existing if sf.sha256 == digest and sf.ingest_status not in retryable_statuses), None)
        if active_dup is not None:
            raise ValueError(
                f"{display_name}: identical file already added to this case as '{active_dup.id}' (skipped duplicate)."
            )
        # Allow clean retry of any previously FAILED or interrupted PENDING ingest for the same SHA-256
        for stale_sf in existing:
            if stale_sf.sha256 == digest and stale_sf.ingest_status in retryable_statuses:
                (cdir / "00_raw" / stale_sf.raw_filename).unlink(missing_ok=True)
                shutil.rmtree(cdir / "01_ingest" / stale_sf.id, ignore_errors=True)
                shutil.rmtree(cdir / "02_extract" / stale_sf.id, ignore_errors=True)

        file_id = f"f_{uuid.uuid4().hex[:12]}"
        ext = ".pdf" if kind.mime == "application/pdf" else (".jpg" if kind.mime == "image/jpeg" else ".png")
        raw_name = f"{file_id}{ext}"
        raw_path = cdir / "00_raw" / raw_name
        _atomic_write_bytes(raw_path, raw)

        sf = SourceFileRecord(
            id=file_id,
            raw_filename=raw_name,
            original_filename=display_name,
            mime_type=kind.mime,
            byte_size=len(raw),
            sha256=digest,
            ingest_status="PENDING",
            created_at=_now_iso(),
        )
        ingest_dir = cdir / "01_ingest" / file_id
        ingest_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(ingest_dir / "meta.json", sf.model_dump(mode="json"))

        return self._process_ingested_file(
            case_slug,
            sf,
            raw_bytes=raw,
            run_extractor=run_extractor,
            extractor_backend=extractor_backend,
            render_all_pages=render_all_pages,
        )

    def _process_ingested_file(
        self,
        case_slug: str,
        sf: SourceFileRecord,
        *,
        raw_bytes: bytes,
        password: str | None = None,
        run_extractor: bool = True,
        extractor_backend: str | None = None,
        render_all_pages: bool = False,
    ) -> SourceFileRecord:
        cdir = self._case_dir(case_slug, must_exist=True)
        case = self.get_case(case_slug)
        sandbox = load_sandbox_cli()
        ingest_dir = cdir / "01_ingest" / sf.id
        pages_dir = ingest_dir / "pages"
        pages_dir.mkdir(parents=True, exist_ok=True)

        page_manifest: list[dict[str, Any]] = []
        pages_payload: list[dict[str, Any]] = []
        bbox_by_line_id: dict[str, list[float]] = {}

        try:
            if sf.mime_type == "application/pdf":
                sanitized_pdf_bytes, san_meta = sandbox.sanitize_pdf_bytes(raw_bytes, password=password)
                sf.stripped_pdf_keys = sorted(set((san_meta or {}).get("stripped_keys") or []))
                san_path = ingest_dir / "sanitized.pdf"
                _atomic_write_bytes(san_path, sanitized_pdf_bytes)
                rendered = sandbox.extract_pages_and_render(
                    san_path,
                    pages_dir,
                    render_all_pages=render_all_pages,
                )
                for p in rendered:
                    page_manifest.append({
                        "page_num": p.page_num,
                        "width_px": p.width_px,
                        "height_px": p.height_px,
                        "needs_ocr": p.needs_ocr,
                        "has_embedded_images": p.has_embedded_images,
                        "png_rel": f"01_ingest/{sf.id}/pages/{p.png_path.name}" if p.png_path else "",
                    })
                    serialized_lines = []
                    for line in p.lines:
                        bbox_list = [float(v) for v in line.bbox_norm]
                        bbox_by_line_id[line.line_id] = bbox_list
                        serialized_lines.append({
                            "line_id": line.line_id,
                            "page_num": line.page_num,
                            "text": line.text,
                            "bbox_norm": bbox_list,
                        })
                    pages_payload.append({
                        "page_num": p.page_num,
                        "needs_ocr": p.needs_ocr,
                        "has_embedded_images": p.has_embedded_images,
                        "lines": serialized_lines,
                    })
            else:
                # Sanitize directly from 00_raw/ inside the case folder (ZERO OS /tmp PII writes!)
                out_png = pages_dir / "page_0001.png"
                raw_img_path = cdir / "00_raw" / sf.raw_filename
                meta = sandbox.sanitize_image(raw_img_path, out_png)
                page_manifest.append({
                    "page_num": 1,
                    "width_px": meta["width_px"],
                    "height_px": meta["height_px"],
                    "needs_ocr": True,
                    "png_rel": f"01_ingest/{sf.id}/pages/page_0001.png",
                })
                pages_payload.append({"page_num": 1, "needs_ocr": True, "lines": []})

            _atomic_write_json(ingest_dir / "page_lines.json", pages_payload)
            sf.ingest_status = "READY"
            sf.ingest_error = ""
            sf.page_count = len(page_manifest)
            sf.page_manifest = page_manifest
            _atomic_write_json(ingest_dir / "meta.json", sf.model_dump(mode="json"))

            if run_extractor:
                extractor = get_extractor(backend=extractor_backend)
                provenance = "llm"
                extraction = extractor.classify_and_extract(
                    pages=pages_payload,
                    filename=sf.original_filename,
                    route_pack_id=case.route_pack_id,
                )
                card_dict = extraction.dossier_card.model_dump(mode="json")
                if extraction.continuity_summary:
                    card_dict["continuity_summary"] = extraction.continuity_summary
                if sf.stripped_pdf_keys:
                    card_dict.setdefault("solicitor_flags", []).append(
                        f"PDF sanitizer stripped interactive/metadata keys: {', '.join(sf.stripped_pdf_keys)}."
                    )
                self._persist_extraction(
                    cdir=cdir,
                    sf=sf,
                    doc_type=extraction.doc_type,
                    title=extraction.title,
                    page_start=extraction.page_start,
                    page_end=extraction.page_end,
                    dossier_card=card_dict,
                    candidates=extraction.facts,
                    bbox_by_line_id=bbox_by_line_id,
                    pages=pages_payload,
                    provenance=provenance,
                )
            else:
                # Ingest-only mode (agent will inspect page_lines.json and call `import_facts`)
                init_flags = (
                    [f"PDF sanitizer stripped interactive/metadata keys: {', '.join(sf.stripped_pdf_keys)}."]
                    if sf.stripped_pdf_keys
                    else []
                )
                self._persist_extraction(
                    cdir=cdir,
                    sf=sf,
                    doc_type="supporting_doc",
                    title=sf.original_filename[:200],
                    page_start=1,
                    page_end=max(1, sf.page_count),
                    dossier_card=DossierCardPayload(
                        doc_type="supporting_doc",
                        summary=f"Ingested {sf.original_filename} ({sf.page_count} page(s)); awaiting fact extraction.",
                        solicitor_flags=init_flags,
                    ).model_dump(mode="json"),
                    candidates=[],
                    bbox_by_line_id=bbox_by_line_id,
                    pages=pages_payload,
                    provenance="agent",
                )
            self.run_audit(case_slug)
        except sandbox.PasswordProtectedPDFError:
            sf.ingest_status = "PASSWORD_REQUIRED"
            sf.ingest_error = "Password-protected PDF. Enter the PDF password to unlock strictly in memory."
            _atomic_write_json(ingest_dir / "meta.json", sf.model_dump(mode="json"))
        except Exception as exc:  # noqa: BLE001 — record failure cleanly on meta.json
            sf.ingest_status = "FAILED"
            sf.ingest_error = sanitize_text(f"{type(exc).__name__}: {exc}", max_len=300)
            _atomic_write_json(ingest_dir / "meta.json", sf.model_dump(mode="json"))
        except BaseException as exc:
            # Never leave a killed/interrupted ingest stuck in PENDING forever (MED-09)
            sf.ingest_status = "FAILED"
            sf.ingest_error = sanitize_text(f"Interrupted ({type(exc).__name__})", max_len=300)
            _atomic_write_json(ingest_dir / "meta.json", sf.model_dump(mode="json"))
            raise

        return sf

    def unlock_password_pdf(
        self,
        case_slug: str,
        file_id: str,
        password: str,
        *,
        run_extractor: bool = False,
        extractor_backend: str | None = None,
        render_all_pages: bool = False,
    ) -> SourceFileRecord:
        """Unlock a PASSWORD_REQUIRED PDF strictly in RAM (password NEVER persisted!) and process."""
        cdir = self._case_dir(case_slug, must_exist=True)
        sf = self.get_source_file(case_slug, file_id)
        if sf.ingest_status != "PASSWORD_REQUIRED" or sf.mime_type != "application/pdf":
            raise ValueError("This file is not awaiting a PDF unlock password.")
        raw_path = cdir / "00_raw" / sf.raw_filename
        raw_bytes = raw_path.read_bytes()
        sandbox = load_sandbox_cli()
        unlocked_bytes, _ = sandbox.sanitize_pdf_bytes(raw_bytes, password=password)
        # Atomically replace raw locked PDF with unlocked sanitized PDF so password is never needed again
        _atomic_write_bytes(raw_path, unlocked_bytes)
        return self._process_ingested_file(
            case_slug,
            sf,
            raw_bytes=unlocked_bytes,
            run_extractor=run_extractor,
            extractor_backend=extractor_backend,
            render_all_pages=render_all_pages,
        )

    def _persist_extraction(
        self,
        *,
        cdir: Path,
        sf: SourceFileRecord,
        doc_type: str,
        title: str,
        page_start: int,
        page_end: int,
        dossier_card: dict[str, Any],
        candidates: list[ExtractedFactCandidate],
        bbox_by_line_id: dict[str, list[float]],
        pages: list[dict[str, Any]] | None = None,
        provenance: str = "agent",
    ) -> tuple[LogicalDocumentRecord, list[ExtractedFactRecord]]:
        sandbox = load_sandbox_cli()
        ext_dir = cdir / "02_extract" / sf.id
        crops_dir = ext_dir / "crops"
        crops_dir.mkdir(parents=True, exist_ok=True)
        # Remove stale auto-generated crops from prior imports of this same file
        for old_crop in crops_dir.glob("crop_*.png"):
            old_crop.unlink()
        doc_id = f"doc_{sf.id}"
        run_tag = uuid.uuid4().hex[:8]
        now = _now_iso()

        if pages is None:
            pages = self._load_page_lines(cdir, sf.id)

        visual_pages: set[int] = {
            int(pm.get("page_num", 1))
            for pm in (sf.page_manifest or [])
            if pm.get("needs_ocr") or pm.get("has_embedded_images")
        }
        line_text_by_id: dict[str, str] = {}
        ordered_lids_by_page: dict[int, list[str]] = {}
        page_text: dict[int, str] = {}
        for p in pages:
            pnum = int(p.get("page_num", 1))
            if p.get("needs_ocr") or p.get("has_embedded_images"):
                visual_pages.add(pnum)
            lids_on_page: list[str] = []
            texts_on_page: list[str] = []
            for line in p.get("lines", []) or []:
                lid = str(line.get("line_id", "")).strip()
                txt = str(line.get("text", "")).strip()
                if lid:
                    lids_on_page.append(lid)
                    line_text_by_id[lid] = txt
                    if lid not in bbox_by_line_id and isinstance(line.get("bbox_norm"), list) and len(line["bbox_norm"]) == 4:
                        bbox_by_line_id[lid] = [float(v) for v in line["bbox_norm"]]
                if txt:
                    texts_on_page.append(txt)
            ordered_lids_by_page[pnum] = lids_on_page
            page_text[pnum] = "\n".join(texts_on_page)

        clean_doc_type = sanitize_text(doc_type or "supporting_doc", max_len=40).lower() or "supporting_doc"
        clean_title = _safe_document_title(title, clean_doc_type, sf.original_filename)
        clean_card = dict(dossier_card)
        clean_card["summary"] = sanitize_text(clean_card.get("summary") or "", max_len=1000)
        clean_card["solicitor_flags"] = [
            sanitize_text(fl, max_len=400) for fl in (clean_card.get("solicitor_flags") or []) if sanitize_text(fl, max_len=400)
        ]
        clean_card["key_dates"] = [
            sanitize_text(d, max_len=40) for d in (clean_card.get("key_dates") or []) if sanitize_text(d, max_len=40)
        ]

        doc_rec = LogicalDocumentRecord(
            id=doc_id,
            source_file_id=sf.id,
            doc_type=clean_doc_type,
            title=clean_title,
            page_start=max(1, page_start),
            page_end=max(1, page_end),
            dossier_card=clean_card,
            created_at=now,
        )
        _atomic_write_json(ext_dir / "dossier.json", doc_rec.model_dump(mode="json"))

        san_pdf = cdir / "01_ingest" / sf.id / "sanitized.pdf"
        max_page = max(1, int(sf.page_count or len(pages) or 1))
        extra_flags: list[str] = []
        fact_records: list[ExtractedFactRecord] = []
        allowed_ftypes = ALLOWED_FACT_TYPES_BY_DOC_TYPE.get(clean_doc_type)

        for idx, cand in enumerate(candidates, start=1):
            trust_flags: list[str] = [sanitize_text(fl, max_len=300) for fl in (cand.trust_flags or []) if sanitize_text(fl, max_len=300)]
            cand_conf = cand.confidence
            needs_rev = bool(cand.needs_review)
            quote_ok: bool | None = cand.quote_verified
            value_bound: bool | None = cand.value_bound
            cont_ok: bool | None = cand.continuity_ok

            # 1. Quarantine unknown fact types, doc_type mismatches, out-of-range pages, or schema failures (D-01/D-03/D-04)
            quarantine_reason: str | None = None
            raw_page = int(cand.source_page or 0)
            if cand.fact_type not in FACT_FIELD_SPECS:
                quarantine_reason = f"Unsupported fact_type '{sanitize_text(cand.fact_type, 40)}'."
            elif allowed_ftypes is None or cand.fact_type not in allowed_ftypes:
                quarantine_reason = f"Fact '{cand.fact_type}' is not permitted on a '{clean_doc_type}' document."
            elif raw_page < 1 or raw_page > max_page:
                quarantine_reason = f"Fact 'source_page' ({raw_page}) is outside document pages 1..{max_page}."

            payload_to_store: dict[str, Any] = {}
            if quarantine_reason is None:
                try:
                    payload_to_store = validate_fact_payload(cand.fact_type, cand.payload)
                except (ValueError, TypeError) as exc:
                    quarantine_reason = sanitize_text(str(exc), max_len=250)

            if quarantine_reason is not None:
                msg = f"Fact #{idx} ({sanitize_text(cand.fact_type, 40)}) quarantined: {quarantine_reason}"
                extra_flags.append(msg)
                trust_flags.append(quarantine_reason)
                fact_records.append(
                    ExtractedFactRecord(
                        id=f"fact_{uuid.uuid4().hex[:12]}",
                        source_file_id=sf.id,
                        logical_document_id=doc_id,
                        entity_key="quarantined",
                        fact_type=sanitize_text(cand.fact_type, 40) or "unknown",
                        payload={"_quarantined_error": quarantine_reason},
                        confidence=min(cand_conf, Decimal("0.500")),
                        source_page=min(max_page, max(1, raw_page or 1)),
                        bbox_norm=[],
                        crop_rel_path="",
                        status="PENDING",
                        schema_valid=False,
                        needs_review=True,
                        quote_verified=False,
                        value_bound=False,
                        continuity_ok=False,
                        trust_flags=sorted(set(trust_flags)),
                        provenance=provenance,
                        created_at=now,
                    )
                )
                continue

            safe_page = raw_page
            page_lids = ordered_lids_by_page.get(safe_page, [])
            page_lid_idx = {lid: i for i, lid in enumerate(page_lids)}
            raw_lids = [str(x).strip() for x in (cand.source_line_ids or []) if str(x).strip()]
            valid_lids = [lid for lid in raw_lids if lid in page_lid_idx]
            invalid_lids = [lid for lid in raw_lids if lid not in page_lid_idx]
            if invalid_lids:
                needs_rev = True
                cand_conf = min(cand_conf, Decimal("0.500"))
                msg = f"Fact #{idx} ({cand.fact_type}) cited unknown/out-of-page line_id(s): {invalid_lids[:5]}."
                trust_flags.append(msg)
                extra_flags.append(msg)

            # 2. Compute proof crop bbox without silent unmarked fallback (LOW-07)
            explicit_bbox: list[float] | None = None
            if cand.bbox_norm is not None:
                try:
                    explicit_bbox = _parse_bbox_norm(cand.bbox_norm)
                except (ValueError, TypeError):
                    explicit_bbox = None
            if explicit_bbox is not None:
                bbox = (explicit_bbox[0], explicit_bbox[1], explicit_bbox[2], explicit_bbox[3])
                # RT-MED-04: On digital text pages, manual bbox_norm with empty source_line_ids cannot bypass line grounding
                if not valid_lids and page_text.get(safe_page, "").strip():
                    needs_rev = True
                    cand_conf = min(cand_conf, Decimal("0.500"))
                    msg = f"Fact #{idx} ({cand.fact_type}) on p.{safe_page} supplied bbox_norm without valid source_line_ids."
                    trust_flags.append(msg)
                    extra_flags.append(msg)
            elif valid_lids:
                bbox = _union_bbox(valid_lids, safe_page, bbox_by_line_id)
            else:
                bbox = (0.02, 0.02, 0.98, 0.25)
                if page_text.get(safe_page, "").strip():
                    needs_rev = True
                    cand_conf = min(cand_conf, Decimal("0.500"))
                    msg = f"Fact #{idx} ({cand.fact_type}) on p.{safe_page} lacked valid source_line_ids for crop."
                    trust_flags.append(msg)
                    extra_flags.append(msg)

            # 3. Deterministic quote verification & payload value binding (CRIT-01, HIGH-01, HIGH-02, D-09)
            cited_text = page_text.get(safe_page, "")
            vquote = sanitize_text(cand.verbatim_quote or "", max_len=1000)
            if not cited_text.strip():
                # True image-only scan: never silently pass Stage 03 without human visual crop verification
                quote_ok = False
                value_bound = False
                needs_rev = True
                cand_conf = min(cand_conf, Decimal("0.500"))
                msg = f"Fact #{idx} ({cand.fact_type}) on image-only p.{safe_page} requires visual crop verification."
                trust_flags.append(msg)
                extra_flags.append(msg)
            else:
                if not vquote:
                    quote_ok = False
                    value_bound = False
                    needs_rev = True
                    cand_conf = min(cand_conf, Decimal("0.500"))
                    msg = f"Fact '{cand.fact_type}' on p.{safe_page} omitted verbatim_quote."
                    trust_flags.append(msg)
                    extra_flags.append(msg)
                else:
                    # Scope quote verification to cited ±1 lines when valid_lids exist (prevents forged line crops, D-09)
                    if valid_lids:
                        window_indices: set[int] = set()
                        for lid in valid_lids:
                            pos = page_lid_idx[lid]
                            for delta in (-1, 0, 1):
                                if 0 <= pos + delta < len(page_lids):
                                    window_indices.add(pos + delta)
                        cited_window_text = "\n".join(line_text_by_id[page_lids[i]] for i in sorted(window_indices))
                        qres = verify_quote_on_page(vquote, cited_window_text)
                        if not qres.ok:
                            full_res = verify_quote_on_page(vquote, cited_text)
                            if full_res.ok:
                                qres_err = "quote exists on page but not on cited source_line_ids (crop mismatch)"
                            else:
                                qres_err = qres.error or "quote check failed"
                        else:
                            qres_err = None
                    else:
                        qres = verify_quote_on_page(vquote, cited_text)
                        qres_err = None if qres.ok else (qres.error or "quote check failed")

                    if qres_err is not None:
                        quote_ok = False
                        value_bound = False
                        needs_rev = True
                        cand_conf = min(cand_conf, Decimal("0.500"))
                        if explicit_bbox is not None and safe_page in visual_pages:
                            msg = (
                                f"Image-grounded fact '{cand.fact_type}' on visual p.{safe_page} "
                                "requires visual crop verification (quote not in digital text layer)."
                            )
                        else:
                            msg = f"Quote check flagged on p.{safe_page}: {qres_err}"
                        trust_flags.append(msg)
                        extra_flags.append(msg)
                    else:
                        quote_ok = True
                        # Bind critical numeric, period & date fields strictly to verified quote + cited lines (<=5 lines) (HIGH-01 / RT-CRIT-02)
                        grounding_parts = [vquote]
                        if 1 <= len(valid_lids) <= 5:
                            grounding_parts.extend(line_text_by_id[lid] for lid in valid_lids)
                        grounding_text = "\n".join(grounding_parts)
                        # Only multi-page savings statements may bind header statement/holding dates from page 1 header lines
                        date_fallback: str | None = None
                        if cand.fact_type == "savings_account" and safe_page > 1:
                            p1_lids = ordered_lids_by_page.get(1, [])[:12]
                            date_fallback = "\n".join(line_text_by_id[lid] for lid in p1_lids if lid in line_text_by_id)
                        # UK bank statements often print the year once in the header and yearless '20 Jul' on tx rows
                        year_context: str | None = (
                            f"{cited_text}\n{page_text.get(1, '')}" if cand.fact_type == "bank_credit" else None
                        )
                        bind_issues = verify_payload_values_in_text(
                            cand.fact_type,
                            payload_to_store,
                            grounding_text,
                            verbatim_quote=vquote,
                            date_fallback_text=date_fallback,
                            year_context_text=year_context,
                        )
                        if bind_issues:
                            value_bound = False
                            needs_rev = True
                            cand_conf = min(cand_conf, Decimal("0.500"))
                            for bi in bind_issues:
                                msg = f"Payload binding flagged on p.{safe_page} ({cand.fact_type}): {bi}"
                                trust_flags.append(msg)
                                extra_flags.append(msg)
                        else:
                            value_bound = True

            if cont_ok is False:
                needs_rev = True
                cand_conf = min(cand_conf, Decimal("0.500"))

            crop_rel = ""
            page_png = cdir / "01_ingest" / sf.id / "pages" / f"page_{safe_page:04d}.png"
            if not page_png.is_file() and san_pdf.is_file():
                try:
                    sandbox.render_page_png(san_pdf, safe_page, page_png)
                except sandbox.SandboxValidationError:
                    page_png = Path()
            if page_png.is_file():
                crop_name = f"crop_{run_tag}_{idx:03d}.png"
                sandbox.crop_proof_strip(page_png, bbox, crops_dir / crop_name)
                crop_rel = f"02_extract/{sf.id}/crops/{crop_name}"

            entity_key = sanitize_text(cand.entity_key or "employer_primary", max_len=64) or "employer_primary"
            if cand.fact_type in ("payslip", "employer_letter") and payload_to_store.get("employer_name"):
                entity_key = employer_entity_key(str(payload_to_store["employer_name"]), default=entity_key)

            fact_records.append(
                ExtractedFactRecord(
                    id=f"fact_{uuid.uuid4().hex[:12]}",
                    source_file_id=sf.id,
                    logical_document_id=doc_id,
                    entity_key=entity_key,
                    fact_type=cand.fact_type,
                    payload=payload_to_store,
                    confidence=cand_conf,
                    source_page=safe_page,
                    bbox_norm=[round(v, 5) for v in bbox],
                    crop_rel_path=crop_rel,
                    status="PENDING",
                    schema_valid=True,
                    needs_review=needs_rev,
                    quote_verified=quote_ok,
                    value_bound=value_bound,
                    continuity_ok=cont_ok,
                    trust_flags=sorted(set(trust_flags)),
                    provenance=provenance,
                    created_at=now,
                )
            )
        if extra_flags:
            merged_flags = sorted({*(clean_card.get("solicitor_flags") or []), *extra_flags})
            doc_rec.dossier_card = {**clean_card, "solicitor_flags": merged_flags}
            _atomic_write_json(ext_dir / "dossier.json", doc_rec.model_dump(mode="json"))
        _atomic_write_json(ext_dir / "facts.json", [f.model_dump(mode="json") for f in fact_records])
        return doc_rec, fact_records

    def import_agent_facts(
        self,
        case_slug: str,
        file_id: str,
        agent_payload: Mapping[str, Any],
    ) -> tuple[LogicalDocumentRecord, list[ExtractedFactRecord], CheckRunRecord]:
        """Agent-Native ICM ingestion hook: validates coding-agent JSON facts + quotes.py + continuity.py + PNG crops!"""
        cdir = self._case_dir(case_slug, must_exist=True)
        sf = self.get_source_file(case_slug, file_id)
        page_lines_file = cdir / "01_ingest" / sf.id / "page_lines.json"

        # Strictly reject locked (PASSWORD_REQUIRED), PENDING, or Stage-01 FAILED files (HIGH-02)
        can_recover_stage2 = sf.ingest_status == "FAILED" and page_lines_file.is_file()
        if sf.ingest_status != "READY" and not can_recover_stage2:
            raise ValueError(
                f"Cannot import facts for '{sf.original_filename}' ({sf.id}) while ingest_status is '{sf.ingest_status}'. "
                "Unlock or re-ingest the file cleanly first."
            )

        pages = self._load_page_lines(cdir, sf.id)
        bbox_by_line_id: dict[str, list[float]] = {}
        page_text: dict[int, str] = {}
        for p in pages:
            pnum = int(p.get("page_num", 1))
            texts: list[str] = []
            for line in p.get("lines", []) or []:
                lid = str(line.get("line_id", ""))
                txt = str(line.get("text", "")).strip()
                if lid and isinstance(line.get("bbox_norm"), list) and len(line["bbox_norm"]) == 4:
                    bbox_by_line_id[lid] = [float(v) for v in line["bbox_norm"]]
                if txt:
                    texts.append(txt)
            page_text[pnum] = "\n".join(texts)

        # Support both flat keys AND nested `dossier_card` / `continuity` aliases from factory/*.md packs
        nested_card = agent_payload.get("dossier_card")
        card_map: Mapping[str, Any] = nested_card if isinstance(nested_card, Mapping) else {}
        nested_cont = agent_payload.get("continuity")
        cont_map: Mapping[str, Any] = nested_cont if isinstance(nested_cont, Mapping) else {}

        doc_type = sanitize_text(agent_payload.get("doc_type") or card_map.get("doc_type") or "supporting_doc", max_len=40).lower()
        if doc_type not in ALLOWED_FACT_TYPES_BY_DOC_TYPE:
            raise ValueError(f"Unsupported doc_type: {doc_type!r}. Allowed: {sorted(ALLOWED_FACT_TYPES_BY_DOC_TYPE)}.")
        title = _safe_document_title(agent_payload.get("title") or sf.original_filename, doc_type, sf.original_filename)
        raw_summary = agent_payload.get("summary") if agent_payload.get("summary") is not None else card_map.get("summary")
        summary = sanitize_text(raw_summary or "", max_len=1000)
        raw_flags = agent_payload.get("solicitor_flags")
        if raw_flags is None:
            raw_flags = card_map.get("solicitor_flags")
        flags = [sanitize_text(fl, max_len=400) for fl in (raw_flags or []) if sanitize_text(fl, max_len=400)]
        raw_dates = agent_payload.get("key_dates") if agent_payload.get("key_dates") is not None else card_map.get("key_dates")
        key_dates = [sanitize_text(d, max_len=40) for d in (raw_dates or []) if sanitize_text(d, max_len=40)]

        raw_quotes = agent_payload.get("quotes")
        if raw_quotes is None:
            raw_quotes = agent_payload.get("verified_quotes")
        if raw_quotes is None:
            raw_quotes = card_map.get("verified_quotes") or card_map.get("quotes")

        # Deterministic quote verification on dossier quotes
        verified_quotes: list[ExtractedQuote] = []
        for idx, q in enumerate(raw_quotes or [], start=1):
            if not isinstance(q, Mapping):
                raise TypeError(
                    f"Quote entry #{idx} must be a JSON object {{'quote': '...', 'source_line_ids': [...], 'page_num': 1}}."
                )
            q_text = sanitize_text(q.get("quote", ""), max_len=1000)
            lids = [str(x) for x in (q.get("source_line_ids") or [])]
            pnum = _infer_page_num(lids, q.get("page_num"))
            qres = verify_quote_on_page(q_text, page_text.get(pnum, "")) if q_text else None
            verified_quotes.append(
                ExtractedQuote(
                    quote=q_text,
                    source_line_ids=lids,
                    page_num=pnum,
                    verified=bool(qres and qres.ok),
                )
            )

        # Deterministic bank math continuity check + auto-derived footers + derived Cat D lowest balance (CRIT-02, MED-04)
        cont_msgs: list[str] = []
        cont_checked_ok: bool | None = None
        derived_lowest_balance: Decimal | None = None
        cont_summary: dict[str, Any] | None = None

        raw_open = agent_payload.get("opening_balance")
        if raw_open is None:
            raw_open = cont_map.get("opening_balance")
        raw_close = agent_payload.get("closing_balance")
        if raw_close is None:
            raw_close = cont_map.get("closing_balance")
        raw_txs = agent_payload.get("transactions")
        if raw_txs is None:
            raw_txs = cont_map.get("transactions")
        raw_footers = agent_payload.get("page_footers")
        if raw_footers is None:
            raw_footers = cont_map.get("page_footers")

        # Auto-derive footers from page_lines.json whenever omitted so missing pages can't hide (MED-04)
        effective_footers = [sanitize_text(x, max_len=120) for x in (raw_footers or []) if sanitize_text(x, max_len=120)]
        if not effective_footers:
            effective_footers = extract_page_footers_from_page_lines(pages)

        tx_rows: list[BankTxRow] = []
        if raw_open not in (None, "") and raw_close not in (None, ""):
            open_dec = _parse_finite_decimal(raw_open, "opening_balance", allow_negative=True)
            close_dec = _parse_finite_decimal(raw_close, "closing_balance", allow_negative=True)
            for idx, tx in enumerate(raw_txs or [], start=1):
                if not isinstance(tx, Mapping):
                    raise TypeError(f"Transaction row {idx} must be a JSON object.")
                if not tx.get("tx_date"):
                    raise ValueError(f"Transaction row {idx} is missing required 'tx_date'.")
                raw_cr = tx.get("credit")
                raw_dr = tx.get("debit")
                raw_rb = tx.get("running_balance")
                cr_dec = Decimal("0.00") if raw_cr in (None, "") else _parse_finite_decimal(raw_cr, "credit")
                dr_dec = Decimal("0.00") if raw_dr in (None, "") else _parse_finite_decimal(raw_dr, "debit")
                rb_dec = (
                    None
                    if raw_rb in (None, "")
                    else _parse_finite_decimal(raw_rb, "running_balance", allow_negative=True)
                )
                tx_rows.append(
                    BankTxRow(
                        row_id=f"imp_tx_{idx}",
                        tx_date=sanitize_text(tx["tx_date"], max_len=32),
                        credit=cr_dec,
                        debit=dr_dec,
                        running_balance=rb_dec,
                        page_num=max(1, int(tx.get("page_num") or 1)),
                    )
                )
            cont_issues = verify_bank_continuity([
                StatementPeriodInput(
                    statement_id=sf.id,
                    opening_balance=open_dec,
                    closing_balance=close_dec,
                    transactions=tx_rows,
                    page_footer_texts=effective_footers,
                )
            ])
            cont_msgs = [ci.message for ci in cont_issues]
            # RT-CRIT-01: Ground opening/closing balances and imported transactions against actual page_lines.json text
            cont_msgs.extend(verify_statement_grounding(open_dec, close_dec, tx_rows, pages))
            flags.extend(cont_msgs)
            cont_checked_ok = not bool(cont_msgs)
            derived_lowest_balance = compute_lowest_balance_from_statement(open_dec, close_dec, tx_rows)
            cont_summary = {
                "account_key": "",
                "statement_id": sf.id,
                "statement_date": "",
                "opening_balance": str(open_dec),
                "closing_balance": str(close_dec),
                "derived_lowest_balance": str(derived_lowest_balance),
                "has_transactions": bool(tx_rows),
            }
        elif doc_type in ("bank_statement", "savings_account"):
            cont_checked_ok = False
            msg = "opening_balance/closing_balance omitted on bank/savings import — deterministic continuity check not run."
            cont_msgs.append(msg)
            flags.append(msg)

        # Strictly Pydantic-validate every imported fact & enforce doc_type compatibility before persisting
        max_page = max(1, int(sf.page_count or len(pages) or 1))
        allowed_ftypes = ALLOWED_FACT_TYPES_BY_DOC_TYPE[doc_type]
        candidates: list[ExtractedFactCandidate] = []
        raw_facts_list = list(agent_payload.get("facts") or [])
        has_bank_credits_in_import = any(
            isinstance(rf, Mapping) and sanitize_text(rf.get("fact_type", ""), 40) == "bank_credit"
            for rf in raw_facts_list
        )
        if doc_type == "bank_statement" and has_bank_credits_in_import and not tx_rows:
            cont_checked_ok = False
            msg = "Bank statement import supplied bank_credit facts with empty transactions list — continuity check incomplete."
            if msg not in cont_msgs:
                cont_msgs.append(msg)
            if msg not in flags:
                flags.append(msg)

        for raw_f in raw_facts_list:
            if not isinstance(raw_f, Mapping):
                raise TypeError("Each fact entry must be a JSON object.")
            ftype = sanitize_text(raw_f.get("fact_type", ""), max_len=40)
            if ftype not in allowed_ftypes:
                raise ValueError(
                    f"Fact type '{ftype}' is not permitted under doc_type '{doc_type}' (allowed: {sorted(allowed_ftypes)})."
                )
            payload_copy = dict(raw_f.get("payload") or {})
            fact_trust_flags: list[str] = list(cont_msgs)
            fact_cont_ok = cont_checked_ok

            if ftype == "savings_account":
                if derived_lowest_balance is not None and tx_rows:
                    payload_copy["derived_lowest_balance_native"] = str(derived_lowest_balance)
                    asserted_low = _parse_finite_decimal(
                        payload_copy.get("lowest_daily_balance_native"), "lowest_daily_balance_native"
                    )
                    if asserted_low > derived_lowest_balance:
                        fact_cont_ok = False
                        msg = (
                            f"Asserted lowest_daily_balance_native ({asserted_low}) exceeds minimum balance "
                            f"({derived_lowest_balance}) computed from imported transaction rows."
                        )
                        fact_trust_flags.append(msg)
                        flags.append(msg)
                else:
                    fact_cont_ok = False
                    msg = "No statement transactions supplied to deterministically verify 6-month minimum daily balance."
                    fact_trust_flags.append(msg)
                    flags.append(msg)

            validated_payload = validate_fact_payload(ftype, payload_copy)
            if cont_summary is not None and ftype in ("bank_statement_meta", "savings_account"):
                acct_key = (
                    f"{str(validated_payload.get('bank_name') or '').strip().lower()}:"
                    f"{str(validated_payload.get('account_last4') or '').strip()}"
                )
                cont_summary["account_key"] = acct_key
                cont_summary["statement_date"] = str(validated_payload.get("statement_date") or "")

            line_ids = [str(x).strip() for x in (raw_f.get("source_line_ids") or []) if str(x).strip()]
            source_page = _infer_page_num(line_ids, raw_f.get("source_page"))
            if source_page < 1 or source_page > max_page:
                raise ValueError(f"Fact 'source_page' ({source_page}) is outside document pages 1..{max_page}.")
            explicit_bbox: list[float] | None = None
            raw_bbox = raw_f.get("bbox_norm")
            if raw_bbox is not None:
                explicit_bbox = _parse_bbox_norm(raw_bbox)
            vquote = sanitize_text(raw_f.get("verbatim_quote") or "", max_len=1000)
            raw_conf = raw_f.get("confidence")
            conf = _parse_finite_decimal("0.980" if raw_conf in (None, "") else raw_conf, "confidence")

            candidates.append(
                ExtractedFactCandidate(
                    fact_type=ftype,
                    entity_key=sanitize_text(raw_f.get("entity_key") or "employer_primary", max_len=64) or "employer_primary",
                    payload=validated_payload,
                    confidence=conf,
                    source_page=source_page,
                    source_line_ids=line_ids,
                    bbox_norm=explicit_bbox,
                    verbatim_quote=vquote,
                    needs_review=bool(fact_cont_ok is False),
                    continuity_ok=fact_cont_ok,
                    trust_flags=fact_trust_flags,
                )
            )

        card = DossierCardPayload(
            doc_type=doc_type,
            summary=summary or f"Extracted {doc_type} ({sf.original_filename}).",
            key_dates=sorted(set(key_dates)),
            verified_quotes=verified_quotes,
            solicitor_flags=sorted(set(flags)),
        )
        card_dict = card.model_dump(mode="json")
        if cont_summary is not None:
            card_dict["continuity_summary"] = cont_summary

        doc_rec, fact_recs = self._persist_extraction(
            cdir=cdir,
            sf=sf,
            doc_type=doc_type,
            title=title,
            page_start=1,
            page_end=max(1, sf.page_count),
            dossier_card=card_dict,
            candidates=candidates,
            bbox_by_line_id=bbox_by_line_id,
            pages=pages,
            provenance="agent",
        )
        # Only flip Stage-02 FAILED -> READY AFTER validation & persistence fully succeed (LOW-09)
        if can_recover_stage2:
            sf.ingest_status = "READY"
            sf.ingest_error = ""
            _atomic_write_json(cdir / "01_ingest" / sf.id / "meta.json", sf.model_dump(mode="json"))

        run = self.run_audit(case_slug)
        return doc_rec, fact_recs, run

    # ------------------------------------------------------------------
    # Stage 03 Deterministic Appendix FM-SE v2026_12 Audit
    # ------------------------------------------------------------------
    def get_latest_run(self, case_slug: str) -> CheckRunRecord | None:
        cdir = self._case_dir(case_slug, must_exist=True)
        rfile = cdir / "03_audit" / "latest_run.json"
        if not rfile.is_file():
            return None
        return CheckRunRecord.model_validate(_read_json(rfile))

    def build_audit_input(
        self,
        case_slug: str,
        *,
        category_override: str | None = None,
        threshold_override: Decimal | None = None,
    ) -> tuple[CaseAuditInput, list[str], list[str], dict[str, list[str]]]:
        case = self.get_case(case_slug)
        eff_category = category_override or case.financial_category
        eff_threshold = case.threshold_amount
        if category_override is not None or threshold_override is not None:
            eff_threshold, _ = self._validate_case_fields(
                application_type=case.application_type,
                financial_category=eff_category,
                threshold_amount=threshold_override if threshold_override is not None else case.threshold_amount,
                oanda_spot_rate=case.oanda_spot_rate,
            )
        active_facts = self.list_facts(case_slug, active_only=True)

        employer_letters: list[EmployerLetterFact] = []
        payslips: list[PayslipFact] = []
        bank_statements: list[BankStatementMetaFact] = []
        bank_credits: list[BankCreditFact] = []
        savings_accounts: list[SavingsAccountFact] = []
        cohabitation_items: list[CohabitationFact] = []
        malformed_fact_ids: list[str] = []
        untrusted_by_id: dict[str, list[str]] = {}

        for fact in active_facts:
            if not fact.schema_valid:
                malformed_fact_ids.append(fact.id)
                continue
            try:
                typed = _build_typed_fact(
                    fid=fact.id,
                    entity_key=fact.entity_key,
                    fact_type=fact.fact_type,
                    p=fact.payload or {},
                    oanda_fallback=case.oanda_spot_rate,
                )
            except (KeyError, ValueError, TypeError, ArithmeticError):
                malformed_fact_ids.append(fact.id)
                continue

            # Collect deterministic trust-gate reasons for every unverified/low-confidence pending fact (CRIT-01)
            if fact.status == "PENDING":
                reasons: list[str] = list(fact.trust_flags)
                if fact.quote_verified is False and not any("quote" in r.lower() or "crop" in r.lower() for r in reasons):
                    reasons.append("quote verification failed")
                if fact.value_bound is False and not any("binding" in r.lower() or "crop" in r.lower() for r in reasons):
                    reasons.append("payload value not bound to verified quote")
                if fact.continuity_ok is False and not any("continuity" in r.lower() or "balance" in r.lower() or "transaction" in r.lower() for r in reasons):
                    reasons.append("bank continuity check failed or omitted")
                if fact.confidence < Decimal("0.800") and not reasons:
                    reasons.append(f"low confidence ({fact.confidence})")
                if fact.needs_review and not reasons:
                    reasons.append("marked needs_review")
                if reasons:
                    untrusted_by_id[fact.id] = reasons

            if fact.fact_type == "employer_letter":
                employer_letters.append(typed)
            elif fact.fact_type == "payslip":
                payslips.append(typed)
            elif fact.fact_type == "bank_statement_meta":
                bank_statements.append(typed)
            elif fact.fact_type == "bank_credit":
                bank_credits.append(typed)
            elif fact.fact_type == "savings_account":
                savings_accounts.append(typed)
            elif fact.fact_type == "cohabitation_item":
                cohabitation_items.append(typed)

        multiplicity_issues: list[str] = []
        current_emp_letter: EmployerLetterFact | None = None
        prev_emp_letters: list[EmployerLetterFact] = []
        if eff_category in CAT_B_CATS:
            current_emps = [e for e in employer_letters if e.is_current_employer]
            prev_emp_letters = [e for e in employer_letters if not e.is_current_employer]
            if len(current_emps) > 1:
                multiplicity_issues.append(
                    f"{len(current_emps)} employer letters are marked as current employer; set 'is_current_employer': false "
                    "on previous employer letter(s) (do not delete mandatory para 2(b) letters)."
                )
            elif len(current_emps) == 1:
                current_emp_letter = current_emps[0]
        else:
            if len(employer_letters) > 1:
                multiplicity_issues.append(
                    f"{len(employer_letters)} active employer letters found; remove or supersede the older letter before relying on automated checks."
                )
            elif len(employer_letters) == 1:
                current_emp_letter = employer_letters[0]

        if len(savings_accounts) > 1:
            multiplicity_issues.append(
                f"{len(savings_accounts)} active savings accounts found; V1 automates single-account Category D — reconcile combined savings manually or remove duplicate statement."
            )

        audit_input = CaseAuditInput(
            case_ref=case.case_ref,
            application_type=case.application_type,
            target_app_date=case.target_app_date,
            threshold=MonetaryAmount(amount=eff_threshold, currency_code=case.threshold_currency),
            threshold_override_reason=case.threshold_override_reason,
            financial_category=eff_category,
            employer_letter=current_emp_letter,
            previous_employer_letters=prev_emp_letters,
            payslips=payslips,
            bank_statements=bank_statements,
            bank_credits=bank_credits,
            savings_account=savings_accounts[-1] if len(savings_accounts) == 1 else None,
            cohabitation_items=cohabitation_items,
        )
        return audit_input, multiplicity_issues, malformed_fact_ids, untrusted_by_id

    def _check_cross_statement_chains(self, case_slug: str) -> list[str]:
        """Verify closing->opening continuity across consecutive statements of the same account (MED-04)."""
        by_account: dict[str, list[dict[str, Any]]] = {}
        for ld in self.list_logical_documents(case_slug):
            cs = ld.dossier_card.get("continuity_summary") if isinstance(ld.dossier_card, Mapping) else None
            if not isinstance(cs, Mapping):
                continue
            acct = str(cs.get("account_key") or "").strip()
            sdate = str(cs.get("statement_date") or "").strip()
            if not acct or not sdate or cs.get("opening_balance") is None or cs.get("closing_balance") is None:
                continue
            by_account.setdefault(acct, []).append(dict(cs))

        chain_msgs: list[str] = []
        for acct, entries in sorted(by_account.items()):
            if len(entries) < 2:
                continue
            entries.sort(key=lambda e: (str(e.get("statement_date") or ""), str(e.get("statement_id") or "")))
            stmt_inputs: list[StatementPeriodInput] = []
            for e in entries:
                try:
                    op = Decimal(str(e["opening_balance"]))
                    cl = Decimal(str(e["closing_balance"]))
                except (InvalidOperation, ValueError):
                    continue
                stmt_inputs.append(
                    StatementPeriodInput(
                        statement_id=str(e.get("statement_id") or acct),
                        opening_balance=op,
                        closing_balance=cl,
                        transactions=[],
                        page_footer_texts=[],
                    )
                )
            if len(stmt_inputs) >= 2:
                for ci in verify_bank_continuity(stmt_inputs):
                    if ci.code == "STATEMENT_CHAIN_BREAK":
                        # Redact-safe summary without raw original filenames (RT-HIGH-02)
                        chain_msgs.append(
                            f"Cross-statement balance break detected for account '{acct}' "
                            f"between consecutive statements ({ci.statement_id}); verify missing pages or statement gap."
                        )
        return chain_msgs

    def run_audit(
        self,
        case_slug: str,
        *,
        category_override: str | None = None,
        threshold_override: Decimal | None = None,
        persist: bool = True,
    ) -> CheckRunRecord:
        cdir = self._case_dir(case_slug, must_exist=True)
        case = self.get_case(case_slug)
        audit_input, multiplicity_issues, malformed_fact_ids, untrusted_by_id = self.build_audit_input(
            case_slug,
            category_override=category_override,
            threshold_override=threshold_override,
        )
        result = evaluate_appendix_fm_v2026_12(audit_input)
        primary_source_url = load_rules_config()["primary_source_url"]

        # Fact Trust Gate (CRIT-01 / RT-HIGH-02): NEVER emit DATA_VERIFIED when any consumed input fact failed verification.
        # Use structured non-PII reason codes in finding.summary so raw document quotes/addresses cannot leak into exports.
        if untrusted_by_id:
            for finding in result.findings:
                if finding.status != CheckStatus.DATA_VERIFIED:
                    continue
                bad_consumed = [fid for fid in finding.input_fact_ids if fid in untrusted_by_id]
                if bad_consumed:
                    reason_tags: set[str] = set()
                    for fid in bad_consumed:
                        for raw_r in untrusted_by_id[fid]:
                            low_r = raw_r.lower()
                            if "image-only" in low_r or "visual crop" in low_r:
                                reason_tags.add("image-only scan requires visual crop review")
                            elif "quote" in low_r:
                                reason_tags.add("quote verification failed")
                            elif "binding" in low_r or "payload" in low_r:
                                reason_tags.add("payload value/date binding failed")
                            elif "continuity" in low_r or "balance" in low_r or "transaction" in low_r:
                                reason_tags.add("bank continuity verification failed")
                            elif "line_id" in low_r or "bbox" in low_r:
                                reason_tags.add("source line/crop verification failed")
                            else:
                                reason_tags.add("fact flagged for manual review")
                    tag_summary = "; ".join(sorted(reason_tags)[:4]) or "fact failed deterministic verification"
                    finding.status = CheckStatus.NEEDS_REVIEW
                    finding.summary = (
                        f"{finding.summary} [UNVERIFIED INPUTS — {len(bad_consumed)} consumed fact(s) "
                        f"({', '.join(bad_consumed[:4])}): {tag_summary}. "
                        "Inspect zoomed PNG proof crops and local facts.json before relying on this calculation.]"
                    )

        # Cross-statement balance chaining check (MED-04)
        chain_issues = self._check_cross_statement_chains(case_slug)
        if chain_issues:
            c_hash = hashlib.sha256(json.dumps(sorted(chain_issues)).encode()).hexdigest()[:16]
            result.findings.insert(
                0,
                CheckFinding(
                    check_code="BANK_STATEMENT_CHAIN_CONTINUITY",
                    group="triage",
                    status=CheckStatus.NEEDS_REVIEW,
                    formula_rendered="Consecutive statements for the same account must satisfy prev_closing == next_opening (+/- GBP 0.01)",
                    summary=" ".join(chain_issues),
                    govuk_ref="Appendix FM-SE para 1(a)",
                    govuk_url=primary_source_url,
                    rule_verified_date=result.rule_verified_date,
                    consumes_fact_types=["bank_statement_meta", "savings_account"],
                    input_fact_ids=[],
                    input_hash=c_hash,
                ),
            )

        if multiplicity_issues:
            m_hash = hashlib.sha256(json.dumps(sorted(multiplicity_issues)).encode()).hexdigest()[:16]
            result.findings.insert(
                0,
                CheckFinding(
                    check_code="MULTIPLICITY_CONFLICT",
                    group="triage",
                    status=CheckStatus.NEEDS_REVIEW,
                    formula_rendered="Active singular slot count (current employer_letter, savings_account) <= 1",
                    summary=" ".join(multiplicity_issues),
                    govuk_ref="Appendix FM-SE specified evidence",
                    govuk_url=primary_source_url,
                    rule_verified_date=result.rule_verified_date,
                    consumes_fact_types=["employer_letter", "savings_account"],
                    input_fact_ids=[],
                    input_hash=m_hash,
                ),
            )

        if malformed_fact_ids:
            bad_ids = sorted(malformed_fact_ids)
            b_hash = hashlib.sha256(json.dumps(bad_ids).encode()).hexdigest()[:16]
            result.findings.insert(
                0,
                CheckFinding(
                    check_code="MALFORMED_FACT_REVIEW",
                    group="triage",
                    status=CheckStatus.NEEDS_REVIEW,
                    formula_rendered="All active extracted facts must satisfy typed Appendix FM-SE schemas",
                    summary=f"{len(bad_ids)} active extracted fact(s) have invalid/incomplete fields and were excluded from calculation.",
                    govuk_ref="Appendix FM-SE evidentiary integrity",
                    govuk_url=primary_source_url,
                    rule_verified_date=result.rule_verified_date,
                    consumes_fact_types=["extracted_fact"],
                    input_fact_ids=bad_ids,
                    input_hash=b_hash,
                ),
            )

        run = CheckRunRecord(
            id=f"run_{uuid.uuid4().hex[:12]}",
            rule_pack_version=result.rule_pack_version,
            rule_engine_version=result.rule_engine_version,
            rule_verified_date=result.rule_verified_date,
            input_snapshot=audit_input.model_dump(mode="json"),
            result_payload=result.model_dump(mode="json"),
            created_at=_now_iso(),
        )
        if persist:
            _atomic_write_json(cdir / "03_audit" / "latest_run.json", run.model_dump(mode="json"))
            _atomic_write_text(cdir / "03_audit" / "check.md", _render_stage03_check_md(case, result))
        return run

    # ------------------------------------------------------------------
    # Quote-Cited Case Document Q&A
    # ------------------------------------------------------------------
    def investigate_case(
        self,
        case_slug: str,
        question: str,
        *,
        backend: str | None = None,
    ) -> CaseInvestigationResult:
        cdir = self._case_dir(case_slug, must_exist=True)
        case = self.get_case(case_slug)
        sf_by_id = {sf.id: sf for sf in self.list_source_files(case_slug)}
        docs = self.list_logical_documents(case_slug)

        doc_inputs: list[CaseDocumentInput] = []
        unreadable = 0
        for ld in docs:
            sf = sf_by_id.get(ld.source_file_id)
            pages: list[dict[str, Any]] = []
            try:
                all_pages = self._load_page_lines(cdir, ld.source_file_id)
                for p in all_pages:
                    try:
                        pnum = int(p.get("page_num", 1))
                    except (TypeError, ValueError):
                        continue
                    if ld.page_start <= pnum <= ld.page_end:
                        pages.append(p)
            except Exception:  # noqa: BLE001 — tolerate corrupt local JSON cleanly
                unreadable += 1

            doc_inputs.append(
                CaseDocumentInput(
                    doc_id=ld.id,
                    source_file_id=ld.source_file_id,
                    title=ld.title,
                    doc_type=ld.doc_type,
                    original_filename=sf.original_filename if sf else ld.title,
                    dossier_card=ld.dossier_card,
                    pages=pages,
                )
            )

        res = investigate_case_documents(
            question=question,
            docs=doc_inputs,
            route_pack_id=case.route_pack_id,
            backend=backend,
        )
        if unreadable > 0:
            res.solicitor_warnings.insert(
                0,
                f"{unreadable} document(s) had unavailable or corrupt extracted text and were skipped — inspect their page images directly.",
            )
        return res

    # ------------------------------------------------------------------
    # Stage 04 Exports
    # ------------------------------------------------------------------
    def build_client_chase_text(self, case_slug: str, firm_label: str = "Your Immigration Adviser") -> str:
        case = self.get_case(case_slug)
        latest_run = self.get_latest_run(case_slug)
        if latest_run is None or not latest_run.result_payload:
            return ""
        result = AuditRunResult.model_validate(latest_run.result_payload)
        first_name = (case.client_display_name.split() or ["Client"])[0]
        return render_client_chase_checklist(
            result=result,
            client_first_name=first_name,
            firm_name=firm_label,
            factory_root=DEFAULT_FACTORY_ROOT,
        )

    def build_ukvi_bundle_bytes(
        self,
        case_slug: str,
        max_part_bytes: int = int(4.5 * 1024 * 1024),
    ) -> tuple[str, str, bytes, int]:
        """Assemble bookmarked `<5 MB` UKVI PDF bundle (auto-splits for VFS 5 MB & TLScontact UKVCAS 6 MB)."""
        cdir = self._case_dir(case_slug, must_exist=True)
        case = self.get_case(case_slug)
        ready_files = [sf for sf in self.list_source_files(case_slug) if sf.ingest_status == "READY"]
        if not ready_files:
            raise ValueError("No processed evidence files are available to bundle.")

        title_by_sf = {ld.source_file_id: ld.title for ld in self.list_logical_documents(case_slug)}
        sandbox = load_sandbox_cli()
        slug = safe_filename_slug(case.case_ref)

        exports_dir = cdir / "04_exports"
        exports_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=exports_dir, prefix=".tmp_bundle_") as tmp_str:
            tmp = Path(tmp_str)
            pdf_items: list[tuple[str, Path]] = []
            for idx, sf in enumerate(ready_files, start=1):
                label = title_by_sf.get(sf.id, sf.original_filename)
                item_pdf = tmp / f"item_{idx:03d}.pdf"
                if sf.mime_type == "application/pdf":
                    san_path = cdir / "01_ingest" / sf.id / "sanitized.pdf"
                    if not san_path.is_file():
                        raise ValueError(
                            f"Sanitized PDF missing for '{sf.original_filename}' ({sf.id}); re-ingest before bundling."
                        )
                    item_pdf.write_bytes(san_path.read_bytes())
                else:
                    p1_png = cdir / "01_ingest" / sf.id / "pages" / "page_0001.png"
                    if not p1_png.is_file():
                        raise ValueError(
                            f"Sanitized image missing for '{sf.original_filename}' ({sf.id}); re-ingest before bundling."
                        )
                    with Image.open(io.BytesIO(p1_png.read_bytes())) as img:
                        rgb = sandbox.flatten_to_rgb(ImageOps.exif_transpose(img))
                        rgb.thumbnail((2200, 2200), Image.Resampling.LANCZOS)
                        rgb.save(item_pdf, format="PDF", resolution=150.0, quality=85)
                pdf_items.append((label, item_pdf))

            parts = sandbox.build_split_ukvi_bundle(pdf_items, tmp / "out", max_part_bytes=max_part_bytes)
            if len(parts) == 1:
                return f"{slug}_ukvi_bundle.pdf", "application/pdf", parts[0].read_bytes(), 1

            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for part in parts:
                    zf.writestr(part.name, part.read_bytes())
            return f"{slug}_ukvi_bundle_parts.zip", "application/zip", zip_buf.getvalue(), len(parts)

    def build_cover_letter_docx_bytes(self, case_slug: str) -> bytes:
        cdir = self._case_dir(case_slug, must_exist=True)
        case = self.get_case(case_slug)
        latest_run = self.get_latest_run(case_slug)
        if latest_run is None or not latest_run.result_payload:
            raise ValueError("Run an audit first before exporting a Cover Letter.")
        result = AuditRunResult.model_validate(latest_run.result_payload)
        evidence_index = [ld.title for ld in self.list_logical_documents(case_slug)] or [
            sf.original_filename for sf in self.list_source_files(case_slug)
        ]
        exports_dir = cdir / "04_exports"
        exports_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=exports_dir, prefix=".tmp_docx_") as tmp_str:
            out_path = Path(tmp_str) / "cover_letter.docx"
            render_cover_letter_docx(
                result=result,
                case_ref=case.case_ref,
                application_type=case.application_type,
                financial_category=case.financial_category,
                evidence_index=evidence_index,
                out_path=out_path,
                factory_root=DEFAULT_FACTORY_ROOT,
            )
            return out_path.read_bytes()

    def build_redacted_audit_zip_bytes(self, case_slug: str) -> bytes:
        cdir = self._case_dir(case_slug, must_exist=True)
        case = self.get_case(case_slug)
        latest_run = self.get_latest_run(case_slug)
        if latest_run is None or not latest_run.result_payload:
            raise ValueError("Run an audit first before exporting an Audit Pack.")
        result = AuditRunResult.model_validate(latest_run.result_payload)
        extra_terms: list[str] = []
        if case.case_ref and case.case_ref.strip():
            extra_terms.append(case.case_ref.strip())
        if case.client_display_name and case.client_display_name.strip():
            extra_terms.append(case.client_display_name.strip())
            # Also redact individual name parts (>=3 chars) so "Priya Patel" can't leak via partial surname in case_ref
            for part in re.split(r"[\s_\-]+", case.client_display_name.strip()):
                if len(part) >= 3:
                    extra_terms.append(part)
        for sf in self.list_source_files(case_slug):
            if sf.original_filename and sf.original_filename.strip():
                extra_terms.append(sf.original_filename.strip())
                stem = Path(sf.original_filename).stem.strip()
                if len(stem) >= 4:
                    extra_terms.append(stem)
        if case.threshold_override_reason and case.threshold_override_reason.strip():
            # Redact PII inside override reasons via redact_uk_pii while keeping statutory refs intact
            pass
        for fact in self.list_facts(case_slug, active_only=True):
            if fact.entity_key and fact.entity_key.startswith("emp_"):
                extra_terms.append(fact.entity_key)
            for key in ("employer_name", "bank_name", "source_name"):
                val = fact.payload.get(key)
                if isinstance(val, str) and val.strip():
                    extra_terms.append(val.strip())
            last4 = fact.payload.get("account_last4")
            if isinstance(last4, str) and last4.strip():
                extra_terms.append(f"****{last4.strip()}")
        exports_dir = cdir / "04_exports"
        exports_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=exports_dir, prefix=".tmp_audit_") as tmp_str:
            zip_path = Path(tmp_str) / "audit_export.zip"
            render_redacted_audit_export(
                result=result,
                case_ref="[REDACTED-CASE]",
                check_run_id=latest_run.id,
                zip_out_path=zip_path,
                factory_root=DEFAULT_FACTORY_ROOT,
                extra_redact_terms=extra_terms,
            )
            return zip_path.read_bytes()
