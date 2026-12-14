---
title: Root-Cause Hardening Pass & Adversarial Red-Team Verification
date: 2026-12-14
status: completed
---

# Session 009 — Root-Cause Hardening Pass & Adversarial Red-Team Verification

## Summary
Completed a full 7-root-cause security, statutory accuracy, PDF safety, and packaging hardening pass following a comprehensive external pre-release audit, followed by an independent adversarial red-team round that exercised every boundary and drove a second surgical hardening pass.

## Root Causes Closed
1. **Stage 03 Fact Trust Gate & Payload Grounding (`app/cases/store.py`, `app/pipeline/verifiers/quotes.py`, `app/pipeline/verifiers/continuity.py`):**
   - Added explicit trust metadata (`schema_valid`, `needs_review`, `quote_verified`, `value_bound`, `continuity_ok`, `trust_flags`, `provenance`) on every `ExtractedFactRecord` and enforced a Stage 03 Trust Gate in `run_audit()` so `DATA_VERIFIED` is never emitted when any consumed fact failed verification or came from an image-only scan.
   - Quarantined schema-invalid, phantom-page, and `doc_type`-incompatible facts (`supporting_doc` cannot inject financial facts; unknown `doc_type` fails closed).
   - Tightened payload-to-quote binding: multiset decimal counts (preventing duplicate single-number binding), YTD/cumulative line exclusion on payslips, primary amount binding to `verbatim_quote`, `period` and `holding_start_date` grounding, and strict cited-line scoping (no whole-page date fallback on payslips/letters; manual `bbox_norm` without `source_line_ids` flagged on digital pages).
   - Grounded imported `opening_balance`, `closing_balance`, and `transactions` against `page_lines.json` (`verify_statement_grounding`), enforced date-ordered chronological continuity so reverse-chronological statements cannot hide Category D dips, flagged cherry-picked transaction lists, auto-derived page footers, and added cross-statement chaining (`BANK_STATEMENT_CHAIN_CONTINUITY`).
2. **Statutory UK Appendix FM-SE Rule Engine (`app/rules/uk/appendix_fm/v2026_12.py`, `factory/routes/appendix-fm/rules/fm_se_v2026_12.yaml`):**
   - Enforced Entry Clearance `earner` rules across Cat A and Cat B (`applicant` -> `DISCREPANCY`, `unknown` -> `NEEDS_REVIEW`, citing `E-ECP.3.2(a)` & `FM-SE para 1(c)`).
   - Enforced para 2(c) earner-to-bank-account holder checks (`BANK_STATEMENT_AUTH_1AV` & `CAT_A_PAYSLIP_BANK_MATCH`), `electronic_unauthenticated` payslip rejection (`para 1(bb)`), and `para 1(bb)(ii)` headed paper citations.
   - Normalized company suffixes (`Ltd`/`Limited`/`PLC`/`LLP`/`Inc`), routed non-UK/non-GBP employment and weekly/fortnightly/4-weekly Category A cadence to `OUT_OF_SCOPE_MANUAL`, anchored Cat A 6-month windows to `target_app_date` with `pay_date`-vs-`period` & mixed-employer checks, fixed Cat B Part 1 `0.98` tolerance + `cat_b_plus_d` savings-floor reconciliation, included `relied_payslips` in `CAT_A_EMPLOYER_LETTER_2B` DAG hashes, allowed `dependent_child_18_plus` savings on FLR(M)/ILR/SET(M) (`E-LTRP.3.2(g)`), capped cohabitation at advisory `NEEDS_REVIEW` (skipped on ILR/SET(M) with 0 items), and added `THRESHOLD_OVERRIDE_NOTICE` (`NEEDS_REVIEW`) while preserving editable thresholds.
3. **Verifiers, PII Redaction & LLM Hardening (`quotes.py`, `extractors.py`, `investigator.py`, `context_assembler.py`):**
   - Closed `quotes.py` Unicode dash/minus, Unicode `Sc` & ISO currency (`-GBP`, `(GBP ...)`, `JPY`), spaced `-` (without stealing `-` from adjacent `-£` overdrawn columns), attached/parenthesized/multiline `DR`/`OD` sign bypasses, hyphenated/slashed UK month-name dates (`05-FEB-2025`), and yearless UK bank statement rows (`July 20th` / `28 Nov`) grounded against document header years.
   - Upgraded `redact_uk_pii()` and redacted audit zip exports (non-PII Trust Gate tags in `finding.summary`, neutral `redacted_audit_pack.zip` filename, raw filename & entity slug redaction, UK landlines/parens/3-3 mobiles, Luhn cards, MDY/DMY DOBs, `R`/`Z`-prefix BRPs, roll numbers, UK street addresses, ordinal-safe postcodes, and calendar-date-safe sort codes).
   - Fixed strict JSON decimal validation (`StrictBoundedDecimal`, `StrictConfidence` `[0, 1]`, overflow guard), looped XML fence stripping, forged `[pN:LNNN]` neutralization, fail-closed multi-window merging, line-length classifier trimming, remote plain-HTTP Ollama guard, and deterministic Q&A warning preservation + `±1` line citation binding.
4. **PDF Sandbox, CLI & Packaging (`services/pdf-sandbox/sandbox_cli.py`, `app/cli.py`, `app/paths.py`, `pyproject.toml`, `.github/workflows/ci.yml`):**
   - Added `pdf.generate_appearance_streams()` + `pdf.flatten_annotations("all")` so Fill & Sign stamps and `/NeedAppearances true` AcroForm `/V` values survive sanitization while `/AcroForm`, `/Annots`, and active scripts are stripped.
   - Added lossless embedded JPEG EXIF/GPS stripping across `/DCTDecode`, `[/DCTDecode]`, and `[/FlateDecode /DCTDecode]` while preserving `/DecodeParms`; hardened flate-bomb protection across filter arrays and stacked `[/FlateDecode /FlateDecode]` chains; fixed 16-bit grayscale PNG scaling, oversized scan auto-downscaling, and surrogate/C1 XML safety.
   - Defaulted `./coda ingest` and `./coda unlock` to safe ingest-only unless `--provider` or `CODA_AI_PROVIDER=ollama|openai` is set; retired `MockDeterministicExtractor` (~600 lines removed) and rewired `./coda demo` to dogfood the real `ingest` → `import-facts` → Trust Gate pipeline; added `./coda remove-file`, TTY/`--yes` confirmation on `delete`, CWD `.env` loading, wheel packaging (`app/paths.py` + bundled `factory/` & `sandbox_cli.py`, excluding `app/tests`), and hardened GitHub CI (`permissions: contents: read`, Python 3.12/3.13, `uv lock --check`, wheel install smoke test).

## Verification
- `uv run ruff check .`: All checks passed
- `uv run pytest -v`: 55/55 passed (0 warnings)
- `python3 -I _tools/links.py`: 0 broken links
- `uv lock --check`: 66 commercial-safe packages (zero AGPL)
