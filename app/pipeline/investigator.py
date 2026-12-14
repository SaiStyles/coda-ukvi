"""Quote-Cited Multi-Document Case Investigator (`investigator.py`).

Powers `./coda ask`:
- Loads live instructions from `factory/routes/<route>/stages/02_extract/case_qa.md` + `_shared/disclaimers.yaml`.
- Budgets multi-doc excerpts under `<6,000` tokens (`<8,000` cap) for small/local context windows.
- Deterministically verifies EVERY returned quote via `quotes.py` (`verify_quote_on_page`).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, Field

from app.pipeline.context_assembler import (
    DEFAULT_FACTORY_ROOT,
    DEFAULT_WINDOW_TOKENS,
    MAX_CONTEXT_TOKENS,
    ContextBudgetExceededError,
    _validate_slug,
    estimate_tokens,
    sanitize_untrusted_line_markers,
)
from app.pipeline.extractors import validate_ollama_base_url
from app.pipeline.verifiers.quotes import verify_quote_on_page

MAX_QUESTION_LEN = 2000
MAX_CITATIONS = 16
MAX_EXCERPT_LINE_CHARS = 1200
WORD_RE = re.compile(r"[a-z0-9]{2,}", re.IGNORECASE)
FENCE_TAG_RE = re.compile(r"</?\s*(?:solicitor_question|case_documents|document_lines)\b[^>]*>", re.IGNORECASE)
_LINE_PAGE_RE = re.compile(r"^p(\d+):L\d+$", re.IGNORECASE)

STOPWORDS = frozenset({
    "an", "as", "at", "be", "by", "do", "if", "in", "is", "it", "my", "no", "of", "on", "or", "so", "to", "up", "us", "we",
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "have",
    "has", "had", "not", "but", "all", "any", "can", "did", "does", "what", "when",
    "where", "who", "how", "why", "about", "into", "across", "check", "find", "show",
    "list", "please", "file", "files", "case", "document", "documents", "doc", "docs",
    "there", "their", "them", "they", "our", "your", "mention", "mentions", "mentioned",
})

DOMAIN_EXPANSIONS: dict[str, tuple[str, ...]] = {
    "leave": ("unpaid", "maternity", "paternity", "sick", "absence", "furlough", "gap"),
    "unpaid": ("leave", "absence", "deduction", "zero", "maternity"),
    "maternity": ("leave", "unpaid", "smp", "statutory", "absence"),
    "gap": ("unpaid", "leave", "missing", "terminated", "start", "ended"),
    "gaps": ("unpaid", "leave", "missing", "terminated", "start", "ended"),
    "address": ("road", "street", "flat", "lane", "avenue", "postcode", "holder"),
    "addresses": ("road", "street", "flat", "lane", "avenue", "postcode", "holder"),
    "name": ("holder", "employee", "employer", "applicant", "sponsor", "partner"),
    "mismatch": ("salary", "gross", "net", "date", "address", "holder", "unpaid"),
    "mismatches": ("salary", "gross", "net", "date", "address", "holder", "unpaid"),
    "contradiction": ("salary", "gross", "net", "date", "unpaid", "terminated"),
    "stamp": ("stamped", "electronic", "headed", "letter", "stationery", "branch"),
    "stamps": ("stamped", "electronic", "headed", "letter", "stationery", "branch"),
    "third": ("party", "gift", "source", "funds", "holder", "savings"),
    "funds": ("source", "savings", "balance", "accessible", "holder", "third"),
    "savings": ("balance", "holding", "accessible", "source", "funds", "currency"),
    "salary": ("gross", "net", "pay", "annual", "hourly", "variable", "employer"),
    "date": ("start", "period", "statement", "letter", "expired"),
    "dates": ("start", "period", "statement", "letter", "expired"),
}

RISK_MARKERS: tuple[tuple[str, str], ...] = (
    ("unpaid leave", "Unpaid leave referenced in case bundle — review impact on continuous 6-month/12-month earnings."),
    ("maternity", "Maternity/parental leave referenced — check Appendix FM-SE specified exceptions (para 13/18)."),
    ("terminated", "Employment termination referenced — verify Category A vs Category B eligibility."),
    ("expired", "Expired document referenced — check current validity before submission."),
    ("third party", "Third-party funds referenced — verify Appendix FM-SE para 1(b)/11A restrictions."),
    ("electronic_pdf", "Electronic PDF bank statement referenced — verify branch stamp or headed bank letter (para 1(a)(v))."),
)


class CaseDocumentInput(BaseModel):
    doc_id: str
    source_file_id: str
    title: str
    doc_type: str
    original_filename: str
    dossier_card: dict[str, Any] = Field(default_factory=dict)
    pages: list[dict[str, Any]] = Field(default_factory=list)


class VerifiedCaseCitation(BaseModel):
    doc_id: str
    source_file_id: str
    doc_title: str
    page_num: int
    line_id: str = ""
    quote: str
    verified: bool = False
    verification_error: str | None = None


class CaseInvestigationResult(BaseModel):
    question: str
    summary: str
    citations: list[VerifiedCaseCitation] = Field(default_factory=list)
    solicitor_warnings: list[str] = Field(default_factory=list)
    backend_used: str = "mock"
    docs_searched: int = 0
    factory_pack_used: str = "case_qa.md"
    estimated_tokens: int = 0


class LLMCitationItem(BaseModel):
    doc_id: str
    page_num: int = 1
    line_id: str = ""
    quote: str


class LLMCaseQAResponse(BaseModel):
    summary: str
    citations: list[LLMCitationItem] = Field(default_factory=list)
    solicitor_warnings: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class IndexedLine:
    handle: str
    doc: CaseDocumentInput
    page_num: int
    line_id: str
    text: str
    score: int


@dataclass(frozen=True)
class AssembledCaseQAContext:
    system_instructions: str
    user_prompt: str
    bundle_excerpts_text: str
    estimated_tokens: int
    pack_filename: str
    doc_by_handle: dict[str, CaseDocumentInput]
    doc_by_id: dict[str, CaseDocumentInput]
    page_text_by_doc: dict[tuple[str, int], str]
    valid_pages_by_doc: dict[str, set[int]]
    valid_line_ids_by_page: dict[tuple[str, int], set[str]]
    ordered_lines_by_page: dict[tuple[str, int], list[tuple[str, str]]]
    scored_lines: tuple[IndexedLine, ...]


class CaseInvestigator(Protocol):
    def investigate(
        self,
        question: str,
        docs: list[CaseDocumentInput],
        route_pack_id: str = "appendix-fm",
    ) -> CaseInvestigationResult: ...


def _one_line(text: str, max_len: int | None = None) -> str:
    """Collapse newlines/control spacing and loop-strip prompt fence tags from untrusted text (MED-06)."""
    cleaned = text or ""
    while True:
        nxt = FENCE_TAG_RE.sub("", cleaned)
        if nxt == cleaned:
            break
        cleaned = nxt
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if max_len is not None and len(cleaned) > max_len:
        return cleaned[:max_len].rstrip()
    return cleaned


def _format_user_prompt(clean_q: str, bundle_text: str) -> str:
    return (
        f"<solicitor_question>\n{clean_q}\n</solicitor_question>\n\n"
        f"<case_documents>\n{bundle_text}\n</case_documents>"
    )


def _extract_query_terms(question: str) -> tuple[set[str], set[str], list[str]]:
    """Return `(core_terms, expanded_terms, phrases)` for lexical scoring."""
    raw_words = [w.lower() for w in WORD_RE.findall(question)]
    core = {w for w in raw_words if w not in STOPWORDS}
    if not core:
        core = set(raw_words)
    expanded: set[str] = set()
    for term in core:
        expanded.update(DOMAIN_EXPANSIONS.get(term, ()))
    expanded -= core

    phrases: list[str] = []
    filtered = [w for w in raw_words if w not in STOPWORDS]
    for idx in range(len(filtered) - 1):
        phrases.append(f"{filtered[idx]} {filtered[idx + 1]}")
    return core, expanded, phrases


def _score_line(text: str, core: set[str], expanded: set[str], phrases: list[str]) -> int:
    low = text.lower()
    if not low.strip():
        return 0
    score = 0
    for ph in phrases:
        if ph in low:
            score += 6
    words = set(WORD_RE.findall(low))
    for tok in core:
        if tok in words:
            score += 4
        elif len(tok) >= 4 and tok in low:
            score += 2
    for tok in expanded:
        if tok in words:
            score += 2
        elif len(tok) >= 5 and tok in low:
            score += 1
    return score


def _load_case_qa_instructions(
    route_pack_id: str,
    factory_root: Path = DEFAULT_FACTORY_ROOT,
) -> tuple[str, str]:
    route_slug = _validate_slug(route_pack_id, "route_pack_id")
    qa_path = factory_root / "routes" / route_slug / "stages" / "02_extract" / "case_qa.md"
    disclaimers_path = factory_root / "_shared" / "disclaimers.yaml"
    sections: list[str] = []
    for path in (qa_path, disclaimers_path):
        if not path.is_file():
            raise FileNotFoundError(f"Missing mandatory ICM factory instruction file: {path}")
        rel = str(path.relative_to(factory_root))
        sections.append(f"--- FACTORY: {rel} ---\n{path.read_text(encoding='utf-8').strip()}")
    return qa_path.name, "\n\n".join(sections)


def assemble_case_qa_context(
    question: str,
    docs: list[CaseDocumentInput],
    route_pack_id: str = "appendix-fm",
    factory_root: Path = DEFAULT_FACTORY_ROOT,
    max_window_tokens: int = DEFAULT_WINDOW_TOKENS,
) -> AssembledCaseQAContext:
    """Build a read-only `<6,000`-token multi-doc excerpt bundle strictly bounded under `<8,000`."""
    clean_q = _one_line(question, MAX_QUESTION_LEN)
    pack_name, system_instructions = _load_case_qa_instructions(route_pack_id, factory_root)
    capped_window = min(max_window_tokens, MAX_CONTEXT_TOKENS)
    wrapper_tokens = estimate_tokens(_format_user_prompt(clean_q, ""))
    fixed_tokens = estimate_tokens(system_instructions) + wrapper_tokens + 64
    available = capped_window - fixed_tokens
    if available < 400:
        raise ContextBudgetExceededError(
            f"Static case Q&A instructions ({fixed_tokens} est. tokens) exceed safe budget."
        )

    core, expanded, phrases = _extract_query_terms(clean_q)
    doc_by_handle: dict[str, CaseDocumentInput] = {}
    doc_by_id: dict[str, CaseDocumentInput] = {}
    page_text_by_doc: dict[tuple[str, int], str] = {}
    valid_pages_by_doc: dict[str, set[int]] = {}
    valid_line_ids_by_page: dict[tuple[str, int], set[str]] = {}
    ordered_lines_by_page: dict[tuple[str, int], list[tuple[str, str]]] = {}
    all_indexed: list[IndexedLine] = []

    for idx, doc in enumerate(docs, start=1):
        handle = f"D{idx}"
        doc_by_handle[handle] = doc
        doc_by_id[doc.doc_id] = doc
        valid_pages_by_doc[doc.doc_id] = set()

        for page in doc.pages:
            if not isinstance(page, dict):
                continue
            try:
                pnum = int(page.get("page_num", 1))
            except (TypeError, ValueError):
                continue
            if pnum < 1:
                continue
            valid_pages_by_doc[doc.doc_id].add(pnum)
            page_line_ids = valid_line_ids_by_page.setdefault((doc.doc_id, pnum), set())
            ordered_lines = ordered_lines_by_page.setdefault((doc.doc_id, pnum), [])
            page_texts: list[str] = []
            for line in page.get("lines", []) or []:
                if not isinstance(line, dict):
                    continue
                lid = _one_line(str(line.get("line_id", "")), 32)
                text = str(line.get("text", "")).strip()
                if not text:
                    continue
                if lid:
                    page_line_ids.add(lid)
                ordered_lines.append((lid or f"p{pnum}", text))
                page_texts.append(text)
                sc = _score_line(text, core, expanded, phrases)
                all_indexed.append(
                    IndexedLine(
                        handle=handle,
                        doc=doc,
                        page_num=pnum,
                        line_id=lid or f"p{pnum}",
                        text=text,
                        score=sc,
                    )
                )
            prev = page_text_by_doc.get((doc.doc_id, pnum), "")
            joined = "\n".join(page_texts)
            page_text_by_doc[(doc.doc_id, pnum)] = f"{prev}\n{joined}" if prev else joined

    matched_lines = sorted(
        (il for il in all_indexed if il.score > 0),
        key=lambda x: (-x.score, x.handle, x.page_num, x.line_id),
    )

    chosen_lines: list[str] = []
    used_tokens = 0

    # 1. Capped document catalog headers (<= 20% of budget / 1000 tokens so many docs never starve text)
    header_budget = min(available // 5, 1000)
    header_tokens = 0
    for idx, doc in enumerate(docs, start=1):
        handle = f"D{idx}"
        safe_title = _one_line(doc.title, 80)
        safe_fname = _one_line(doc.original_filename, 60)
        hdr = f"=== [{handle}] {safe_title} ({_one_line(doc.doc_type, 32)}, file: {safe_fname}) ==="
        ht = estimate_tokens(hdr) + 2
        if header_tokens + ht > header_budget:
            remaining = len(docs) - idx + 1
            note = f"=== (+{remaining} more case document(s) indexed) ==="
            nt = estimate_tokens(note) + 2
            if used_tokens + nt <= available:
                chosen_lines.append(note)
                used_tokens += nt
            break
        chosen_lines.append(hdr)
        header_tokens += ht
        used_tokens += ht

    # 2. Top-scoring query-relevant lines (capped at 12 per doc; skip oversized lines with continue, never break!)
    per_doc_counts: dict[str, int] = {}
    seen_keys: set[tuple[str, int, str]] = set()
    for il in matched_lines:
        if available - used_tokens < 12:
            break
        if per_doc_counts.get(il.handle, 0) >= 12:
            continue
        snippet = sanitize_untrusted_line_markers(_one_line(il.text, MAX_EXCERPT_LINE_CHARS))
        entry = f"[{il.handle}|{il.line_id}] {snippet}"
        et = estimate_tokens(entry) + 2
        if used_tokens + et > available:
            continue
        chosen_lines.append(entry)
        used_tokens += et
        per_doc_counts[il.handle] = per_doc_counts.get(il.handle, 0) + 1
        seen_keys.add((il.handle, il.page_num, il.line_id))

    # 3. Backfill up to 2 leading lines per document for broad context when budget remains
    if available - used_tokens >= 12:
        for il in all_indexed:
            if available - used_tokens < 12:
                break
            if per_doc_counts.get(il.handle, 0) >= 2:
                continue
            key = (il.handle, il.page_num, il.line_id)
            if key in seen_keys:
                continue
            snippet = sanitize_untrusted_line_markers(_one_line(il.text, MAX_EXCERPT_LINE_CHARS))
            entry = f"[{il.handle}|{il.line_id}] {snippet}"
            et = estimate_tokens(entry) + 2
            if used_tokens + et > available:
                continue
            chosen_lines.append(entry)
            used_tokens += et
            per_doc_counts[il.handle] = per_doc_counts.get(il.handle, 0) + 1
            seen_keys.add(key)

    # Exact final budget trim so newline + floor drift NEVER breaches capped_window or MAX_CONTEXT_TOKENS
    sys_tokens = estimate_tokens(system_instructions)
    while chosen_lines:
        bundle_text = "\n".join(chosen_lines)
        user_prompt = _format_user_prompt(clean_q, bundle_text)
        total_tokens = sys_tokens + estimate_tokens(user_prompt)
        if total_tokens <= capped_window:
            break
        chosen_lines.pop()
    else:
        bundle_text = ""
        user_prompt = _format_user_prompt(clean_q, "")
        total_tokens = sys_tokens + estimate_tokens(user_prompt)

    if total_tokens > MAX_CONTEXT_TOKENS:
        raise ContextBudgetExceededError(
            f"Assembled case Q&A context ({total_tokens} est. tokens) exceeded hard cap {MAX_CONTEXT_TOKENS}."
        )

    return AssembledCaseQAContext(
        system_instructions=system_instructions,
        user_prompt=user_prompt,
        bundle_excerpts_text=bundle_text,
        estimated_tokens=total_tokens,
        pack_filename=pack_name,
        doc_by_handle=doc_by_handle,
        doc_by_id=doc_by_id,
        page_text_by_doc=page_text_by_doc,
        valid_pages_by_doc=valid_pages_by_doc,
        valid_line_ids_by_page=valid_line_ids_by_page,
        ordered_lines_by_page=ordered_lines_by_page,
        scored_lines=tuple(matched_lines),
    )


def _verify_and_build_citation(
    *,
    doc_ref: str,
    page_num: int,
    line_id: str,
    quote: str,
    ctx: AssembledCaseQAContext,
) -> VerifiedCaseCitation:
    clean_doc_ref = doc_ref.strip().strip("[]").split("|", 1)[0].strip()
    doc = ctx.doc_by_handle.get(clean_doc_ref) or ctx.doc_by_id.get(clean_doc_ref)
    safe_quote = _one_line(quote, 600)
    safe_line_id = _one_line(line_id, 32).strip("[]")
    if "|" in safe_line_id:
        safe_line_id = safe_line_id.split("|", 1)[1].strip()
    if doc is not None and (m_pg := _LINE_PAGE_RE.match(safe_line_id)):
        inferred_page = int(m_pg.group(1))
        if (
            page_num != inferred_page
            and inferred_page in ctx.valid_pages_by_doc.get(doc.doc_id, set())
            and safe_line_id in ctx.valid_line_ids_by_page.get((doc.doc_id, inferred_page), set())
        ):
            page_num = inferred_page

    if doc is None:
        return VerifiedCaseCitation(
            doc_id="",
            source_file_id="",
            doc_title="Unknown document",
            page_num=max(0, page_num),
            line_id="",
            quote=safe_quote,
            verified=False,
            verification_error="Referenced document handle does not exist in this case.",
        )

    if page_num < 1 or page_num not in ctx.valid_pages_by_doc.get(doc.doc_id, set()):
        return VerifiedCaseCitation(
            doc_id=doc.doc_id,
            source_file_id="",
            doc_title=doc.title,
            page_num=max(0, page_num),
            line_id="",
            quote=safe_quote,
            verified=False,
            verification_error=f"Cited page {page_num} is outside the valid pages of {doc.title}.",
        )

    valid_lids = ctx.valid_line_ids_by_page.get((doc.doc_id, page_num), set())
    checked_line_id = safe_line_id if safe_line_id in valid_lids else ""

    haystack = ctx.page_text_by_doc.get((doc.doc_id, page_num), "")
    if not haystack:
        return VerifiedCaseCitation(
            doc_id=doc.doc_id,
            source_file_id=doc.source_file_id,
            doc_title=doc.title,
            page_num=page_num,
            line_id=checked_line_id,
            quote=safe_quote,
            verified=False,
            verification_error=f"No extracted text found for {doc.title} page {page_num}.",
        )

    # LOW-04: When a specific line_id is cited, verify quote strictly within the ±1 adjacent line window
    target_haystack = haystack
    if checked_line_id:
        ordered = ctx.ordered_lines_by_page.get((doc.doc_id, page_num), [])
        pos = next((i for i, (lid, _) in enumerate(ordered) if lid == checked_line_id), None)
        if pos is not None:
            lo, hi = max(0, pos - 1), min(len(ordered), pos + 2)
            target_haystack = "\n".join(txt for _, txt in ordered[lo:hi])

    qres = verify_quote_on_page(quote, target_haystack)
    err = qres.error
    if not qres.ok and checked_line_id and verify_quote_on_page(quote, haystack).ok:
        err = f"quote exists on page {page_num} but not on cited line '{checked_line_id}' (+/-1 line window)"
    return VerifiedCaseCitation(
        doc_id=doc.doc_id,
        source_file_id=doc.source_file_id,
        doc_title=doc.title,
        page_num=page_num,
        line_id=checked_line_id,
        quote=safe_quote,
        verified=qres.ok,
        verification_error=None if qres.ok else err,
    )


def _collect_deterministic_warnings(
    clean_q: str,
    docs: list[CaseDocumentInput],
    citations: list[VerifiedCaseCitation],
) -> list[str]:
    """Deterministically surface RISK_MARKERS across case text + matching dossier flags (cannot be suppressed by prompt injection, D-06)."""
    warnings: list[str] = []
    seen_warnings: set[str] = set()
    # Scan both cited quotes AND raw indexed case text matching the query so injected LLM answers cannot hide risk phrases
    text_blobs = [c.quote.lower() for c in citations]
    for doc in docs:
        for page in doc.pages:
            for line in (page.get("lines") or []) if isinstance(page, dict) else []:
                if isinstance(line, dict) and line.get("text"):
                    text_blobs.append(str(line["text"]).lower())
    full_blob = " ".join(text_blobs)
    core, expanded, _ = _extract_query_terms(clean_q)
    query_vocab = core | expanded
    for kw, msg in RISK_MARKERS:
        if kw in full_blob and msg not in seen_warnings:
            warnings.append(msg)
            seen_warnings.add(msg)

    for doc in docs:
        for fl in doc.dossier_card.get("solicitor_flags", []) or []:
            fl_str = str(fl).strip()
            if not fl_str or fl_str in seen_warnings:
                continue
            fl_words = set(WORD_RE.findall(fl_str.lower()))
            if fl_words & query_vocab:
                warnings.append(f"{doc.title}: {fl_str}")
                seen_warnings.add(fl_str)
    return warnings


class MockCaseInvestigator:
    """£0 local deterministic multi-document quote-cited investigator (enforces `<8k` + `quotes.py`)."""

    def investigate(
        self,
        question: str,
        docs: list[CaseDocumentInput],
        route_pack_id: str = "appendix-fm",
        factory_root: Path = DEFAULT_FACTORY_ROOT,
    ) -> CaseInvestigationResult:
        clean_q = _one_line(question, MAX_QUESTION_LEN)
        if not docs:
            return CaseInvestigationResult(
                question=clean_q,
                summary="No processed documents are available on this case yet. Upload evidence files first.",
                citations=[],
                solicitor_warnings=[],
                backend_used="mock",
                docs_searched=0,
                factory_pack_used="case_qa.md",
                estimated_tokens=0,
            )

        ctx = assemble_case_qa_context(clean_q, docs, route_pack_id=route_pack_id, factory_root=factory_root)

        # Diversify top matches across documents first (up to 3 per doc, then backfill up to MAX_CITATIONS)
        selected: list[IndexedLine] = []
        per_doc: dict[str, int] = {}
        overflow: list[IndexedLine] = []
        for il in ctx.scored_lines:
            if len(selected) >= MAX_CITATIONS:
                break
            if per_doc.get(il.handle, 0) < 3:
                selected.append(il)
                per_doc[il.handle] = per_doc.get(il.handle, 0) + 1
            else:
                overflow.append(il)
        for il in overflow:
            if len(selected) >= MAX_CITATIONS:
                break
            selected.append(il)

        citations = [
            _verify_and_build_citation(
                doc_ref=il.handle,
                page_num=il.page_num,
                line_id=il.line_id,
                quote=il.text,
                ctx=ctx,
            )
            for il in selected
        ]

        warnings = _collect_deterministic_warnings(clean_q, docs, citations)

        verified_count = sum(1 for c in citations if c.verified)
        distinct_docs = len({c.doc_id for c in citations if c.doc_id})
        if citations:
            summary = (
                f"Found {verified_count} verbatim-verified excerpt(s) across {distinct_docs} of "
                f"{len(docs)} processed document(s) matching your query. Review each cited page directly."
            )
        else:
            summary = (
                f"No text matching your query was found across the {len(docs)} processed document(s). "
                "Try different keywords or inspect scanned image pages directly."
            )

        return CaseInvestigationResult(
            question=clean_q,
            summary=summary,
            citations=citations,
            solicitor_warnings=warnings,
            backend_used="mock",
            docs_searched=len(docs),
            factory_pack_used=ctx.pack_filename,
            estimated_tokens=ctx.estimated_tokens,
        )


class LLMCaseInvestigator:
    """Multi-provider quote-cited Q&A (Local Ollama or any OpenAI-compatible BYOK endpoint)."""

    def __init__(
        self,
        *,
        provider: str = "ollama",
        model_id: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        max_tokens: int | None = None,
        instructor_client: Any = None,
    ) -> None:
        self.provider = provider.strip().lower()
        if self.provider == "ollama":
            default_model = (os.environ.get("CODA_AI_MODEL") or "").strip() or "qwen2.5:14b"
            default_base = (os.environ.get("CODA_OLLAMA_BASE_URL") or "").strip() or "http://localhost:11434/v1"
            self.model_id = (model_id or "").strip() or default_model
            self.base_url = (base_url or "").strip() or default_base
            self.api_key = api_key if api_key is not None else "ollama"
        else:
            default_model = (os.environ.get("CODA_AI_MODEL") or "").strip() or "gpt-4o-mini"
            default_base = (os.environ.get("CODA_AI_BASE_URL") or "").strip() or "https://api.openai.com/v1"
            self.model_id = (model_id or "").strip() or default_model
            self.base_url = (base_url or "").strip() or default_base
            self.api_key = (api_key if api_key is not None else (os.environ.get("CODA_AI_API_KEY") or "")).strip()
        self.max_tokens = int(max_tokens or (os.environ.get("CODA_AI_MAX_TOKENS") or "").strip() or "1024")
        self._client = instructor_client

    def _get_client(self) -> Any:
        if self._client is None:
            import instructor
            from openai import OpenAI

            if self.provider == "ollama":
                validate_ollama_base_url(self.base_url)
            elif self.provider == "openai" and not self.api_key and "api.openai.com" in self.base_url.lower():
                raise ValueError("CODA_AI_API_KEY is required when using CODA_AI_PROVIDER=openai against api.openai.com.")

            raw_client = OpenAI(
                base_url=self.base_url,
                api_key=self.api_key or "ollama",
                timeout=60.0,
                max_retries=1,
            )
            mode = instructor.Mode.JSON if self.provider == "ollama" else instructor.Mode.TOOLS
            self._client = instructor.from_openai(raw_client, mode=mode)
        return self._client

    def investigate(
        self,
        question: str,
        docs: list[CaseDocumentInput],
        route_pack_id: str = "appendix-fm",
        factory_root: Path = DEFAULT_FACTORY_ROOT,
    ) -> CaseInvestigationResult:
        clean_q = _one_line(question, MAX_QUESTION_LEN)
        if not docs:
            return CaseInvestigationResult(
                question=clean_q,
                summary="No processed documents are available on this case yet. Upload evidence files first.",
                citations=[],
                solicitor_warnings=[],
                backend_used=self.provider,
                docs_searched=0,
                factory_pack_used="case_qa.md",
                estimated_tokens=0,
            )

        ctx = assemble_case_qa_context(clean_q, docs, route_pack_id=route_pack_id, factory_root=factory_root)
        client = self._get_client()
        raw_res: LLMCaseQAResponse = client.chat.completions.create(
            model=self.model_id,
            max_tokens=self.max_tokens,
            temperature=0,
            max_retries=1,
            response_model=LLMCaseQAResponse,
            messages=[
                {"role": "system", "content": ctx.system_instructions},
                {"role": "user", "content": ctx.user_prompt},
            ],
        )

        verified_citations: list[VerifiedCaseCitation] = []
        warnings = [w.strip() for w in raw_res.solicitor_warnings if w.strip()]
        unverified_count = 0
        for item in raw_res.citations[:MAX_CITATIONS]:
            vc = _verify_and_build_citation(
                doc_ref=item.doc_id.strip(),
                page_num=int(item.page_num),
                line_id=item.line_id.strip(),
                quote=item.quote.strip(),
                ctx=ctx,
            )
            if not vc.verified:
                unverified_count += 1
            verified_citations.append(vc)

        # D-06: Always merge deterministic RISK_MARKERS + dossier flags so prompt-injected docs cannot suppress warnings!
        det_warnings = _collect_deterministic_warnings(clean_q, docs, verified_citations)
        merged_warnings = list(dict.fromkeys([*det_warnings, *warnings]))
        if unverified_count > 0:
            merged_warnings.insert(
                0,
                f"Deterministic quote verifier (quotes.py) flagged {unverified_count} citation(s) as UNVERIFIED — inspect the original page directly.",
            )

        raw_summary = raw_res.summary.strip()
        labeled_summary = (
            f"[Unverified AI summary — rely on VERIFIED citations below] {raw_summary}"
            if raw_summary
            else "[Unverified AI summary — no summary returned]"
        )

        return CaseInvestigationResult(
            question=clean_q,
            summary=labeled_summary,
            citations=verified_citations,
            solicitor_warnings=merged_warnings,
            backend_used=self.provider,
            docs_searched=len(docs),
            factory_pack_used=ctx.pack_filename,
            estimated_tokens=ctx.estimated_tokens,
        )


def investigate_case_documents(
    *,
    question: str,
    docs: list[CaseDocumentInput],
    route_pack_id: str = "appendix-fm",
    backend: str | None = None,
    instructor_client: Any = None,
    factory_root: Path = DEFAULT_FACTORY_ROOT,
) -> CaseInvestigationResult:
    """Run quote-cited case investigation via Offline deterministic search (£0), Local Ollama, or OpenAI-compatible BYOK."""
    chosen = (
        backend
        or os.environ.get("CODA_AI_PROVIDER")
        or os.environ.get("CODA_EXTRACTOR_BACKEND")
        or "offline"
    ).strip().lower()
    if chosen in ("ollama", "openai"):
        investigator: Any = LLMCaseInvestigator(provider=chosen, instructor_client=instructor_client)
    elif chosen in ("offline", "mock"):
        investigator = MockCaseInvestigator()
    else:
        raise ValueError(f"Unsupported AI provider '{chosen}'. Allowed providers: 'offline', 'ollama', 'openai'.")
    return investigator.investigate(
        question=question,
        docs=docs,
        route_pack_id=route_pack_id,
        factory_root=factory_root,
    )
