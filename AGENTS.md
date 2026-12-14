# Coda UKVI — Agent-Native UK Appendix FM-SE Evidence Auditor

Pure-Python, local-first ICM (Interpretable Context Methodology) toolkit & CLI (`./coda`) with deterministic Appendix FM-SE verification, zero-AGPL PDF cleaning & `<5 MB` VFS bundling, on-demand zoomed PNG proof crops, and quote-verified Case Q&A. **Zero web server. Zero Django. Zero Postgres. Zero SQLite. Zero Docker.**

## Read First (max 2 hops — never slurp the whole repo)
- **Live status & next steps:** [project/status.md](project/status.md)
- **Permanent decisions & verified facts:** [project/decisions.md](project/decisions.md)
- **Change-impact map (read BEFORE touching risky boundaries):** [map/effects.md](map/effects.md)
- **Runtime ICM Factory (UKVI rules, templates, `<8k` packs):** [factory/CONTEXT.md](factory/CONTEXT.md)
- **Appendix FM route pack:** [factory/routes/appendix-fm/CONTEXT.md](factory/routes/appendix-fm/CONTEXT.md)
- Code layout: `app/cases/store.py` (pure file-and-folder case store), `app/cli.py` (`./coda` CLI), `app/rules/uk/appendix_fm/v2026_12.py` (immutable deterministic math), `app/pipeline/` (`context_assembler.py`, `extractors.py`, `investigator.py`, `renderers.py`, `verifiers/`), `services/pdf-sandbox/sandbox_cli.py`, `fixtures/`.

## Agent-Native Case Workflow (Zero Extra API Keys)
When a user asks you to audit local UK spouse/partner visa PDFs inside this workspace:
1. **Create & ingest (PDF scrub + `[p1:L001]` lines + auto-PNGs for scans & embedded-image pages):**
   - `./coda init <case_ref> --app-type "FLR(M)" --category <cat> --target-date YYYY-MM-DD` (app types: `Entry Clearance`, `FLR(M)`, `ILR`, `SET(M)`; categories: `cat_a_salaried`, `cat_a_non_salaried`, `cat_b_employment`, `cat_d_cash_savings`, `cat_a_plus_d`, `cat_a_non_salaried_plus_d`, `cat_b_plus_d`, `cat_f_self_employment`, `cat_g_company_director`, `adequate_maintenance`)
   - `./coda ingest <case_slug> <files...>` (safe ingest-only by default; auto-renders `pages/page_NNNN.png` for scans and pages with `>=15%` embedded raster images and reports `rendered_pngs` in JSON; pass `--render` to force-render all pages; use `./coda files <case_slug>` or `./coda remove-file <case_slug> <file_id>` to manage files)
2. **Read & extract using live `factory/` packs (strictly `<8k` tokens per window):**
   - Read `.local_storage/cases/<case_slug>/01_ingest/<file_id>/page_lines.json` (or inspect `pages/page_NNNN.png` for scans/embedded images).
   - Follow [02_extract/CONTEXT.md](factory/routes/appendix-fm/stages/02_extract/CONTEXT.md) (exact `import-facts` JSON contract), [classify.md](factory/routes/appendix-fm/stages/02_extract/classify.md), and the matching specialist `.md` pack in `factory/routes/appendix-fm/stages/02_extract/`.
   - Submit extracted JSON through `./coda import-facts <case_slug> <file_id> -` — Python deterministically enforces Pydantic validation, `doc_type`↔`fact_type` allowlists, `quotes.py` verbatim & payload-value verification, `continuity.py` bank balance & Cat D minimum verification, the **Stage 03 Fact Trust Gate** (never emitting `DATA_VERIFIED` on unverified/image-only inputs), and on-demand zoomed PNG proof strip cropping!
3. **NEVER compute Appendix FM-SE statutory math in prose:**
   - Always run `./coda audit <case_slug>` so [v2026_12.py](app/rules/uk/appendix_fm/v2026_12.py) computes exact penny-floored math and GOV.UK citations. Use non-destructive `./coda audit <case_slug> --category <cat> --threshold <amt>` for what-if simulations, or `./coda update <case_slug> --category <cat> --threshold <amt> --oanda <rate>` to persist changes to `case.json`.
4. **Bundle, export, or unlock password-protected PDFs:**
   - `./coda unlock <case_slug> <file_id> --ingest-only` (RAM-only PDF unlock via interactive prompt or `--password-stdin` — password never hits disk or argv)
   - `./coda bundle <case_slug> --max-mb 4.5` (VFS `<5 MB` / TLScontact UKVCAS `6 MB` bookmarked split PDF)
   - `./coda export <case_slug>` (Client Chase `.txt`, Cover Letter `.docx`, Redacted Audit `.zip`, `<5 MB` Bundle)
   - Inspect zoomed PNG proof crops directly in `.local_storage/cases/<case_slug>/02_extract/<file_id>/crops/*.png`

## Core Invariants
1. **Mechanical checks, not legal verdicts.** Rule engine outputs strictly mechanical statuses (`DATA_VERIFIED`, `DISCREPANCY`, `NEEDS_REVIEW`, `OUT_OF_SCOPE_MANUAL`) with formulas, GOV.UK citations, editable thresholds, and raw PNG proof crops.
2. **Deterministic verification on every extraction & quote.** Never trust unverified LLM numbers or arithmetic; every quote goes through `quotes.py` (preserving signs/currencies/decimals & negations) and bank math goes through `continuity.py`.
3. **Zero real personal PII in Git.** All working case folders live strictly in `.gitignored` `.local_storage/cases/`. Only synthetic fixtures belong in `fixtures/`.
4. **One home per fact.** Thresholds and GOV.UK citations live solely in `factory/routes/*/rules/*.yaml`.
5. **Commercial-safe licenses only (MIT repo).** Zero AGPL-3.0 dependencies. Use `pypdfium2`, `pdfplumber` (`pdfminer.six >= 20251107`), `pikepdf`, `python-docx`, `pillow`.

## End-of-Task Sync Rule (Do NOT Skip)
A task that edits code, rules, schemas, or fixtures is **NOT done** until you:
1. Update [project/status.md](project/status.md) with what changed and what comes next.
2. If you made or changed a major decision, add a row to [project/decisions.md](project/decisions.md); if you touched a boundary, update [map/effects.md](map/effects.md); if you added a session note, regenerate the index with `python3 -I _tools/index.py project/sessions`.
3. Run `python3 -I _tools/links.py` (must exit 0 with 0 broken links) alongside `uv run ruff check . && uv run pytest`.
