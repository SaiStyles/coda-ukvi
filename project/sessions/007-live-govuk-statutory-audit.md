---
title: "Session 007 — Live Verbatim GOV.UK Statutory Audit & Pre-Publish Fixes"
date: 2026-12-14
status: completed
description: "Verified every rule verbatim against live GOV.UK API & Home Office MIR Guidance v13.0 and fixed Cat B 18(f), 15(b), FIN 1.1-1.3, ILR cohabitation, and UKVCAS 6 MB limit."
---

# Session 007 — Live Verbatim GOV.UK Statutory Audit & Pre-Publish Fixes

## What Happened
1. **Primary-Source Statutory Audit:** Checked every rule against live GOV.UK API (`Appendix FM` `2026-10-08`, `Appendix FM-SE` `2026-03-26`, `Appendix Finance` `2025-04-09`) and Home Office MIR Guidance v13.0 (`2026-11-25`).
2. **Patched 5 Legal / Citation / Spec Drifts:**
   - Updated Cat B Part 1 non-salaried (`para 18(f)(aa)–(bb)`) to reflect actual period held instead of always dividing by 6.
   - Corrected Cat B Part 2 statutory citations from `para 13(b)(ii)` to `para 15(b)(i)` & `para 15(b)(iv)`.
   - Updated foreign-currency FX citations to `para 1(f) & Appendix Finance FIN 1.1–1.3`, transitional MIR to `E-LTRP.3.5–3.8`, and ILR divisor to `E-ILRP.1.3(1A)`.
   - Enabled 24-month cohabitation checks for `ILR` / `SET(M)` alongside `FLR(M)`, updated TLScontact UKVCAS max limit from `7.25 MB` to `6.0 MB`, and cleaned `case_qa.md` / `payslip.md`.
