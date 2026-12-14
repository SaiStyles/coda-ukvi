"""Agent-Native & Human-Friendly Pure-Python Local CLI (`coda`) for Coda UKVI.

Zero Django. Zero Browser Server. Zero Postgres. Zero SQLite. Zero Docker. Zero extra API keys!

Commands:
    coda init <case_ref> ...                   # Open a new local case folder
    coda ingest <case_slug> <files...>         # Scrub PDFs/images, render PNGs, extract [p1:L001] lines
    coda unlock <case_slug> <file_id>          # Unlock a password-protected PDF strictly in RAM
    coda import-facts <slug> <file_id> <json>  # Import coding-agent facts (runs Pydantic + quotes.py + crops + audit!)
    coda audit <case_slug> [--json]            # Run deterministic Appendix FM-SE v2026_12 math
    coda ask <case_slug> "<question>"          # Quote-cited multi-document case search
    coda bundle <case_slug> [--out dir]        # Build <5 MB VFS / UKVCAS split PDF bundle
    coda export <case_slug> [--out dir]        # Export Client Chase .txt, Cover Letter .docx, Audit .zip & <5 MB bundle
    coda list                                  # List local cases in .local_storage/cases/
    coda delete <case_slug>                    # Permanently delete a local case folder
    coda demo                                  # Optional: generate synthetic UK PDFs & run a sample audit
"""

from __future__ import annotations

