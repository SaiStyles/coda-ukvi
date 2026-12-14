# 02_extract — Scoped Logical Document Classification & Cited Fact Extraction

One job: classify each ingested document, produce a grounded `dossier_card` (summary, key dates, `quotes.py`-verified quotes, flags) for **every** document type, extract typed Appendix FM-SE `facts` for financial/cohabitation docs, and crop exact zoomed PNG proof strips.

## Inputs
- Working (this run): `.local_storage/cases/<case_slug>/01_ingest/<file_id>/page_lines.json` (plus rendered page PNGs in the same `01_ingest/<file_id>/` folder for scans)
- Reference (every run): `../../../../_shared/disclaimers.yaml`
- Live runtime extraction packs (loaded dynamically by `app/pipeline/context_assembler.py` or read directly by a coding agent):
  - Classifier: [classify.md](classify.md)
  - Specialist packs: [payslip.md](payslip.md), [bank_statement.md](bank_statement.md), [employer_letter.md](employer_letter.md), [savings_account.md](savings_account.md), [cohabitation.md](cohabitation.md), [supporting_doc.md](supporting_doc.md)
  - Multi-document quote-cited Q&A pack: [case_qa.md](case_qa.md)
- Rule thresholds & citations live in `../../rules/fm_se_v2026_12.yaml` (evaluated deterministically in Stage `03_audit`).

Do NOT load: other stages' templates, raw unparsed binaries, or other cases. Enforce hard `max_tokens_context: 8000` per document window (`<6,000` chunk target).

## Process
1. **Option A — Agent-Native (`./coda ingest` + `./coda import-facts`, £0 extra API keys, default):** `./coda ingest` defaults to safe ingest-only mode. A coding agent reads `01_ingest/<file_id>/page_lines.json` (or `pages/*.png` for scans), applies `classify.md` + the matching specialist `.md` pack, and pipes JSON into `./coda import-facts <case_slug> <file_id> -`.
2. **Option B — Automated Local/BYOK Provider (`./coda ingest --provider ollama|openai`):** `context_assembler.py` sends `<8k`-token `[p1:L001]` chunks to `ollama` ("Local Llama") or `openai` BYOK via `Instructor` + Pydantic v2.
3. **Deterministic Fact Trust Gate (Both Options):** `FileCaseStore` enforces Pydantic validation (`validate_fact_payload`), `doc_type`↔`fact_type` allowlists, `quotes.py` verbatim verification bound to cited lines & payload amounts/dates (preserving signs, `DR`/`OD`/trailing `-`, currencies, decimals, and negations), `continuity.py` bank balance math (`opening + credits - debits == closing` + deterministic Cat D lowest-balance verification from transactions), stale `crop_*.png` cleanup on re-import, and on-demand `pypdfium2` + `Pillow` PNG proof cropping. Image-only scan facts and any fact failing quote, binding, or continuity checks are persisted with `needs_review: true` so Stage 03 downgrades dependent checks to `NEEDS_REVIEW` (never silent `DATA_VERIFIED`).

## `./coda import-facts` JSON Contract
Allowed `fact_type` values (exact strings): `payslip`, `bank_statement_meta`, `bank_credit`, `employer_letter`, `savings_account`, `cohabitation_item`. Both flat keys (`summary`, `quotes`, `opening_balance`, `transactions`) and nested `dossier_card` / `continuity` objects are accepted:

```json
{
  "doc_type": "payslip",
  "title": "October 2026 Payslip",
  "summary": "Monthly payslip for Acme UK Ltd dated 2026-10-31.",
  "key_dates": ["2026-10-31"],
  "quotes": [{"quote": "Gross Pay £3,250.00", "source_line_ids": ["p1:L006"], "page_num": 1}],
  "solicitor_flags": [],
  "facts": [
    {
      "fact_type": "payslip",
      "entity_key": "emp_acme_uk_ltd",
      "source_page": 1,
      "source_line_ids": ["p1:L003", "p1:L006", "p1:L008"],
      "bbox_norm": [0.06, 0.40, 0.77, 0.76],
      "verbatim_quote": "Gross Pay £3,250.00",
      "confidence": "0.980",
      "payload": {
        "employer_name": "Acme UK Ltd",
        "earner": "partner",
        "period": "2026-10",
        "pay_date": "2026-10-31",
        "gross": "3250.00",
        "net": "2480.00",
        "is_hourly_or_variable": false
      }
    }
  ]
}
```

## Outputs
- `.local_storage/cases/<case_slug>/02_extract/<file_id>/dossier.json` (`dossier_card` per document)
- `.local_storage/cases/<case_slug>/02_extract/<file_id>/facts.json` (typed facts with `confidence` & crop paths)
- `.local_storage/cases/<case_slug>/02_extract/<file_id>/crops/*.png` (on-demand zoomed proof strips)

## Check
Deterministic verifier (`quotes.py` + `continuity.py`) + inspect zoomed PNG crop for any `<95%` confidence field, quote mismatch, or continuity break.
