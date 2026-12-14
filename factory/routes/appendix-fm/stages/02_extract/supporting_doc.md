# Universal Supporting Document Pack (`supporting_doc.md`)

Universal fallback pack for ANY real-world UK immigration supporting document (tenancy agreement, mortgage statement, marriage certificate, maternity/sick-leave explanation letter, landlord consent letter, bank authenticity letter, source-of-funds declaration).

Extract a crisp, grounded `dossier_card`:
- `summary`: 1–3 plain-English factual sentences describing what the document states (zero legal advice, zero eligibility verdicts).
- `key_dates`: List of strings (`list[str]`) recording material dates in `YYYY-MM-DD` format with optional short label (e.g. `["2026-10-31 (Tenancy start)"]`).
- `verified_quotes`: 1–4 short exact verbatim quotes with `source_line_ids` (verified by `quotes.py` — never drop negations!).
- `solicitor_flags`: Practical attention items for the regulated practitioner (e.g., missing signature, unpaid leave, expired date, translation required, third-party donor).
