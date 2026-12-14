# 01_ingest — Clean PDFs, Normalize Geometry & Extract Line Coordinates

One job: transform raw local PDFs/images in `00_raw/` into cleaned PDFs, normalized `[p1:L001]` line + bounding-box coordinates (`page_lines.json`), and on-demand page PNGs inside `.local_storage/cases/<case_slug>/01_ingest/<file_id>/`.

## Inputs
- Working (this run): `.local_storage/cases/<case_slug>/00_raw/`
- Reference (every run): `../../rules/fm_se_v2026_12.yaml`

Do NOT load: any LLM model or other cases' files.

## Process
1. Validate magic bytes (`filetype`) for PDF, JPEG, or PNG (no arbitrary page or file-size limits on local user files).
2. Run local zero-AGPL `services/pdf-sandbox/sandbox_cli.py` directly over `00_raw/` (zero OS `/tmp` copies).
3. Strip `/JavaScript`, `/OpenAction`, `/AA`, `/Launch`, `/EmbeddedFiles`, `/URI`, `/Metadata` (XMP), and `/Info` docinfo via `pikepdf`; unlock password-protected UK bank statements strictly in `BytesIO` RAM without ever writing passwords to disk.
4. Normalize `/Rotate` and `CropBox`/`MediaBox` offsets; run `pdfplumber` (`pdfminer.six >= 20251107`, calling `flush_cache()`) for digital text + word bboxes (`[p1:L001]`).
5. Render `pages/page_NNNN.png` lazily via `pypdfium2`: scanned/low-text pages (`needs_ocr=true`), pages with large embedded raster images (`has_embedded_images=true`, covering `>=15%` of page area via `pdfplumber` `images`), and raw image uploads auto-render immediately so vision agents can inspect them (`--render` forces rendering all pages); pure digital pages render on-demand only when cropping proof strips in Stage `02_extract`.
6. Persist `meta.json`, `sanitized.pdf`, `page_lines.json`, and any rendered page PNGs inside `01_ingest/<file_id>/`, and report `rendered_pngs` in CLI ingest/unlock JSON output.

## Outputs
- `.local_storage/cases/<case_slug>/01_ingest/<file_id>/meta.json`
- `.local_storage/cases/<case_slug>/01_ingest/<file_id>/sanitized.pdf` (for PDFs)
- `.local_storage/cases/<case_slug>/01_ingest/<file_id>/page_lines.json`
- `.local_storage/cases/<case_slug>/01_ingest/<file_id>/pages/page_NNNN.png` (auto-rendered for scans, `>=15%` embedded-image pages, raw images, or `--render`; on-demand for pure digital pages)

## Check
Verify `meta.json` has `ingest_status == "READY"`, SHA-256 recorded, and no `PASSWORD_REQUIRED` or `FAILED` files remain before passing to `02_extract`.
