<p align="center">
  <img src="assets/coda-ukvi-banner.png" alt="Coda UKVI" width="760">
</p>

# Coda UKVI

**Local-first, agent-native UK Partner Visa evidence auditor (`Appendix FM & FM-SE` — Spouse, Civil Partner, Unmarried Partner & Fiancé(e) across Entry Clearance, FLR(M), ILR/SET(M)) and `<5 MB` VFS / `6 MB` UKVCAS PDF bundler.**

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.12 | 3.13](https://img.shields.io/badge/python-3.12%20%7C%203.13-blue.svg)](pyproject.toml)

No web server. No database. No Docker. No extra API keys.

Open this repo in **Antigravity**, **Claude Code**, **Codex**, **Cursor**, or **Gemini CLI** (or run **Local Ollama** offline) to mechanically audit payslips, bank statements, employer letters, cash savings, cohabitation bills, and scanned photos against UK Appendix FM-SE — then export clean, bookmarked PDF bundles ready for VFS Global or TLScontact UKVCAS.

> [!IMPORTANT]
> **Tool, Not Legal Advice — Keep a Human in the Loop:** Coda UKVI is an MIT-licensed mechanical verification and PDF-bundling tool provided strictly **"AS IS"** with zero warranty. It does **not** provide legal or regulated UK immigration advice (IAA/SRA) and never issues eligibility verdicts. Even after live GOV.UK rule checks, deterministic verification, and adversarial testing, real-world bank layouts, payslips, and personal immigration histories always have edge cases. Treat this as a second pair of eyes — always verify outputs against your original documents, inspect zoomed PNG proof crops, and check the current [GOV.UK Appendix FM-SE rules](https://www.gov.uk/guidance/immigration-rules/immigration-rules-appendix-fm-se-family-members-specified-evidence) (or a qualified adviser).

---

## Quickstart (Built for Coding Agents)

Requires **Python 3.12–3.13** and [`uv`](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/SaiStyles/coda-ukvi.git
cd coda-ukvi
uv sync
```

*(Linux/macOS: `./coda ...` · Windows PowerShell/CMD: `uv run coda ...`)*

**Use a coding agent — it makes a night-and-day difference (£0 extra API keys):** Open this folder in **Antigravity**, **Claude Code**, **Codex**, **Cursor**, or **Gemini CLI** (`AGENTS.md`, `CLAUDE.md`, and `GEMINI.md` are pre-wired) and talk in plain English:

> *"Hey, I'm applying for a UK spouse visa next week. My payslips and bank statements are in `~/Downloads/visa` — can you check if anything is missing or wrong and bundle the PDFs for VFS?"*

Or get as specific as you need:

> *"Audit `~/Downloads/case_42` for FLR(M) Category B + D (target date 2026-12-20, £18,600 transitional threshold). Verify 12-month employer history, 6-month savings floor, 28-day dates, and cohabitation bills — then export the cover letter, chase list, and `<6 MB` TLScontact bundle."*

**Why a coding agent matters here:** Real UK payslips and bank statements are messy — scans, embedded images, weird tables, missing pages, and multi-employer splits. A strong vision-capable coding agent reads both `page_lines.json` and auto-rendered scan PNGs using the live `factory/` rule packs, spots document-level traps (like single-occupancy council tax or redacted sheets), and drives `./coda` end-to-end — while deterministic Python enforces the exact Appendix FM-SE math, Trust Gate verification, proof cropping, and `<5 MB` bundling. *(Without a coding agent, direct Ollama / BYOK OpenAI handles digital text PDFs only, or you must author `import-facts` JSON manually.)*

Want a 10-second test drive on synthetic UK PDFs first? Run `./coda demo` (runs 14 generated PDFs through the real `ingest` → `import-facts` → Trust Gate pipeline; delete anytime with `./coda delete demo-flrm-cat-a --yes`).

---

## How It Works (Deterministic Trust Gate)

Every case stays locally on disk inside `.gitignored` `.local_storage/cases/<slug>/`:

```mermaid
flowchart LR
  A["00_raw/<br/>PDFs, JPEGs & PNGs"] -->|"./coda ingest"| B["01_ingest/<br/>sanitized.pdf + page_lines.json (+ scan PNGs)"]
  B -->|"Coding Agent reads factory/ packs<br/>-> ./coda import-facts"| C["Trust Gate<br/>Pydantic + quotes.py + continuity.py"]
  C --> D["02_extract/<br/>facts.json + zoomed PNG crops"]
  D -->|"./coda audit"| E["03_audit/<br/>Deterministic FM-SE v2026_12 + check.md"]
  E -->|"./coda export"| F["04_exports/<br/>Chase .txt + Cover .docx + Redacted .zip + <5 MB Bundle"]
```

**AI never decides a pass.** Every extracted number and date is checked verbatim by `quotes.py` (preserving signs, `DR`/`OD`, currencies, decimals, and negations) and `continuity.py` (verifying `opening + credits - debits == closing`, reverse-chronological Monzo/Starling/Chase layouts, missing `Page X of Y` sheets, cross-statement balance chaining, and Category D minimum daily balances). Anything unverified or image-only automatically drops to `NEEDS_REVIEW` with a zoomed PNG proof crop in `02_extract/<file_id>/crops/*.png`.

---

## Capabilities & Scope

| Area | What Coda UKVI Mechanically Does |
|---|---|
| **Category A** | Salaried (`min(6m_gross) × 12`, `para 13(a)(i)`) & non-salaried (`sum / 6 × 12`, `para 18(d)–(e)`), plus `+ Cat D` bridging |
| **Category B** | Part 1 current level (`para 13(b)(i)`, `18(f)` elapsed-day `<6m` / `÷ 6` `>=6m`) & Part 2 12-month actual gross across employers (`para 15(b)(i)`, enforcing `15(b)(iv)` no Cat D bridge) |
| **Category D** | 6-month continuous cash savings floor (`£16,000 + 2.5×` shortfall, or `1.0×` for ILR/SET(M) under `E-ILRP.1.3(1A)`), OANDA FX (`para 1(f)` / `FIN 1.1–1.3`), conservative penny flooring, 18+ dependent child savings on FLR(M)/ILR/SET(M) (`E-LTRP.3.2(g)`), third-party holder rejection |
| **Specified Evidence** | 28-day freshness (`para 1(l)`), unstamped electronic bank statements (`para 1(a)(v)`), unauthenticated electronic payslips (`para 1(bb)`), 4 mandatory employer letter items (`para 2(b)` & `1(bb)(ii)`), payslip↔bank net matching & earner account ownership (`para 2(c)`), Entry Clearance sponsor-only employment (`E-ECP.3.2(a)`) |
| **Bank & Quote Integrity** | Verifies opening/closing balances, transaction rows, missing pages, cross-statement chains (`BANK_STATEMENT_CHAIN_CONTINUITY`), and UK date/currency formats (`£`, `DR`/`OD`, `05-FEB-2025`, yearless bank rows) |
| **Cohabitation** | Advisory FLR(M) 24-month checklist (`E-LTRP.1.10`: 6 joint / 12 individual across `>= 3` sources; `NEEDS_REVIEW` on shortfalls; skipped on ILR/SET(M) if none uploaded) |
| **What-If Simulations** | Non-destructive `./coda audit --category ... --threshold ...` tests transitional (`£18,600`) or Category D bridging scenarios without mutating `case.json` |
| **PDF/Image Prep & Bundling** | Accepts PDFs, JPEGs, and PNGs (EXIF rotation + 16-bit scan scaling), unlocks password PDFs strictly in RAM (`./coda unlock`), strips JS/actions/XMP/embedded JPEG EXIF while **flattening Fill & Sign signatures & AcroForms**, downscales oversized scans, splits bookmarked volumes under `4.5 MB` (VFS `5 MB` / UKVCAS `6 MB`) |
| **Outputs & Local Q&A** | Client chase checklist (`.txt`), cover letter skeleton (`.docx`), PII-redacted `redacted_audit_pack.zip`, and quote-cited multi-document Q&A (`./coda ask`) preserving deterministic risk warnings |

**What stays manual (never silently faked):**
- **Routed to `OUT_OF_SCOPE_MANUAL`** (documents still get scrubbed, freshness/bank-auth checked, and bundled): Category F self-employment, Category G company directors, adequate maintenance, overseas/non-GBP employment (`para 13(c)/(d)`), and weekly/fortnightly/4-weekly Category A pay cycles.
- **Flagged for manual review:** Multiple savings accounts trigger `MULTIPLICITY_CONFLICT` (`NEEDS_REVIEW`) — combine totals manually if splitting cash across accounts.
- **Other UK visa routes** (Skilled Worker, Student, Visitor, EUSS, Parent/ADR): outside the Appendix FM Partner rule engine (though the PDF scrubber, RAM unlock, and `<5 MB` bundler work on any PDFs).

---

## CLI Cheat Sheet

```bash
./coda init FM-2026-001 --app-type "FLR(M)" --category cat_a_salaried --target-date 2026-12-15
./coda ingest fm-2026-001 ./my_pdfs/*.pdf            # Safe ingest-only default (+ --render or --provider ollama|openai)
./coda unlock fm-2026-001 <file_id>                  # RAM-only PDF password unlock (prompt or --password-stdin)
./coda import-facts fm-2026-001 <file_id> facts.json # Validate + verify quotes/math + crop PNGs + audit
./coda audit fm-2026-001 [--category cat_a_plus_d] [--threshold 18600]  # Deterministic audit / non-destructive what-if
./coda update fm-2026-001 --threshold 18600 --oanda 0.7850              # Persist case updates & re-audit
./coda ask fm-2026-001 "Check for unpaid leave or address gaps"         # Quote-cited Q&A (offline default)
./coda bundle fm-2026-001 --max-mb 4.5               # Bookmarked split PDF (4.5 MB VFS / 5.5 MB UKVCAS)
./coda export fm-2026-001                            # Chase .txt + Cover .docx + Redacted .zip + <5 MB Bundle
./coda files fm-2026-001                             # List ingested file IDs & statuses
./coda remove-file fm-2026-001 <file_id>             # Remove one file & re-audit
./coda delete fm-2026-001 --yes                      # Permanently wipe local case folder
```

`--app-type`: `Entry Clearance`, `FLR(M)`, `ILR`, `SET(M)` · `--category`: `cat_a_salaried`, `cat_a_non_salaried`, `cat_b_employment`, `cat_d_cash_savings`, `cat_a_plus_d`, `cat_a_non_salaried_plus_d`, `cat_b_plus_d`, `cat_f_self_employment`, `cat_g_company_director`, `adequate_maintenance`.

---

## Privacy & Optional Automated Providers

All case files stay locally inside `.local_storage/cases/`. See [SECURITY.md](SECURITY.md) for privacy details.

| Mode | `CODA_AI_PROVIDER` | Notes |
|---|---|---|
| **Coding Agent / Offline (Default)** | *(unset)* | £0 extra API keys (`import-facts` via your coding agent + offline lexical `./coda ask`) |
| **Local Ollama ("Local Llama")** | `ollama` | 100% offline via loopback `http://localhost:11434/v1` (warns on LAN; blocks plain HTTP to public hosts) |
| **OpenAI-Compatible BYOK** | `openai` | Copy `.env.example` → `.env` for OpenAI, OpenRouter, Groq, or LM Studio |

*(Direct `ollama`/`openai` extraction reads digital text PDFs only; use a vision coding agent + `./coda import-facts` for scanned PDFs.)*

---

## UKVI Rules Currency & Updating Yourself

- **Bundled rule pack:** `fm_se_v2026_12` — **last verified `2026-12-14`** against live GOV.UK [Appendix FM](https://www.gov.uk/guidance/immigration-rules/immigration-rules-appendix-fm-family-members), [Appendix FM-SE](https://www.gov.uk/guidance/immigration-rules/immigration-rules-appendix-fm-se-family-members-specified-evidence), [Appendix Finance](https://www.gov.uk/guidance/immigration-rules/immigration-rules-appendix-finance), and Home Office MIR Guidance v13.0.
- **Instant threshold overrides:** Pass `--threshold <amount>` to `init`, `update`, or `audit` (e.g. `18600` for pre-11 April 2024 transitional cases or future MIR changes — no code edits required).
- **Updating rules:** All thresholds, windows, divisors, portal limits, and citations live in [factory/routes/appendix-fm/rules/fm_se_v2026_12.yaml](factory/routes/appendix-fm/rules/fm_se_v2026_12.yaml). Run `git pull` for updates, edit the YAML locally, or ask your coding agent to diff it against a new GOV.UK Statement of Changes (PRs welcome — add a sibling module under `app/rules/uk/appendix_fm/` for substantive formula changes).

---

## Development & License

```bash
python3 -I _tools/links.py && uv run ruff check . && uv run pytest -v
```

MIT-licensed with **commercial-safe dependencies only** (MIT, Apache-2.0, BSD, MPL-2.0: `pypdfium2`, `pdfplumber` / `pdfminer.six >= 20251107`, `pikepdf`, `pillow`, `python-docx`, `reportlab`, `pydantic`, `instructor`; zero AGPL dependencies).
