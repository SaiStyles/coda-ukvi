# Security & Privacy (`SECURITY.md`)

Coda UKVI is a **local-first, zero-server** pure-Python toolkit for checking UK visa evidence PDFs on your own machine.

## How Local Privacy Works

1. **Pure Local Files & Folders (Zero Server, Zero Database):**
   - Zero open ports, zero HTTP server, zero Django, zero Postgres, zero SQLite.
   - All case data lives strictly inside `.local_storage/cases/<case_slug>/` (`.gitignored`).
   - `./coda delete <case_slug>` wipes the entire local case folder immediately.
2. **Zero OS `/tmp` Copies & RAM-Only PDF Unlock:**
   - Image processing reads directly from `00_raw/`, and temporary bundle/export folders stay inside `.local_storage/cases/<case_slug>/04_exports/`.
   - Password-protected UK bank statements are unlocked strictly in `BytesIO` RAM via `pikepdf` (`./coda unlock`, via interactive prompt or `--password-stdin`) — passwords are never passed on CLI argv or written to disk.
3. **PDF & Image Hygiene (Zero AGPL):**
   - `services/pdf-sandbox/sandbox_cli.py` strips PDF `/JavaScript`, `/OpenAction`, `/AA`, `/Launch`, chained `/Next` actions, `/EmbeddedFiles`/`/EF`/`/Filespec`, `/URI`, root/page/object `/Metadata` (XMP), `/PieceInfo`, `/Info` docinfo, and EXIF/GPS/XMP segments inside embedded JPEG streams, flattens visual Fill & Sign signatures/stamps cleanly into page content, scales 16-bit grayscale and composites RGBA images without blanking, caps decompressed flate-bomb streams, and pins `pdfminer.six >= 20251107`.
4. **AI Provider Choice:**
   - Default `./coda ingest` is ingest-only (zero automated LLM calls). `CODA_AI_PROVIDER=ollama` on loopback (`http://localhost:11434/v1`) keeps all files on your machine; configuring a non-loopback `CODA_OLLAMA_BASE_URL` prints a host warning and blocks plain HTTP to public hosts unless `CODA_ALLOW_INSECURE_REMOTE_OLLAMA=1` is set.
   - If you run Coda inside a cloud coding agent (Claude Code / Cursor / Antigravity / Gemini CLI / Codex) or set `CODA_AI_PROVIDER=openai`, extracted text lines are sent to *your* chosen model provider.

## Reporting a Vulnerability

Please open a private security advisory on GitHub without attaching real personal documents.
