# FLR(M) Cohabitation Extraction Pack (`cohabitation.md`)

Extract UK address / cohabitation item facts strictly from numbered lines for FLR(M) and ILR / SET(M) 24-month cohabitation evidence (`Appendix FM E-LTRP.1.10 / E-ILRP.1.3(1A)`).

Emit `doc_type: "cohabitation"` and facts with exact `fact_type: "cohabitation_item"` and `payload` keys:
- `doc_date` (**required** `YYYY-MM-DD`): Date printed on the bill, council tax notice, or official letter.
- `source_name` (**required** text): Independent issuing organisation (e.g., `"Lambeth Council Tax"`, `"Thames Water"`, `"Octopus Energy"`, `"NHS"`, `"HMRC"`).
- `is_joint` (boolean, default `false`): `true` if BOTH applicant and sponsor/partner are named on the document.
- `party` (**required** enum: `"joint"`, `"applicant"`, or `"partner"`): `"joint"` when `is_joint` is `true`, otherwise strictly `"applicant"` or `"partner"`.

Mandatory citations:
- Attach `source_line_ids` and exact `verbatim_quote` showing addressee(s), address, and document date.
- Populate `dossier_card` and flag mismatched postcodes or undated printouts.
