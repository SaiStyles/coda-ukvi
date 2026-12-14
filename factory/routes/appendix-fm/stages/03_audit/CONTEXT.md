# 03_audit — 100% Deterministic Appendix FM-SE Verification

One job: execute immutable version-pinned Python checks over active `02_extract/<file_id>/facts.json` records and persist auditable mechanical findings with GOV.UK citations and rendered formulas to `03_audit/latest_run.json` and `03_audit/check.md`.

## Inputs
- Working (this run): `.local_storage/cases/<case_slug>/02_extract/` + `case.json`
- Reference (every run): `../../rules/fm_se_v2026_12.yaml`
- Reference (every run): `../../../../_shared/disclaimers.yaml`

Do NOT load: any LLM model. Stage `03_audit` is 100% deterministic Python (`decimal.Decimal`) and executes synchronously (`<20ms`) on every import or audit run.

## Process
1. Run Out-of-Scope Triage Gate first (supported allowlist: `cat_a_salaried`, `cat_a_non_salaried`, `cat_b_employment`, `cat_d_cash_savings`, `cat_a_plus_d`, `cat_a_non_salaried_plus_d`, `cat_b_plus_d`): route Cat F/G, Adequate Maintenance, hourly/variable payslips under a salaried category, non-UK/non-GBP employment (`para 13(c)/(d)`), weekly/4-weekly Cat A payslips, or unknown categories to `OUT_OF_SCOPE_TRIAGE` (`OUT_OF_SCOPE_MANUAL`) while still running universal checks.
2. Enforce the **Fact Trust Gate**: quarantine schema-invalid facts (`MALFORMED_FACT_REVIEW`) before calculation, verify cross-statement account chains (`BANK_STATEMENT_CHAIN_CONTINUITY`), and downgrade any `DATA_VERIFIED` finding consuming an unverified/image-only/low-confidence fact to `NEEDS_REVIEW` so `03_audit/check.md` never prints `pass` on unverified figures.
3. Execute pinned `app/rules/uk/appendix_fm/v2026_12.py` checks (`para 1(l)` 28-day freshness, `para 1(a)(iii)/(v)` bank auth & holder check, `para 2(b) & 1(bb)(ii)` employer letter, `E-ECP.3.2(a)` Entry Clearance earner exclusion, `para 13(a)(i)` / `18(d)-(e)` Cat A, `para 13(b)(i)`, `15(a)-(b)` & `18(f)` Cat B Part 1 + Part 2 with Part 2 non-bridgeable under `para 15(b)(iv)`, `para 11/11A` & `para 1(f)/FIN 1.1` Cat D savings with transaction-verified floor + OANDA FX, custom threshold override notice, and advisory `E-LTRP.1.10` FLR(M) cohabitation spacing).
4. Persist canonical `input_snapshot` and `result_payload` in `03_audit/latest_run.json` and write strict ICM `03_audit/check.md` (unless invoked as a non-destructive what-if simulation via `./coda audit <slug> --category <cat> --threshold <amt>`, which leaves `case.json` and `03_audit/` untouched).

## Outputs
- `.local_storage/cases/<case_slug>/03_audit/latest_run.json` (canonical machine snapshot)
- `.local_storage/cases/<case_slug>/03_audit/check.md` (plain ICM stage check: line 1 is `pass` or `fail: <why>`, followed by mechanical findings & GOV.UK citations)

## Check
Deterministic script writes `03_audit/check.md` (`pass` when all findings are `DATA_VERIFIED`, otherwise `fail: <N> check(s) require attention`). Inspect zoomed PNG crops in `02_extract/<file_id>/crops/` for every flagged item before proceeding to `04_render`.
