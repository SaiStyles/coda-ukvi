"""Deterministic Stage 04 renderers — ZERO LLM prose.

Produces:
1. Plain-English Missing/Stale Document Checklist (`.txt`)
2. Deterministic `.docx` Cover Letter Skeleton (`python-docx`)
3. Optional PII-Redacted Shareable Audit Summary `.zip`
"""

from __future__ import annotations

import json
import re
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from docx import Document

from app.paths import resolve_factory_root
from app.pipeline.verifiers.quotes import redact_uk_pii
from app.rules.uk.appendix_fm.v2026_12 import AuditRunResult, CheckStatus

DEFAULT_FACTORY_ROOT = resolve_factory_root()
_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff\ufdd0-\ufdef\ufffe\uffff]")


def _xml_safe(value: str) -> str:
    return _XML_ILLEGAL_RE.sub(" ", str(value))


def render_client_chase_checklist(
    result: AuditRunResult,
    client_first_name: str,
    firm_name: str,
    factory_root: Path = DEFAULT_FACTORY_ROOT,
) -> str:
    tpl_path = factory_root / "routes" / "appendix-fm" / "templates" / "chase_checklist.md"
    template = tpl_path.read_text(encoding="utf-8")

    actions = [f.client_action_text for f in result.findings if f.client_action_text]
    lines: list[str] = []
    if result.out_of_scope_financial:
        lines.append(
            "- [MANUAL REVIEW NEEDED: Automated category financial math was skipped (out-of-scope category); "
            "review 03_audit/check.md and complete financial calculation manually.]"
        )
    lines.extend(f"- {item}" for item in actions)
    if not lines:
        if any(f.status in (CheckStatus.NEEDS_REVIEW, CheckStatus.DISCREPANCY) for f in result.findings):
            lines.append(
                "- [MANUAL REVIEW NEEDED: Flagged checks remain on this file; review 03_audit/check.md before sending.]"
            )
        else:
            lines.append("- No missing or stale document items currently flagged.")
    action_block = "\n".join(lines)

    return (
        template.replace("{{ client_first_name }}", client_first_name)
        .replace("{{ target_app_date }}", str(result.target_app_date))
        .replace("{{ action_items }}", action_block)
        .replace("{{ firm_name }}", firm_name)
    )


def render_cover_letter_docx(
    result: AuditRunResult,
    case_ref: str,
    application_type: str,
    financial_category: str,
    evidence_index: list[str],
    out_path: Path,
    factory_root: Path = DEFAULT_FACTORY_ROOT,
) -> Path:
    """Build deterministic Word `.docx` Cover Letter Skeleton using pure MIT `python-docx`."""
    spec = yaml.safe_load(
        (factory_root / "routes" / "appendix-fm" / "templates" / "cover_letter_spec.yaml").read_text(encoding="utf-8")
    )
    disclaimers = yaml.safe_load((factory_root / "_shared" / "disclaimers.yaml").read_text(encoding="utf-8"))

    doc = Document()
    doc.add_heading(_xml_safe(spec["document_title"]), level=0)
    doc.add_paragraph(_xml_safe(f"Rule Pack: {result.rule_pack_version} (Verified {result.rule_verified_date})"))

    if result.out_of_scope_financial:
        p = doc.add_paragraph()
        p.add_run(_xml_safe(disclaimers["bundle_only_out_of_scope_banner"])).bold = True

    fact_values = {
        "case_ref": _xml_safe(case_ref),
        "application_type": _xml_safe(application_type),
        "target_app_date": _xml_safe(str(result.target_app_date)),
        "financial_category": _xml_safe(financial_category),
        "threshold_display": _xml_safe(f"{result.threshold.currency_code} {result.threshold.amount:,.2f}"),
    }

    for section in spec["sections"]:
        doc.add_heading(_xml_safe(section["heading"]), level=1)
        kind = section["kind"]
        if kind == "deterministic_fact_table":
            table = doc.add_table(rows=1, cols=2)
            table.rows[0].cells[0].text = "Field"
            table.rows[0].cells[1].text = "Verified Value"
            for fkey in section["fields"]:
                row = table.add_row().cells
                row[0].text = _xml_safe(fkey)
                row[1].text = _xml_safe(fact_values.get(fkey, ""))
        elif kind == "solicitor_placeholder":
            p = doc.add_paragraph()
            p.add_run(_xml_safe(section["placeholder"])).bold = True
        elif kind == "deterministic_checks_table":
            groups = set(section["include_groups"])
            matching = [f for f in result.findings if f.group in groups]
            if not matching:
                doc.add_paragraph("Not applicable / no checks recorded in this group.")
            else:
                table = doc.add_table(rows=1, cols=4)
                hdr = table.rows[0].cells
                hdr[0].text, hdr[1].text, hdr[2].text, hdr[3].text = "Check", "Status", "Formula & Findings", "GOV.UK Ref"
                for f in matching:
                    row = table.add_row().cells
                    row[0].text = _xml_safe(f.check_code)
                    row[1].text = _xml_safe(f.status.value)
                    row[2].text = _xml_safe(f"{f.formula_rendered}\n{f.summary}")
                    row[3].text = _xml_safe(f.govuk_ref)
        elif kind == "deterministic_bundle_index":
            for idx, item in enumerate(evidence_index, start=1):
                doc.add_paragraph(_xml_safe(f"{idx}. {item}"))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out_path))
    return out_path


