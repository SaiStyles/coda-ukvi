# Bank Statement Extraction Pack (`bank_statement.md`)

Extract UK personal bank statement metadata and transactions strictly from numbered lines for Appendix FM-SE `para 1(a)(v)` and `para 2(c)`.

Emit `doc_type: "bank_statement"` with two exact `fact_type` values:
1. `fact_type: "bank_statement_meta"` — `payload` keys:
   - `bank_name` (**required** text), `account_last4` (**required** text), `statement_date` (**required** `YYYY-MM-DD`)
   - `statement_format` (**required** enum: `"official_stationery"` or `"electronic_pdf"`)
   - `is_stamped` (boolean, default `false`), `has_bank_letter` (boolean, default `false`)
   - `account_holder_role` (optional enum: `"partner"`, `"applicant"`, `"joint"`, `"third_party"`, `"unknown"`, default `"unknown"`): Flag `"third_party"` accounts under `para 1(a)(iii) / 2(c)`.
   - UK trap: Online PDFs from Monzo, Starling, Chase, Revolut, or downloaded Barclays/HSBC statements without a branch stamp MUST be tagged `"electronic_pdf"` with `is_stamped: false`.
2. `fact_type: "bank_credit"` (one fact per salary/relevant credit row) — `payload` keys:
   - `tx_date` (**required** `YYYY-MM-DD`), `amount` (**required** plain GBP decimal), `description` (**required** text).

Continuity block (`continuity`):
- Extract `opening_balance`, `closing_balance`, `transactions` (list of `{tx_date, credit, debit, running_balance, page_num}` using `"0.00"` or `null` for empty side), and `page_footers` (`["Page 1 of 1"]`) for deterministic `continuity.py` verification:
  ```json
  "continuity": {
    "opening_balance": "1200.00",
    "closing_balance": "3330.00",
    "transactions": [{"tx_date": "2026-06-28", "credit": "2130.00", "debit": "0.00", "running_balance": "3330.00", "page_num": 1}],
    "page_footers": ["Page 1 of 1"]
  }
  ```

Mandatory citations:
- Attach `source_line_ids` and exact `verbatim_quote` on statement header and every salary credit line.
- Populate `dossier_card` and flag missing pages, running-balance breaks, or unstamped electronic PDFs.