import argparse
import getpass
import importlib.util
import json
import os
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from app.cases.store import (
    APPLICATION_TYPE_VALUES,
    FINANCIAL_CATEGORY_VALUES,
    STANDARD_MIR,
    CaseNotFoundError,
    FileCaseStore,
    safe_filename_slug,
    sanitize_text,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
EXTRACT_PROVIDER_CHOICES = ("ollama", "openai")
QA_PROVIDER_CHOICES = ("offline", "ollama", "openai")


def _parse_dotenv_value(raw_val: str) -> str:
    """Parse quoted/unquoted .env values handling inline comments & escaped quotes cleanly (D-12)."""
    val = raw_val.strip()
    if not val:
        return ""
    if val[0] in ("'", '"'):
        quote = val[0]
        # Walk to the matching unescaped closing quote, ignoring any trailing inline `# comment`
        chars: list[str] = []
        i = 1
        while i < len(val):
            ch = val[i]
            if quote == '"' and ch == "\\" and i + 1 < len(val):
                chars.append(val[i + 1])
                i += 2
                continue
            if ch == quote:
                return "".join(chars)
            chars.append(ch)
            i += 1
        # Unterminated quote: drop the stray leading quote cleanly
        return "".join(chars)
    # Unquoted value: strip whitespace + `# comment` (space or tab before `#`)
    for idx, ch in enumerate(val):
        if ch == "#" and idx > 0 and val[idx - 1] in (" ", "\t"):
            return val[:idx].rstrip()
    return val


def _load_dotenv(env_path: Path) -> None:
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, val = line.split("=", 1)
        clean_key = key.strip()
        if clean_key:
            os.environ.setdefault(clean_key, _parse_dotenv_value(val))


def _print_findings_table(result_payload: dict[str, Any]) -> None:
    findings = result_payload.get("findings", [])
    print(f"Rule pack: {sanitize_text(result_payload.get('rule_pack_version'), 80)} (verified {sanitize_text(result_payload.get('rule_verified_date'), 32)})")
    print(f"Target date: {sanitize_text(result_payload.get('target_app_date'), 32)} | Threshold: GBP {sanitize_text(result_payload.get('threshold', {}).get('amount'), 32)}")
    print("-" * 76)
    for f in findings:
        print(f"[{sanitize_text(f['status'], 24):19s}] {sanitize_text(f['check_code'], 64)}")
        print(f"  Formula : {sanitize_text(f['formula_rendered'], 600)}")
        print(f"  Finding : {sanitize_text(f['summary'], 1000)}")
        print(f"  Citation: {sanitize_text(f['govuk_ref'], 200)}")
        if f.get("client_action_text"):
            print(f"  Chase   : {sanitize_text(f['client_action_text'], 600)}")
    print("-" * 76)


def _cmd_demo(store: FileCaseStore, args: argparse.Namespace) -> int:
    gen_path = REPO_ROOT / "fixtures" / "generator" / "build_fixtures.py"
    if not gen_path.is_file():
        cwd_gen = Path.cwd() / "fixtures" / "generator" / "build_fixtures.py"
        if cwd_gen.is_file():
            gen_path = cwd_gen
        else:
            print(
                "Synthetic demo fixtures are included in the git repository (not the PyPI wheel). "
                "To audit your own local PDFs, run: coda init <case_ref> && coda ingest <slug> <files...>",
                file=sys.stderr,
            )
            return 1
    spec = importlib.util.spec_from_file_location("coda_demo_fixtures", gen_path)
    if spec is None or spec.loader is None:
        print(f"Fixture generator not found at {gen_path}", file=sys.stderr)
        return 1
    mod = importlib.util.module_from_spec(spec)
    sys.modules["coda_demo_fixtures"] = mod
    spec.loader.exec_module(mod)
    mod.build_all()

    slug = "demo-flrm-cat-a"
    try:
        store.delete_case(slug)
    except CaseNotFoundError:
        pass

    case = store.create_case(
        case_ref="DEMO-FLRM-CAT-A",
        client_display_name="Priya & Sam Patel (Synthetic Demo)",
        application_type="FLR(M)",
        financial_category="cat_a_salaried",
        target_app_date=date(2026, 12, 10),
        threshold_amount=STANDARD_MIR,
    )
    sample_dir = gen_path.resolve().parents[1] / ".build" / "cat-a-clean"
    spec_path = gen_path.resolve().parents[1] / "specs" / "cat-a-clean.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    pdfs = sorted(sample_dir.glob("*.pdf"))
    for pdf in pdfs:
        sf = store.ingest_bytes(case.slug, pdf.name, pdf.read_bytes(), run_extractor=False)
        pages = store.get_page_lines(case.slug, sf.id) if hasattr(store, "get_page_lines") else json.loads(
            (store.root / case.slug / "01_ingest" / sf.id / "page_lines.json").read_text(encoding="utf-8")
        )
        payload = mod.build_demo_import_payload(pdf.name, spec, pages)
        store.import_agent_facts(case.slug, sf.id, payload)

    run = store.get_latest_run(case.slug)
    print(f"Loaded synthetic demo case '{case.slug}' ({len(pdfs)} PDFs) -> {store.root / case.slug}")
    if run and run.result_payload:
        _print_findings_table(run.result_payload)
    print(f"\nExplore outputs with: ./coda export {case.slug}  (or delete with: ./coda delete {case.slug})")
    return 0


def _cmd_list(store: FileCaseStore, _args: argparse.Namespace) -> int:
    cases = store.list_cases()
    if not cases:
        print(f"No local cases in {store.root}. Run `./coda demo` or `./coda init <case_ref>` to start.")
        return 0
    for c in cases:
        print(f"{c.slug:28s} | {c.application_type:15s} | {c.financial_category:25s} | target {c.target_app_date} | GBP {c.threshold_amount}")
    return 0


def _cmd_init(store: FileCaseStore, args: argparse.Namespace) -> int:
    if args.app_type not in APPLICATION_TYPE_VALUES:
        print(f"Invalid --app-type. Choose from: {sorted(APPLICATION_TYPE_VALUES)}", file=sys.stderr)
        return 2
    if args.category not in FINANCIAL_CATEGORY_VALUES:
        print(f"Invalid --category. Choose from: {sorted(FINANCIAL_CATEGORY_VALUES)}", file=sys.stderr)
        return 2
    case = store.create_case(
        case_ref=args.case_ref,
        client_display_name=args.client or args.case_ref,
        application_type=args.app_type,
        financial_category=args.category,
        target_app_date=date.fromisoformat(args.target_date),
        threshold_amount=Decimal(args.threshold),
        threshold_override_reason=args.threshold_reason or "",
        oanda_spot_rate=Decimal(args.oanda) if args.oanda else None,
    )
    print(json.dumps({"slug": case.slug, "folder": str(store.root / case.slug)}, indent=2))
    return 0


def _cmd_update(store: FileCaseStore, args: argparse.Namespace) -> int:
    if args.app_type is not None and args.app_type not in APPLICATION_TYPE_VALUES:
        print(f"Invalid --app-type. Choose from: {sorted(APPLICATION_TYPE_VALUES)}", file=sys.stderr)
        return 2
    if args.category is not None and args.category not in FINANCIAL_CATEGORY_VALUES:
        print(f"Invalid --category. Choose from: {sorted(FINANCIAL_CATEGORY_VALUES)}", file=sys.stderr)
        return 2
    clear_oanda = args.oanda == ""
    oanda_val = Decimal(args.oanda) if (args.oanda is not None and args.oanda != "") else None
    updated = store.update_case(
        args.case_slug,
        application_type=args.app_type,
        financial_category=args.category,
        target_app_date=date.fromisoformat(args.target_date) if args.target_date else None,
        threshold_amount=Decimal(args.threshold) if args.threshold is not None else None,
        threshold_override_reason=args.threshold_reason,
        oanda_spot_rate=oanda_val,
        clear_oanda=clear_oanda,
    )
    print(
        json.dumps(
            {
                "slug": updated.slug,
                "application_type": updated.application_type,
                "financial_category": updated.financial_category,
                "target_app_date": str(updated.target_app_date),
                "threshold_amount": str(updated.threshold_amount),
                "oanda_spot_rate": str(updated.oanda_spot_rate) if updated.oanda_spot_rate is not None else None,
            },
            indent=2,
        )
    )
    return 0


def _cmd_files(store: FileCaseStore, args: argparse.Namespace) -> int:
    case = store.get_case(args.case_slug)
    files = store.list_source_files(case.slug)
    items = [_format_ingest_item(store, case.slug, sf) for sf in files]
    if args.json:
        print(json.dumps(items, indent=2))
        return 0
    if not items:
        print(f"No files ingested in '{case.slug}'.")
        return 0
    for item in items:
        err = f" | {item['error']}" if item.get("error") else ""
        print(f"{item['file_id']:16s} | {item['status']:17s} | {item['pages']:3d}p | {item['filename']}{err}")
    return 0


def _format_ingest_item(store: FileCaseStore, case_slug: str, sf: Any) -> dict[str, Any]:
    rendered_pngs = [
        str(store.root / case_slug / p["png_rel"])
        for p in (sf.page_manifest or [])
        if p.get("png_rel")
    ]
    item: dict[str, Any] = {
        "file_id": sf.id,
        "filename": sf.original_filename,
        "status": sf.ingest_status,
        "pages": sf.page_count,
        "page_lines_json": str(store.root / case_slug / "01_ingest" / sf.id / "page_lines.json"),
    }
    if rendered_pngs:
        item["rendered_pngs"] = rendered_pngs
    if sf.ingest_error:
        item["error"] = sf.ingest_error
    return item


def _resolve_ingest_extractor(args: argparse.Namespace) -> tuple[bool, str | None]:
    """MED-05: Default ingest/unlock to safe ingest-only unless an extractor provider is explicitly requested."""
    if args.ingest_only:
        return False, None
    if args.provider:
        return True, args.provider
    env_provider = (os.environ.get("CODA_AI_PROVIDER") or os.environ.get("CODA_EXTRACTOR_BACKEND") or "").strip().lower()
    if env_provider in ("ollama", "openai"):
        return True, env_provider
    return False, None


def _cmd_ingest(store: FileCaseStore, args: argparse.Namespace) -> int:
    case = store.get_case(args.case_slug)
    paths = [Path(raw_path) for raw_path in args.files]
    missing = [str(p) for p in paths if not p.is_file()]
    if missing:
        print(f"Error: file(s) not found: {', '.join(missing)}", file=sys.stderr)
        return 1
    run_extractor, chosen_provider = _resolve_ingest_extractor(args)
    ingested: list[dict[str, Any]] = []
    has_failure = False
    for p in paths:
        try:
            sf = store.ingest_bytes(
                case.slug,
                p.name,
                p.read_bytes(),
                run_extractor=run_extractor,
                extractor_backend=chosen_provider,
                render_all_pages=args.render,
            )
            item = _format_ingest_item(store, case.slug, sf)
            if sf.ingest_status == "FAILED":
                has_failure = True
            ingested.append(item)
        except ValueError as exc:
            msg = str(exc)
            if "skipped duplicate" in msg:
                ingested.append({"filename": p.name, "status": "SKIPPED_DUPLICATE", "error": msg})
            else:
                has_failure = True
                ingested.append({"filename": p.name, "status": "ERROR", "error": msg})
    print(json.dumps(ingested, indent=2))
    return 1 if has_failure else 0


def _cmd_import_facts(store: FileCaseStore, args: argparse.Namespace) -> int:
    raw_text = sys.stdin.read() if args.json_file == "-" else Path(args.json_file).read_text(encoding="utf-8")
    payload = json.loads(raw_text)
    if not isinstance(payload, dict):
        print("Input must be a JSON object matching the import-facts schema.", file=sys.stderr)
        return 2
    doc, facts, run = store.import_agent_facts(args.case_slug, args.file_id, payload)
    print(
        json.dumps(
            {
                "doc_id": doc.id,
                "doc_type": doc.doc_type,
                "facts_imported": len(facts),
                "check_run_id": run.id,
                "flags": doc.dossier_card.get("solicitor_flags", []),
            },
            indent=2,
        )
    )
    return 0


def _cmd_audit(store: FileCaseStore, args: argparse.Namespace) -> int:
    if args.category and args.category not in FINANCIAL_CATEGORY_VALUES:
        print(f"Invalid --category. Choose from: {sorted(FINANCIAL_CATEGORY_VALUES)}", file=sys.stderr)
        return 2
    thresh_override = Decimal(args.threshold) if args.threshold is not None else None
    is_what_if = bool(args.category or thresh_override is not None)
    run = store.run_audit(
        args.case_slug,
        category_override=args.category,
        threshold_override=thresh_override,
        persist=not is_what_if,
    )
    if args.json:
        print(json.dumps(run.result_payload, indent=2))
    else:
        if is_what_if:
            eff_cat = run.input_snapshot.get("financial_category", "")
            print(f"[WHAT-IF SIMULATION — case.json unchanged | category={eff_cat}]")
        _print_findings_table(run.result_payload)
    return 0


def _cmd_ask(store: FileCaseStore, args: argparse.Namespace) -> int:
    res = store.investigate_case(args.case_slug, args.question, backend=args.provider)
    if args.json:
        print(json.dumps(res.model_dump(mode="json"), indent=2))
        return 0
    print(f"Summary ({res.backend_used}, {res.docs_searched} doc(s)): {sanitize_text(res.summary, 1000)}")
    for w in res.solicitor_warnings:
        print(f"  [WARNING] {sanitize_text(w, 600)}")
    for c in res.citations:
        tag = "VERIFIED" if c.verified else "UNVERIFIED"
        print(f"  [{tag}] {sanitize_text(c.doc_title, 160)} (p.{c.page_num} {sanitize_text(c.line_id, 32)}): \"{sanitize_text(c.quote, 600)}\"")
    return 0


def _warn_skipped_non_ready_files(store: FileCaseStore, case_slug: str) -> None:
    skipped = [sf for sf in store.list_source_files(case_slug) if sf.ingest_status != "READY"]
    if skipped:
        summary = ", ".join(f"{sf.original_filename} ({sf.id}: {sf.ingest_status})" for sf in skipped)
        print(
            f"Warning: {len(skipped)} non-READY file(s) omitted from UKVI bundle: {summary}",
            file=sys.stderr,
        )


def _cmd_bundle(store: FileCaseStore, args: argparse.Namespace) -> int:
    case = store.get_case(args.case_slug)
    max_mb = float(args.max_mb)
    if not (0.0 < max_mb < 10240.0):
        raise ValueError("--max-mb must be a finite positive number (e.g. 4.5).")
    max_bytes = int(max_mb * 1024 * 1024)
    _warn_skipped_non_ready_files(store, case.slug)
    filename, _, data, parts = store.build_ukvi_bundle_bytes(case.slug, max_part_bytes=max_bytes)
    out_dir = Path(args.out) if args.out else (store.root / case.slug / "04_exports")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / filename
    out_path.write_bytes(data)
    print(f"Wrote {out_path} ({len(data) / (1024 * 1024):.2f} MB, {parts} volume(s))")
    return 0


def _cmd_export(store: FileCaseStore, args: argparse.Namespace) -> int:
    case = store.get_case(args.case_slug)
    out_dir = Path(args.out) if args.out else (store.root / case.slug / "04_exports")
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = safe_filename_slug(case.case_ref)
    _warn_skipped_non_ready_files(store, case.slug)

    written: list[str] = []
    chase = store.build_client_chase_text(case.slug)
    if chase:
        p = out_dir / f"{slug}_client_chase.txt"
        p.write_text(chase, encoding="utf-8")
        written.append(str(p))

    docx_path = out_dir / f"{slug}_cover_letter_skeleton.docx"
    docx_path.write_bytes(store.build_cover_letter_docx_bytes(case.slug))
    written.append(str(docx_path))

    # HIGH-08: Neutral redacted zip filename so case_ref/client surname never leaks via filename
    audit_path = out_dir / "redacted_audit_pack.zip"
    audit_path.write_bytes(store.build_redacted_audit_zip_bytes(case.slug))
    written.append(str(audit_path))

    bname, _, bdata, _ = store.build_ukvi_bundle_bytes(case.slug)
    bpath = out_dir / bname
    bpath.write_bytes(bdata)
    written.append(str(bpath))

    print("Exported local artifacts:")
    for item in written:
        print(f"  - {item}")
    return 0


def _cmd_unlock(store: FileCaseStore, args: argparse.Namespace) -> int:
    case = store.get_case(args.case_slug)
    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass("PDF password (RAM only, never saved): ")
    run_extractor, chosen_provider = _resolve_ingest_extractor(args)
    sf = store.unlock_password_pdf(
        case.slug,
        args.file_id,
        password,
        run_extractor=run_extractor,
        extractor_backend=chosen_provider,
        render_all_pages=args.render,
    )
    print(json.dumps(_format_ingest_item(store, case.slug, sf), indent=2))
    return 1 if sf.ingest_status == "FAILED" else 0


def _cmd_remove_file(store: FileCaseStore, args: argparse.Namespace) -> int:
    sf = store.remove_source_file(args.case_slug, args.file_id)
    print(f"Removed file '{sf.id}' ({sf.original_filename}) from '{args.case_slug}'.")
    return 0


def _cmd_delete(store: FileCaseStore, args: argparse.Namespace) -> int:
    case = store.get_case(args.case_slug)
    # LOW-01 / RT-LOW-04: Require interactive confirmation on TTY OR explicit --yes on non-TTY pipes
    if not args.yes:
        if not sys.stdin.isatty():
            print(
                f"Refusing to delete local case '{case.slug}' non-interactively without --yes.",
                file=sys.stderr,
            )
            return 2
        answer = input(f"Permanently delete local case '{case.slug}' and all files? [y/N]: ").strip().lower()
        if answer not in ("y", "yes"):
            print("Aborted.")
            return 1
    store.delete_case(case.slug)
    print(f"Deleted local case folder '{case.slug}'.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coda",
        description="Coda UKVI — Local-First, Agent-Native UK Appendix FM-SE Evidence Auditor & <5 MB VFS Bundler",
    )
    parser.add_argument("--cases-root", default=None, help="Override local cases root (default .local_storage/cases)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Generate synthetic UK fixtures & load an instant demo case")
    sub.add_parser("list", help="List all local cases")

    cat_help = "Appendix FM category (" + " | ".join(sorted(FINANCIAL_CATEGORY_VALUES)) + ")"
    app_help = "Entry Clearance | FLR(M) | ILR | SET(M)"

    p_init = sub.add_parser("init", help="Create a new local case folder")
    p_init.add_argument("case_ref", help="Case reference (e.g. FM-2026-001)")
    p_init.add_argument("--client", default="", help="Client / matter label")
    p_init.add_argument("--app-type", default="FLR(M)", help=app_help)
    p_init.add_argument("--category", default="cat_a_salaried", help=cat_help)
    p_init.add_argument("--target-date", default=date.today().isoformat(), help="Target application date (YYYY-MM-DD)")
    p_init.add_argument("--threshold", default=str(STANDARD_MIR), help=f"MIR threshold in GBP (default {STANDARD_MIR})")
    p_init.add_argument("--threshold-reason", default="", help=f"Reason if overriding GBP {STANDARD_MIR}")
    p_init.add_argument("--oanda", default=None, help="OANDA spot rate -> GBP (para 1(f) & Appendix Finance FIN 1.1)")

    p_upd = sub.add_parser("update", help="Update case parameters in case.json and recalculate Stage 03 audit")
    p_upd.add_argument("case_slug", help="Case folder slug")
    p_upd.add_argument("--app-type", default=None, help=app_help)
    p_upd.add_argument("--category", default=None, help=cat_help)
    p_upd.add_argument("--target-date", default=None, help="Target application date (YYYY-MM-DD)")
    p_upd.add_argument("--threshold", default=None, help="MIR threshold in GBP (e.g. 18600.00)")
    p_upd.add_argument("--threshold-reason", default=None, help="Reason for MIR threshold override")
    p_upd.add_argument("--oanda", default=None, help="OANDA spot rate -> GBP (pass empty string '' to clear)")

    p_files = sub.add_parser("files", help="List ingested files, file IDs, and ingest status for a case")
    p_files.add_argument("case_slug", help="Case folder slug")
    p_files.add_argument("--json", action="store_true", help="Print raw JSON file list")

    p_ing = sub.add_parser("ingest", help="Scrub, extract lines & render scan/image PNGs from PDFs/images")
    p_ing.add_argument("case_slug", help="Case folder slug")
    p_ing.add_argument("files", nargs="+", help="Paths to PDF, JPEG, or PNG files")
    p_ing.add_argument("--ingest-only", action="store_true", help="Only extract page_lines.json & scan/image PNGs (for coding-agent extraction)")
    p_ing.add_argument("--render", action="store_true", help="Force-render PNGs for every page (even pure text PDFs)")
    p_ing.add_argument("--provider", default=None, choices=EXTRACT_PROVIDER_CHOICES, help="Optional automated AI extractor (ollama|openai)")

    p_imp = sub.add_parser("import-facts", help="Import coding-agent JSON facts with quotes.py, continuity.py & PNG crops")
    p_imp.add_argument("case_slug", help="Case folder slug")
    p_imp.add_argument("file_id", help="Ingested source file ID (e.g. f_1234567890ab)")
    p_imp.add_argument("json_file", help="Path to JSON payload (or '-' for stdin)")

    p_aud = sub.add_parser("audit", help="Run deterministic Appendix FM-SE v2026_12 verification")
    p_aud.add_argument("case_slug", help="Case folder slug")
    p_aud.add_argument("--category", default=None, help=f"Non-destructive what-if override: {cat_help}")
    p_aud.add_argument("--threshold", default=None, help="Non-destructive what-if MIR threshold override in GBP (e.g. 18600.00)")
    p_aud.add_argument("--json", action="store_true", help="Print raw JSON result")

    p_ask = sub.add_parser("ask", help="Run quote-cited case document Q&A")
    p_ask.add_argument("case_slug", help="Case folder slug")
    p_ask.add_argument("question", help="Factual question across uploaded documents")
    p_ask.add_argument("--provider", default=None, choices=QA_PROVIDER_CHOICES, help="Override Q&A backend (offline|ollama|openai)")
    p_ask.add_argument("--json", action="store_true", help="Print raw JSON result")

    p_bun = sub.add_parser("bundle", help="Build bookmarked <5 MB VFS / UKVCAS PDF bundle")
    p_bun.add_argument("case_slug", help="Case folder slug")
    p_bun.add_argument("--max-mb", default="4.5", help="Max MB per volume (default 4.5 for VFS 5 MB cap)")
    p_bun.add_argument("--out", default=None, help="Output directory (default <case>/04_exports/)")

    p_exp = sub.add_parser("export", help="Export Client Chase, Cover Letter .docx, Audit .zip & <5 MB Bundle")
    p_exp.add_argument("case_slug", help="Case folder slug")
    p_exp.add_argument("--out", default=None, help="Output directory (default <case>/04_exports/)")

    p_unl = sub.add_parser("unlock", help="Unlock a password-protected PDF strictly in RAM (never writes password)")
    p_unl.add_argument("case_slug", help="Case folder slug")
    p_unl.add_argument("file_id", help="Source file ID in PASSWORD_REQUIRED state")
    p_unl.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read PDF password from stdin (1 line) instead of interactive prompt; never passed on argv",
    )
    p_unl.add_argument("--ingest-only", action="store_true", help="Only extract lines & scan/image PNGs after unlock")
    p_unl.add_argument("--render", action="store_true", help="Force-render PNGs for every page after unlock")
    p_unl.add_argument("--provider", default=None, choices=EXTRACT_PROVIDER_CHOICES, help="Optional automated AI extractor (ollama|openai)")

    p_rmf = sub.add_parser("remove-file", help="Remove a single ingested/failed/pending source file from a case")
    p_rmf.add_argument("case_slug", help="Case folder slug")
    p_rmf.add_argument("file_id", help="Source file ID to remove (e.g. f_1234567890ab)")

    p_del = sub.add_parser("delete", help="Permanently delete a local case folder and all its files")
    p_del.add_argument("case_slug", help="Case folder slug")
    p_del.add_argument("-y", "--yes", action="store_true", help="Skip interactive confirmation prompt")

    return parser


