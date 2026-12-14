---
title: "Session 005 — Real-PDF Stress Test & Full-Scale Local Lean Cleanup"
date: 2026-12-14
status: completed
description: "Stress-tested on multi-hundred-page PDFs, removed hosted-era caps/dead modules, and switched to lazy on-demand PNG rendering."
---

# Session 005 — Real-PDF Stress Test & Full-Scale Local Lean Cleanup

## What Happened
1. **External Multi-Page PDF Stress Test:** Validated real `<4.5 MB` page-level VFS splitting on large multi-hundred-page PDFs and filenames containing control/newline characters.
2. **Lean Local Cleanup:** Removed arbitrary page/file-size caps, unused text-scrubbing filters, dead cloud/logging/RPC modules, and unused workbench helpers; switched digital PDFs to lazy on-demand PNG rendering (`render_page_png()`), normalized newline characters in filenames/bookmarks, silenced `pdfminer` `FontBBox` stderr spam, and surfaced ingest errors in CLI JSON.
