# Employer Letter Extraction Pack (`employer_letter.md`)

Extract UK employer confirmation letter facts strictly from numbered lines for Appendix FM-SE `para 2(b)` & `para 1(l)`.

Emit `doc_type: "employer_letter"` and facts with exact `fact_type: "employer_letter"` and `payload` keys:
- `employer_name` (**required** text): Exact employer name on letterhead.
- `letter_date` (**required** `YYYY-MM-DD`): Date printed on letter.
- `start_date` (**required** `YYYY-MM-DD`): Employment start date.
- `gross_annual_salary` (optional plain GBP decimal, or `null` if omitted — never guess!).
- `period_at_current_salary` (optional text, or `null` if omitted): Verbatim phrase stating how long paid at current salary level.
- `employment_type` (optional text, or `null` if omitted): Permanent / fixed-term / full-time / part-time wording.
- `is_current_employer` (boolean, default `true`): `true` for ongoing/current employment at application date; `false` for previous/former employer (Category B 12-month history).
- `on_headed_paper` (boolean, default `false`): `true` only if letterhead / official stationery indicators appear.
- `earner` (optional enum: `"partner"`, `"applicant"`, `"unknown"`, default `"unknown"`): Whose employment this letter confirms.
- `employment_country` (optional text, default `"UK"`), `currency_code` (optional 3-letter ISO, default `"GBP"`).

Solicitor flags:
- Flag any mention of unpaid leave, notice period, probation, fixed-term expiry, or missing `para 2(b)` field in `dossier_card.solicitor_flags`.
- Attach `source_line_ids` and exact `verbatim_quote` (never drop negation words inside `...`).