def main(argv: list[str] | None = None) -> int:
    # RT-LOW-04: Check working directory `.env` first (wheel installs), then source repo `.env`
    cwd_env = Path.cwd() / ".env"
    _load_dotenv(cwd_env)
    repo_env = REPO_ROOT / ".env"
    if repo_env.resolve() != cwd_env.resolve():
        _load_dotenv(repo_env)
    parser = build_parser()
    args = parser.parse_args(argv)
    store = FileCaseStore(Path(args.cases_root) if args.cases_root else None)

    handlers = {
        "demo": _cmd_demo,
        "list": _cmd_list,
        "init": _cmd_init,
        "update": _cmd_update,
        "files": _cmd_files,
        "ingest": _cmd_ingest,
        "unlock": _cmd_unlock,
        "remove-file": _cmd_remove_file,
        "import-facts": _cmd_import_facts,
        "audit": _cmd_audit,
        "ask": _cmd_ask,
        "bundle": _cmd_bundle,
        "export": _cmd_export,
        "delete": _cmd_delete,
    }
    try:
        return handlers[args.command](store, args)
    except (
        CaseNotFoundError,
        ValueError,
        TypeError,
        InvalidOperation,
        OverflowError,
        EOFError,
        OSError,
        json.JSONDecodeError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Cancelled.", file=sys.stderr)
        return 130
    except Exception as exc:
        if os.environ.get("CODA_DEBUG") == "1":
            raise
        print(f"Error ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
