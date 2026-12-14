---
title: "Session 004 — Option B Statutory Depth & Pure-ICM Open-Source Pivot"
date: 2026-12-14
status: completed
description: "Added Category A Non-Salaried, Category B Multi-Employer Part 1/2, quote-cited Case Q&A, and pivoted to MIT pure-ICM local files & CLI."
---

# Session 004 — Option B Statutory Depth & Pure-ICM Open-Source Pivot

## What Happened
1. **Appendix FM-SE Statutory Depth:**
   - Added **Category A Non-Salaried** (`para 13(a)(i), 18(d)–(e)` + Cat D bridging).
   - Added **Category B Multi-Employer** Part 1 (current level + `para 18(f)`) and Part 2 (12-month actual gross across all employers, enforcing no Category D bridging on Part 2 under `para 15(b)(iv)`).
   - Added **Quote-Cited Multi-Document Q&A** (`case_qa.md` + `investigator.py` + `quotes.py` + `<8k` cap).
2. **MIT Pure-ICM Local Architecture Pivot:**
   - Replaced heavy server/DB layers with pure local file-and-folder storage (`FileCaseStore` in `app/cases/store.py`) and pure-Python CLI (`./coda`).
   - Added coding-agent `./coda import-facts` hook (£0 extra API keys) plus Local Ollama and OpenAI-compatible BYOK adapters.
