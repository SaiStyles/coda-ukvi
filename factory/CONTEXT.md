# Coda Runtime ICM Factory (`factory/`)

Data-only, read-only L1–L3 factory resolved locally at `factory/`. Contains ZERO executable code and ZERO client PII. Both the local Python pipeline (`context_assembler.py`) and coding agents (Claude Code, Antigravity, Cursor, Gemini CLI, Codex) read these packs directly.

## Active Route Packs
- UK Appendix FM Partner/Spouse (Entry Clearance, FLR(M), ILR / SET(M)): [routes/appendix-fm/CONTEXT.md](routes/appendix-fm/CONTEXT.md)

## Shared Factory Assets
- Non-verdict disclaimer wording: [_shared/disclaimers.yaml](_shared/disclaimers.yaml)

## Pure-ICM Local Case Store (Zero Postgres, Zero SQLite, Zero Docker)
- **Local L4 Case Folders:** All working case artifacts (`case.json`, `00_raw/`, `01_ingest/`, `02_extract/`, `03_audit/`, `04_exports/`) live strictly as plain files and folders inside `.gitignored` `.local_storage/cases/<case_slug>/` via `FileCaseStore` — never in Git. Deleting a case folder deletes every raw PDF, PNG crop, extracted fact, and export cleanly.
- **Scoped AI Extraction (`<8k` Cap):** Deterministic Python (`context_assembler.py`) enforces `<6,000`-token chunking (`<8,000` hard cap) and routes extraction either via agent-native `./coda import-facts` (default, £0 extra API keys) OR to an optional automated provider (`ollama` "Local Llama", `openai` BYOK), enforcing Pydantic schemas, `quotes.py`, `continuity.py`, and on-demand PNG proof cropping on every path.
