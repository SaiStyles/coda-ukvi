# 04_render — Deterministic UKVI Bundle, Cover Letter Skeleton, Chase List & Audit Pack

One job: deterministically render submission-ready deliverables strictly from `03_audit/latest_run.json` into `.local_storage/cases/<case_slug>/04_exports/` — zero free-form AI legal prose.

## Inputs
- Working (this run): `.local_storage/cases/<case_slug>/03_audit/latest_run.json`
- Reference (every run): `../../rules/fm_se_v2026_12.yaml`
- Reference (every run): `../../templates/chase_checklist.md`
- Reference (every run): `../../templates/cover_letter_spec.yaml`
- Reference (every run): `../../../../_shared/disclaimers.yaml`

Do NOT load: any LLM model.

## Process
1. Generate plain-English Missing/Stale Document Checklist from active `DISCREPANCY` / `NEEDS_REVIEW` items (`./coda export`).
2. Assemble cleaned, bookmarked UKVI PDF Bundle via `pikepdf` (`./coda bundle`, downscaling oversized phone photos to stay under cap, temp files strictly inside `04_exports/`), auto-splitting volumes (including page-level split) strictly `< 5 MB` (default target `4.5 MB`) for both VFS Global and UKVCAS.
3. Build deterministic `.docx` Cover Letter Skeleton via pure MIT `python-docx` with explicit `[SOLICITOR TO DRAFT]` blocks.
4. Build optional PII-redacted shareable Audit Summary `.zip` (`audit_data.json` + `03_audit/check.md` + `rules/fm_se_v2026_12.yaml`).

## Outputs
- `.local_storage/cases/<case_slug>/04_exports/<slug>_ukvi_bundle.pdf` (or `_ukvi_bundle_parts.zip` if multi-part, `< 5 MB` each)
- `.local_storage/cases/<case_slug>/04_exports/<slug>_cover_letter_skeleton.docx`
- `.local_storage/cases/<case_slug>/04_exports/<slug>_client_chase.txt`
- `.local_storage/cases/<case_slug>/04_exports/<slug>_redacted_audit_pack.zip`

## Check
Verify every PDF bundle part is strictly under the VFS/UKVCAS byte limit (`4.5 MB` default) and contains clean bookmarks.
