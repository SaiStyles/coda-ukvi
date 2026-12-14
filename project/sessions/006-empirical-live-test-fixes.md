---
title: "Session 006 — Cold Multi-Model Stress Tests & 5 Empirical Fixes"
date: 2026-12-14
status: completed
description: "Cold-tested across 3 independent agent runs on 6 public UK sample PDFs and fixed embedded-image PNGs, bbox_norm crops, what-if audits, universal triage checks, and mock notices."
---

# Session 006 — Cold Multi-Model Stress Tests & 5 Empirical Fixes

## What Happened
1. **Cold Multi-Model Benchmark:** Ran 3 independent cold-start agent audits against 6 public UK sample PDFs (NHS embedded-image payslip, council tax bill, and 4 UK bank statements) in an isolated clone.
2. **Implemented & Verified 5 Empirical Fixes:**
   - Auto-detected large embedded raster images (`>=15%` page area) so raster-embedded payslips/statements auto-render PNGs alongside scans, plus `--render` flag and `rendered_pngs` in ingest JSON.
   - Added optional `"bbox_norm": [x0, y0, x1, y1]` per fact in `./coda import-facts` and automatic stale `crop_*.png` cleanup on re-import.
   - Added non-destructive `./coda audit --category <cat> --threshold <amt>` what-if simulations leaving `case.json` unchanged.
   - Kept universal specified-evidence checks (`FRESHNESS_28_DAY`, `BANK_STATEMENT_AUTH_1AV`) active even when `OUT_OF_SCOPE_TRIAGE` fires.
   - Added a 1-line `stderr` notice when running `./coda ingest` without `--ingest-only` under default offline `mock` mode.
