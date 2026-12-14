---
title: "Session 008 — 4-Auditor Full-Scale Pre-Publish Hardening"
date: 2026-12-14
status: completed
description: "Ran 4 independent pre-release audits and patched all verified Tier 1 & Tier 2 bugs across FM-SE math, quotes.py, continuity.py, PDF geometry/scrubbing, Ollama/OpenAI contracts, CLI dead ends, packaging, and Git privacy."
---

# Session 008 — 4-Auditor Full-Scale Pre-Publish Hardening

## What Happened
Ran 4 independent read-only audits (FM-SE Law/Math, PDF Security/Privacy, Agent-Native ICM/UX, Open-Source Release Hygiene), empirically reproduced every Critical & High finding, and patched all Tier 1 + Tier 2 items:
1. **FM-SE Math & Compliance (`v2026_12.py`):** Fail-closed `SavingsAccountFact.is_stamped=False`; Cat A current-employer & `start_date` filtering; end-aligned month-end / leap-year / UK payday caps preventing 7-payslip / 13-payslip Cat B bleed; exact elapsed-day `para 18(f)` annualisation for `<6m` non-salaried roles; sorted deterministic payslip↔bank credit matching (blocking post-target deposits & fixing DAG determinism); Cat B missing previous-employer letter detection (`para 2(b)`); category-scoped freshness/auth checks & per-account freshness; cohabitation blank-source/duplicate/future-date hardening.
2. **Verifiers & Redaction (`quotes.py`, `continuity.py`):** Exact raw-span matching in `quotes.py` closing cross-line sign hijacks, Unicode minus, spaced minus, accounting parens, plain-int sign drops, ellipsis negative cuts, and hyphenated-range false rejects; reverse-chronological statement support, `Sheet X of Y` / `X/Y` footers, negative-amount rejection, out-of-order page detection, and OOM page-total cap in `continuity.py`; upgraded `redact_uk_pii` + case-entity scrubbing; added upstream MIT notice for Jake Van Clief.
3. **PDF & Exports (`sandbox_cli.py`, `renderers.py`):** Exact 0°/90°/180°/270° `/Rotate` + asymmetric `/CropBox` coordinate alignment (<1% drift vs `pypdfium2`); chained `/Next` action & per-page `/Metadata` scrubbing; white alpha compositing for transparent PNGs; C0 XML control-char stripping for `.docx`; accurate UTF-16BE outline sizing + strict flushed byte-cap check in VFS bundler; clamped `pdfium` render scale (`4096px`).
4. **Ollama/OpenAI, CLI & Store (`extractors.py`, `investigator.py`, `store.py`, `cli.py`):** Flattened nested `dossier_card`/`continuity` in `LLMWindowExtractionSchema`; multi-window singleton fact coalescing; schema validation & `temperature=0` + XML fencing on Stage 02 LLM extraction; `max_tokens=4096`; scan-only safe exit; 2-letter stopwords & widened fence regex in `investigator.py`; `SET(M)` support, `oanda_closing_spot_rate_to_gbp` on savings facts, `float` `bbox_norm` parsing, image-grounded scan fact verification, `FAILED` SHA-256 retry, `./coda update` & `./coda files`, RAM-only `--password-stdin` unlock, non-`READY` bundle warnings, and atomic binary writes.
5. **Packaging & Public Git Hygiene:** Added PEP 639 metadata, `[build-system]`, `[project.scripts] coda`, explicit `openai` dep, symlink-safe `./coda`, removed stale legacy Category B out-of-scope alias, and scrubbed personal paths/codenames & superseded SaaS docs from `project/`.
