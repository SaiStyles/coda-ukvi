# UK Appendix FM Partner/Spouse Route Pack (Entry Clearance, FLR(M) & ILR / SET(M))

One job: audit evidentiary completeness, financial consistency, freshness, and cohabitation documentation for UK Appendix FM Partner/Spouse applications.

## Supported Categories & Scope
- **Category A Salaried (`cat_a_salaried`):** Sponsor/applicant salaried with current employer `>= 6 months` (`para 2(b)`, `para 13(a)(i)` — lowest monthly gross × 12).
- **Category A Non-Salaried (`cat_a_non_salaried`):** Hourly/variable employment `>= 6 months` (`para 13(a)(i)`, `18(d)`, `18(e)` — `(sum_6m_gross / 6) × 12`).
- **Category B Multi-Employer (`cat_b_employment` / `cat_b_plus_d`):** Part 1 current annualised level (`para 13(b)(i)`, `15(a)` — salaried at application date or `para 18(f)` non-salaried average over months held up to 6m, optionally bridged by Cat D savings) AND Part 2 historic 12-month actual gross across all employers in `(target - 12m, target]` (`para 15(b)(i)`, where Cat D cash savings CANNOT bridge Part 2 under `para 15(b)(iv)`).
- **Category D Cash Savings (`cat_d_cash_savings` / `cat_a_plus_d` / `cat_a_non_salaried_plus_d` / `cat_b_plus_d`):** Eligible immediately accessible savings held continuously `>= 6 months` (`para 11`, `para 11A`, `para 1(f) & Appendix Finance FIN 1.1–1.3` OANDA FX).
- **FLR(M) & ILR/SET(M) Cohabitation (`E-LTRP.1.10 / E-ILRP.1.3(1A)`):** 24-month evenly spaced address proof across `>= 3` independent sources (6 joint or 12 paired individual items, per-party spacing `<= 5` months).
- **Out-of-Scope Triage Gate:** Category F/G (self-employment / limited company accounts), Adequate Maintenance, and unknown categories are marked `OUT_OF_SCOPE_MANUAL` for automated financial math while still classified, searched, and bundled.

## Authoritative Factory Files
- Rules & GOV.UK citations (SOLE source of truth): [rules/fm_se_v2026_12.yaml](rules/fm_se_v2026_12.yaml)
- Refusal-trap reference notes: [rules/guidance.yaml](rules/guidance.yaml)
- Non-verdict disclaimers: [../../_shared/disclaimers.yaml](../../_shared/disclaimers.yaml)
- Render templates: [templates/chase_checklist.md](templates/chase_checklist.md), [templates/cover_letter_spec.yaml](templates/cover_letter_spec.yaml)

## Pipeline Stages
1. [stages/01_ingest/CONTEXT.md](stages/01_ingest/CONTEXT.md) — magic-byte check, RAM-only PDF unlock, zero-AGPL `pikepdf` clean, `pdfplumber` `[p1:L001]` line coordinates, and lazy `pypdfium2` PNG rendering.
2. [stages/02_extract/CONTEXT.md](stages/02_extract/CONTEXT.md) — scoped `<8k`-token extraction (coding-agent `./coda import-facts`, Local Ollama, or BYOK OpenAI) with `source_line_ids` + on-demand zoomed PNG proof crops.
3. [stages/03_audit/CONTEXT.md](stages/03_audit/CONTEXT.md) — 100% deterministic FM-SE rules (`v2026_12.py`), bank math continuity, `quotes.py` verification, and strict ICM `check.md`.
4. [stages/04_render/CONTEXT.md](stages/04_render/CONTEXT.md) — `< 5 MB` cleaned VFS/UKVCAS PDF bundle, `.docx` cover letter skeleton, plain-text Chase Checklist, and PII-redacted Audit `.zip`.
