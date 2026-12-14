# Payslip Extraction Pack (`payslip.md`)

Extract a UK payslip strictly from numbered lines (`[pN:LNNN]`) for Appendix FM-SE Category A & Category B (`para 1(bb)`, `para 2(a)`, `para 13(a)-(b)`, `para 15(b)`).

Emit `doc_type: "payslip"` and facts with exact `fact_type: "payslip"` and `payload` keys:
- `employer_name` (optional text): Exact employer name shown on the payslip header (distinguishes multiple employers under Category B).
- `period` (**required**, `YYYY-MM`): Pay period month.
- `pay_date` (**required**, ISO `YYYY-MM-DD`): Payment date (flag `DD/MM` vs `MM/DD` ambiguity in `solicitor_flags`).
- `gross` (**required**, plain GBP decimal e.g. `"3250.00"`, no `£` sign): Period gross pay — NEVER confuse with Year-to-Date (YTD) gross on Sage/Xero/BrightPay layouts.
- `net` (**required**, plain GBP decimal): Period net take-home pay to reconcile against bank deposits.
- `is_hourly_or_variable` (optional boolean, default `false`): `true` if hourly rate / variable shift hours appear without fixed salary.
- `earner` (optional enum: `"partner"`, `"applicant"`, `"unknown"`, default `"unknown"`): Whose employment income this payslip belongs to (critical for Entry Clearance where applicant income cannot count under `E-ECP.3.2(a)`).
- `employment_country` (optional text, default `"UK"`): Country where employment is performed.
- `currency_code` (optional 3-letter ISO, default `"GBP"`): Currency printed on the payslip (non-GBP routes to manual FX triage).
- `payslip_format` (optional enum: `"formal"`, `"electronic_authenticated"`, `"electronic_unauthenticated"`, `"unknown"`, default `"unknown"`): Flag unauthenticated electronic payslips under `para 1(bb)`.

Mandatory citations:
- Attach `source_line_ids` and exact `verbatim_quote` (checked by `quotes.py`) for gross/net pay and pay date.
- Populate `dossier_card` (`summary`, `key_dates`, `verified_quotes`, `solicitor_flags`). Flag informal/electronic payslips lacking formal employer branding or a signed senior-official authenticity letter (`para 1(bb)`).
- Do NOT compute annual salary or issue any eligibility verdict.