def render_redacted_audit_export(
    result: AuditRunResult,
    case_ref: str,
    check_run_id: str,
    zip_out_path: Path,
    factory_root: Path = DEFAULT_FACTORY_ROOT,
    extra_redact_terms: list[str] | None = None,
) -> tuple[dict[str, Any], Path]:
    """Build a PII-redacted shareable Audit JSON + Markdown + rules snapshot `.zip`."""
    disclaimers = yaml.safe_load((factory_root / "_shared" / "disclaimers.yaml").read_text(encoding="utf-8"))
    now_iso = datetime.now(UTC).isoformat()

    def _scrub(text: str) -> str:
        return redact_uk_pii(text, extra_terms=extra_redact_terms)

    audit_payload: dict[str, Any] = {
        "jurisdiction": result.jurisdiction,
        "route_pack_id": result.route_pack_id,
        "rule_pack_version": result.rule_pack_version,
        "rule_engine_version": result.rule_engine_version,
        "rule_verified_date": result.rule_verified_date,
        "non_verdict_banner": disclaimers["non_verdict_banner"],
        "case_ref": _scrub(case_ref),
        "target_app_date": str(result.target_app_date),
        "threshold_display": f"{result.threshold.currency_code} {result.threshold.amount:,.2f}",
        "check_run_id": _scrub(check_run_id),
        "generated_at": now_iso,
        "checks": [
            {
                "check_code": f.check_code,
                "status": f.status.value,
                "formula_rendered": _scrub(f.formula_rendered),
                "summary": _scrub(f.summary),
                "govuk_ref": _scrub(f.govuk_ref),
                "input_hash": f.input_hash,
            }
            for f in result.findings
        ],
    }

    payload_json = json.dumps(audit_payload, indent=2)

    md_lines = [
        f"# Coda Verification Audit Record — {audit_payload['case_ref']}",
        "",
        f"> {audit_payload['non_verdict_banner']}",
        "",
        f"- **Rule Pack:** `{result.rule_pack_version}` (verified {result.rule_verified_date})",
        f"- **Target Application Date:** `{result.target_app_date}`",
        f"- **Generated At:** `{now_iso}`",
        "",
        "## Checks",
    ]
    for c in audit_payload["checks"]:
        md_lines.append(f"- **{c['check_code']}** (`{c['status']}`) — {c['summary']} *[{c['govuk_ref']}]*")
    audit_md = "\n".join(md_lines) + "\n"

    rules_filename = f"{result.rule_pack_version}.yaml"
    rules_path = factory_root / "routes" / result.route_pack_id / "rules" / rules_filename

    zip_out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("audit_data.json", payload_json)
        zf.writestr("03_audit/check.md", audit_md)
        zf.writestr(f"rules/{rules_filename}", rules_path.read_text(encoding="utf-8"))

    return audit_payload, zip_out_path
