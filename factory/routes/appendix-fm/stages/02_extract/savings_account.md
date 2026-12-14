# Cash Savings Extraction Pack (`savings_account.md`)

Extract Category D cash savings facts strictly from numbered lines for Appendix FM-SE `para 11`, `para 11A`, and `para 1(f)` (`Appendix Finance FIN 1.1–1.3`).

Emit `doc_type: "savings_account"` and facts with exact `fact_type: "savings_account"` and `payload` keys:
- `bank_name` (**required** text), `account_last4` (**required** text)
- `holder_role` (**required** enum: `"joint"`, `"applicant"`, `"partner"`, `"dependent_child_18_plus"`, or `"third_party"` — `"dependent_child_18_plus"` permitted on FLR(M)/ILR/SET(M) under `E-LTRP.3.2(g)`; flag third-party accounts immediately)
- `currency_code` (**required** 3-letter ISO e.g. `"GBP"`, `"USD"`, `"EUR"` — never convert foreign currencies mentally), `oanda_closing_spot_rate_to_gbp` (optional decimal if user supplied the application-date OANDA spot rate)
- `holding_start_date` (**required** `YYYY-MM-DD`), `statement_date` (**required** `YYYY-MM-DD`)
- `lowest_daily_balance_native` (**required** plain decimal): Exact lowest running balance across the entire 6-month statement window (a single 1-day dip governs Category D!)
- `statement_format` (**required** enum: `"official_stationery"` or `"electronic_pdf"`)
- `immediately_accessible`, `signed_source_of_funds`, `is_stamped`, `has_bank_letter` (booleans, default `false`)

Continuity & citations:
- Extract full transaction rows + `page_footers` (`Page X of Y`) in `continuity` for deterministic `continuity.py` verification.
- Attach `source_line_ids` and exact `verbatim_quote` on the lowest-balance line and statement header.
