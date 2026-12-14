---
title: Coda UKVI Live Project Status
status: active
milestone: Public MIT Open-Source Release Candidate (Root-Cause & Red-Team Hardened)
last_updated: 2026-12-14
---

# Coda UKVI — Live Project Status

## Current Phase
- **Lean Pure-ICM, Zero-Server, Agent-Native `coda-ukvi` (MIT License):** Root-Cause & Adversarial Red-Team Hardened ✅
  - **Stage 03 Fact Trust Gate & Deterministic Grounding:** Every extracted fact carries explicit trust metadata (`schema_valid`, `needs_review`, `quote_verified`, `value_bound`, `continuity_ok`, `trust_flags`, `provenance`). Stage 03 never emits `DATA_VERIFIED` on unverified, value-unbound, continuity-failed, or image-only scan inputs. Bank continuity grounds opening/closing balances and transactions against `page_lines.json`, handles reverse-chronological layouts by `tx_date`, flags cherry-picked rows, auto-derives page footers, and chains consecutive statements (`BANK_STATEMENT_CHAIN_CONTINUITY`).
  - **Live Verbatim GOV.UK Statutory Alignment (`v2026_12`):** Verified directly against live GOV.UK API (`Appendix FM`, `Appendix FM-SE`, `Appendix Finance`) and Home Office MIR Guidance v13.0. Covers Entry Clearance sponsor-only earner enforcement (`E-ECP.3.2(a)` & `FM-SE para 1(c)`), para 2(c) earner-to-bank-account matching, Cat A salaried (monthly) & non-salaried (non-UK/non-GBP and weekly/4-weekly routed to `OUT_OF_SCOPE_MANUAL`), Cat B multi-employer Part 1/2 (`para 13(b)(i)`, `15(a)–(b)`, `18(f)`, Part 2 no Cat D bridge `15(b)(iv)`), Cat D cash savings + OANDA FX (`para 11/11A`, `1(f) & FIN 1.1–1.3`, `E-LTRP.3.2(g)` 18+ child savings on FLR(M)/ILR/SET(M)), 28-day freshness (`para 1(l)`), bank & payslip auth (`para 1(a)(v)` / `1(bb)`), advisory FLR(M)/ILR/SET(M) cohabitation, and editable thresholds with `THRESHOLD_OVERRIDE_NOTICE`.
  - **PDF Sandbox, Privacy & Packaging Hardening:** Fill & Sign stamps + `/NeedAppearances true` AcroForm values flattened via `generate_appearance_streams()` + `flatten_annotations("all")`, lossless embedded JPEG EXIF/GPS stripping preserving `/DecodeParms`, stacked flate-bomb guard, 16-bit PNG scaling, oversized scan downscaling, safe ingest-only defaults (`./coda ingest` / `./coda unlock`), `./coda remove-file`, TTY/`--yes` `delete` guard, upgraded `redact_uk_pii()` + PII-safe `redacted_audit_pack.zip`, and self-contained wheel packaging (`app/paths.py` bundling `factory/` & `sandbox_cli.py`).

## Verified Passing Checks
- `python3 -I _tools/index.py project/sessions`: **6 sessions indexed** ✅
- `python3 -I _tools/links.py`: **30 files, 54 links checked, 0 broken** ✅
- `uv run ruff check .`: **All checks passed** ✅
- `uv run pytest -v`: **55/55 tests passing (0 warnings)** ✅
- `uv lock --check`: **66 commercial-safe packages (zero AGPL)** ✅
- `uv build --wheel` + isolated venv smoke test: **Passes cleanly outside git checkout** ✅

## Next Up / Deferred v1.1 Scope
1. Ready to push clean single-commit MIT history and flip `SaiStyles/coda-ukvi` public on GitHub.
2. **Deferred v1.1 enhancements:** Multi-savings-account aggregation (`savings_accounts: list[...]`) and 4-weekly/weekly Category A pay frequency.
