# Stage 02 Classifier (`classify.md`)

Classify the uploaded UK immigration document from its numbered text lines (`[p1:L001] ...`) into **exactly one** `doc_type` slug:
- `payslip` — UK monthly/weekly payslip showing gross pay, net pay, and pay date.
- `bank_statement` — Personal current account statement showing salary deposits & running balance.
- `employer_letter` — Letter on employer headed paper confirming employment, start date, salary, and employment type.
- `savings_account` — Personal/joint cash savings statement (Category D, 6-month continuous holding).
- `cohabitation` — Address evidence (council tax, utility bill, NHS/HMRC/bank letter) for FLR(M) 24-month cohabitation.
- `supporting_doc` — Any other real-world supporting document (explanation letter, tenancy agreement, marriage certificate, passport bio page, bank authenticity letter, source-of-funds declaration).

Rules:
- Never invent text not present in the numbered lines.
- Return `doc_type`, `title`, and `confidence` (0.0–1.0).
- Never emit legal eligibility verdicts ("Eligible", "Pass", "Ready to File").
