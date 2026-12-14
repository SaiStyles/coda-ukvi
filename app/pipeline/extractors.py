"""Schema-bound Stage 02 extractors (Local Ollama / OpenAI-compatible LLM via Instructor).

Loads live `.md` instructions from `factory/` via `chunk_pages_for_budget()` (keeping every
classification and extraction window under `<8,000` tokens), verifies every quote via
`quotes.py`, and verifies bank/savings balance continuity & grounding via `continuity.py`.
For £0 agent-native extraction without an external API key, run `./coda ingest` (ingest-only
by default) and submit JSON through `./coda import-facts`.
"""

from __future__ import annotations

import ipaddress
import os
import re
import sys
from decimal import Decimal, InvalidOperation, Overflow
from typing import Annotated, Any, Protocol
from urllib.parse import urlparse

from pydantic import BaseModel, BeforeValidator, Field, model_validator

from app.pipeline.context_assembler import (
    DEFAULT_WINDOW_TOKENS,
    chunk_pages_for_budget,
    list_specialist_doc_types,
)
from app.pipeline.verifiers.continuity import (
    BankTxRow,
    StatementPeriodInput,
    compute_lowest_balance_from_statement,
    extract_page_footers_from_page_lines,
    verify_bank_continuity,
    verify_statement_grounding,
)
from app.pipeline.verifiers.quotes import _ISO_CURRENCY_CODES, verify_quote_on_page
from app.rules.uk.appendix_fm.v2026_12 import employer_entity_key

_MAX_BOUNDED_DEC = Decimal(10000000000)
_LLM_ISO_CUR_PREFIX_RE = re.compile(rf"^(?:{_ISO_CURRENCY_CODES})\s+", re.IGNORECASE)


def _parse_llm_decimal(val: Any, *, allow_none: bool = False) -> Decimal | None:
    """Strict-mode-safe, bounded decimal parser handling ISO/symbol currencies, CR/DR/OD, and (accounting) parens (D-02/D-08/D-11)."""
    if val in (None, ""):
        if allow_none:
            return None
        raise ValueError("Decimal value is required.")
    if isinstance(val, bool):
        raise ValueError("Boolean is not a valid decimal.")  # noqa: TRY004 — Pydantic BeforeValidator wraps ValueError into ValidationError
    if isinstance(val, Decimal):
        dec = val
    else:
        raw = str(val).strip()
        raw = raw.translate(str.maketrans({ch: "-" for ch in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"}))
        neg = False
        if raw.startswith("(") and raw.endswith(")"):
            neg = True
            raw = raw[1:-1].strip()
        if m_suf := re.search(r"\s*(?:\(\s*(DR|OD|CR)\s*\)|(DR|OD|CR))$", raw, re.IGNORECASE):
            marker = (m_suf.group(1) or m_suf.group(2) or "").upper()
            if marker in ("DR", "OD"):
                neg = True
            raw = raw[: m_suf.start()].strip()
        if raw.endswith("-") and not raw.startswith("-"):
            neg = True
            raw = raw[:-1].strip()
        cleaned = _LLM_ISO_CUR_PREFIX_RE.sub("", raw)
        cleaned = re.sub(r"[£$€¥₹,\s]", "", cleaned)
        try:
            dec = Decimal(cleaned)
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"Invalid decimal amount: {val!r}") from exc
        if neg:
            dec = -abs(dec)
    if not dec.is_finite():
        raise ValueError(f"Decimal must be finite: {val!r}")
    tup = dec.as_tuple()
    exp = tup.exponent if isinstance(tup.exponent, int) else 0
    if exp < -6 or exp > 12:
        raise ValueError(f"Decimal exponent out of allowed bounds: {val!r}")
    try:
        if abs(dec) >= _MAX_BOUNDED_DEC:
            raise ValueError(f"Decimal out of allowed numeric bounds: {val!r}")
    except (InvalidOperation, Overflow) as exc:
        raise ValueError(f"Decimal overflow out of allowed bounds: {val!r}") from exc
    return dec


def _coerce_strict_decimal(val: Any) -> Decimal:
    parsed = _parse_llm_decimal(val, allow_none=False)
    assert parsed is not None
    return parsed


def _coerce_strict_opt_decimal(val: Any) -> Decimal | None:
    return _parse_llm_decimal(val, allow_none=True)


def _coerce_strict_confidence(val: Any) -> Decimal:
    dec = _coerce_strict_decimal(val)
    if dec < Decimal(0) or dec > Decimal(1):
        raise ValueError(f"Confidence must be between 0 and 1, got {dec}")
    return dec


StrictBoundedDecimal = Annotated[Decimal, BeforeValidator(_coerce_strict_decimal)]
StrictOptBoundedDecimal = Annotated[Decimal | None, BeforeValidator(_coerce_strict_opt_decimal)]
StrictConfidence = Annotated[Decimal, BeforeValidator(_coerce_strict_confidence)]


def validate_ollama_base_url(base_url: str) -> None:
    """Warn whenever CODA_OLLAMA_BASE_URL leaves loopback; block invalid or plain-HTTP public URLs unless opted in (D-07)."""
    parsed = urlparse((base_url or "").strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if scheme not in ("http", "https") or not host:
        raise ValueError(
            f"Invalid Ollama base URL '{base_url}': must include http:// or https:// scheme and a valid hostname."
        )
    if host in {"localhost", "127.0.0.1", "::1"}:
        return
    print(
        f"Warning: Ollama provider is configured to send client document text off-machine to '{host}' ({base_url}).",
        file=sys.stderr,
    )
    if scheme == "http":
        is_private_lan = False
        try:
            ip = ipaddress.ip_address(host)
            is_private_lan = ip.is_private or ip.is_loopback or ip.is_link_local
        except ValueError:
            is_private_lan = host.endswith(".local")
        allow_insecure = (os.environ.get("CODA_ALLOW_INSECURE_REMOTE_OLLAMA") or "").strip().lower() in {
            "1", "true", "yes"
        }
        if not is_private_lan and not allow_insecure:
            raise ValueError(
                f"Refusing to send client documents over plain HTTP to non-private host '{host}'. "
                "Use HTTPS, localhost, a private LAN IP, or set CODA_ALLOW_INSECURE_REMOTE_OLLAMA=1 explicitly."
            )


class ExtractedQuote(BaseModel):
    quote: str
    source_line_ids: list[str] = Field(default_factory=list)
    page_num: int = 1
    verified: bool = False


class DossierCardPayload(BaseModel):
    doc_type: str
    summary: str
    key_dates: list[str] = Field(default_factory=list)
    verified_quotes: list[ExtractedQuote] = Field(default_factory=list)
    solicitor_flags: list[str] = Field(default_factory=list)


class ExtractedFactCandidate(BaseModel):
    fact_type: str
    entity_key: str = "primary"
    payload: dict[str, Any]
    confidence: StrictConfidence = Decimal("0.980")
    source_page: int = Field(default=1, ge=1)
    source_line_ids: list[str] = Field(default_factory=list)
    bbox_norm: list[float] | None = None
    verbatim_quote: str = ""
    needs_review: bool = False
    quote_verified: bool | None = None
    value_bound: bool | None = None
    continuity_ok: bool | None = None
    trust_flags: list[str] = Field(default_factory=list)


class DocumentExtractionOutput(BaseModel):
    doc_type: str
    title: str
    page_start: int = 1
    page_end: int = 1
    dossier_card: DossierCardPayload
    facts: list[ExtractedFactCandidate] = Field(default_factory=list)
    continuity_issues: list[str] = Field(default_factory=list)
    continuity_summary: dict[str, Any] | None = None
    factory_packs_used: list[str] = Field(default_factory=list)
    window_count: int = 1


class DocumentExtractor(Protocol):
    def classify_and_extract(
        self,
        pages: list[dict[str, Any]],
        filename: str,
        route_pack_id: str = "appendix-fm",
    ) -> DocumentExtractionOutput: ...


def _line_index(pages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[int, str]]:
    flat: list[dict[str, Any]] = []
    page_text: dict[int, str] = {}
    for p in pages:
        pnum = int(p.get("page_num", 1))
        texts: list[str] = []
        for line in p.get("lines", []):
            item = {
                "line_id": line["line_id"],
                "page_num": pnum,
                "text": str(line["text"]).strip(),
                "bbox_norm": line.get("bbox_norm", [0.0, 0.0, 1.0, 1.0]),
            }
            flat.append(item)
            texts.append(item["text"])
        prev = page_text.get(pnum, "")
        page_text[pnum] = f"{prev}\n" + "\n".join(texts) if prev else "\n".join(texts)
    return flat, page_text


def _verify_quotes(
    quotes: list[ExtractedQuote], page_text: dict[int, str]
) -> list[ExtractedQuote]:
    checked: list[ExtractedQuote] = []
    for q in quotes:
        haystack = page_text.get(q.page_num, "")
        res = verify_quote_on_page(q.quote, haystack) if haystack else None
        checked.append(
            ExtractedQuote(
                quote=q.quote,
                source_line_ids=q.source_line_ids,
                page_num=q.page_num,
                verified=bool(res and res.ok),
            )
        )
    return checked


_EXTRACT_FENCE_RE = re.compile(r"</?\s*(?:document_filename|document_lines|case_documents|solicitor_question)\b[^>]*>", re.IGNORECASE)
_PAGE_PREFIX_RE = re.compile(r"^p(\d+):L\d+$", re.IGNORECASE)


def _strip_fence_tags(text: str) -> str:
    """Loop fence-tag stripping until convergence so nested tags cannot rebuild closing tags (MED-06)."""
    prev = text or ""
    while True:
        nxt = _EXTRACT_FENCE_RE.sub("", prev)
        if nxt == prev:
            return nxt
        prev = nxt


def _infer_page_from_line_ids(line_ids: list[str], fallback: int = 1) -> int:
    for lid in line_ids:
        if m := _PAGE_PREFIX_RE.match(str(lid).strip()):
            return max(1, int(m.group(1)))
    return max(1, int(fallback or 1))


def _coerce_opt_dec(val: Any) -> Decimal | None:
    return _parse_llm_decimal(val, allow_none=True)


def _trim_pages_for_single_window(
    pages: list[dict[str, Any]],
    max_lines_per_page: int = 24,
    max_chars_per_line: int = 180,
) -> list[dict[str, Any]]:
    """Trim sampled pages proportionally (line count + line length) so [p1, p2, p_last] always fit one classify window (D-10)."""
    trimmed: list[dict[str, Any]] = []
    for p in pages:
        lines = list(p.get("lines") or [])
        if len(lines) > max_lines_per_page:
            head = max_lines_per_page // 2
            tail = max_lines_per_page - head
            lines = lines[:head] + lines[-tail:]
        compact_lines = [
            {**ln, "text": str(ln.get("text", ""))[:max_chars_per_line]}
            for ln in lines
        ]
        trimmed.append({**p, "lines": compact_lines})
    return trimmed


def _strict_bool_fail_closed(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "yes", "1"):
            return True
        if low in ("false", "no", "0", ""):
            return False
        return False
    return bool(val)


def _safe_opt_dec(val: Any) -> tuple[Decimal | None, bool]:
    if val in (None, ""):
        return None, True
    try:
        return _coerce_opt_dec(val), True
    except (ValueError, TypeError, InvalidOperation, Overflow):
        return None, False


_FAIL_CLOSED_BOOL_FIELDS = frozenset({
    "immediately_accessible",
    "signed_source_of_funds",
    "is_stamped",
    "has_bank_letter",
    "on_headed_paper",
})


def _merge_multi_window_facts(facts: list[ExtractedFactCandidate]) -> list[ExtractedFactCandidate]:
    """Coalesce singleton facts across <6k windows using fail-closed conflict resolution (MED-07)."""
    merged: list[ExtractedFactCandidate] = []
    singleton_idx: dict[tuple[str, str], int] = {}
    seen_credits: set[tuple[int, tuple[str, ...], str, str, str]] = set()

    for fact in facts:
        if fact.fact_type == "bank_credit":
            ckey = (
                int(fact.source_page or 1),
                tuple(sorted(str(x) for x in (fact.source_line_ids or []))),
                str(fact.payload.get("tx_date") or ""),
                str(fact.payload.get("amount") or ""),
                str(fact.payload.get("description") or "").strip().lower(),
            )
            if ckey in seen_credits:
                continue
            seen_credits.add(ckey)
            merged.append(fact)
            continue

        if fact.fact_type in ("savings_account", "employer_letter", "bank_statement_meta"):
            if fact.fact_type == "savings_account" or fact.fact_type == "bank_statement_meta":
                skey = (
                    fact.fact_type,
                    f"{str(fact.payload.get('bank_name') or '').strip().lower()}:{str(fact.payload.get('account_last4') or '').strip()}",
                )
            else:
                skey = (
                    fact.fact_type,
                    f"{employer_entity_key(str(fact.payload.get('employer_name') or ''))}:{bool(fact.payload.get('is_current_employer', True))}",
                )

            if skey not in singleton_idx:
                singleton_idx[skey] = len(merged)
                merged.append(fact)
                continue

            existing = merged[singleton_idx[skey]]
            if fact.fact_type == "savings_account":
                cur_bal, cur_ok = _safe_opt_dec(existing.payload.get("lowest_daily_balance_native"))
                new_bal, new_ok = _safe_opt_dec(fact.payload.get("lowest_daily_balance_native"))
                if not cur_ok or not new_ok:
                    existing.needs_review = True
                    existing.confidence = min(existing.confidence, Decimal("0.500"))
                    existing.trust_flags.append(
                        "Multi-window merge encountered non-numeric lowest_daily_balance_native; manual review required."
                    )
                elif new_bal is not None and (cur_bal is None or new_bal < cur_bal):
                    existing.payload["lowest_daily_balance_native"] = str(new_bal)
                    existing.source_page = fact.source_page
                    existing.source_line_ids = fact.source_line_ids
                    existing.verbatim_quote = fact.verbatim_quote
                # RT-MED-03: Fail closed on date conflicts (pick LATER/shorter holding_start_date and flag needs_review!)
                for dkey in ("holding_start_date", "statement_date"):
                    a, b = str(existing.payload.get(dkey) or "").strip(), str(fact.payload.get(dkey) or "").strip()
                    if b and not a:
                        existing.payload[dkey] = b
                    elif a and b and a != b:
                        existing.needs_review = True
                        existing.confidence = min(existing.confidence, Decimal("0.500"))
                        existing.trust_flags.append(
                            f"Multi-window conflict on '{dkey}': {a!r} vs {b!r} — kept fail-closed value."
                        )
                        existing.payload[dkey] = max(a, b)

            if fact.fact_type == "bank_statement_meta":
                a, b = str(existing.payload.get("statement_date") or "").strip(), str(fact.payload.get("statement_date") or "").strip()
                if b and (not a or b > a):
                    existing.payload["statement_date"] = b

            skip_keys = {"lowest_daily_balance_native", "holding_start_date", "statement_date"}
            for k, v in fact.payload.items():
                if k in skip_keys or v in (None, ""):
                    continue
                cur = existing.payload.get(k)
                if cur in (None, ""):
                    existing.payload[k] = v
                elif cur != v:
                    existing.needs_review = True
                    existing.confidence = min(existing.confidence, Decimal("0.500"))
                    existing.trust_flags.append(
                        f"Multi-window conflict on '{k}': {cur!r} vs {v!r} — kept fail-closed value."
                    )
                    if k in _FAIL_CLOSED_BOOL_FIELDS:
                        existing.payload[k] = _strict_bool_fail_closed(cur) and _strict_bool_fail_closed(v)
                    elif k == "holder_role" and ("third_party" in (cur, v)):
                        existing.payload[k] = "third_party"
                    elif k == "statement_format" and ("electronic_pdf" in (cur, v)):
                        existing.payload[k] = "electronic_pdf"
                    elif k == "account_holder_role" and ("third_party" in (cur, v)):
                        existing.payload[k] = "third_party"

            existing.needs_review = existing.needs_review or fact.needs_review
            existing.confidence = min(existing.confidence, fact.confidence)
            existing.trust_flags = sorted({*existing.trust_flags, *fact.trust_flags})
            continue

        merged.append(fact)
    return merged


class LLMClassificationSchema(BaseModel):
    doc_type: str
    title: str
    confidence: StrictConfidence = Decimal("0.950")


class LLMWindowExtractionSchema(BaseModel):
    title: str = ""
    summary: str = ""
    key_dates: list[str] = Field(default_factory=list)
    quotes: list[ExtractedQuote] = Field(default_factory=list)
    solicitor_flags: list[str] = Field(default_factory=list)
    facts: list[ExtractedFactCandidate] = Field(default_factory=list)
    opening_balance: StrictOptBoundedDecimal = None
    closing_balance: StrictOptBoundedDecimal = None
    transactions: list[dict[str, Any]] = Field(default_factory=list)
    page_footers: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _flatten_nested_sections(cls, data: Any) -> Any:
        """Accept both flat fields and nested `dossier_card` / `continuity` objects taught in stage 02 packs."""
        if not isinstance(data, dict):
            return data
        out = dict(data)
        dc = out.get("dossier_card")
        if isinstance(dc, dict):
            for key in ("summary", "key_dates", "solicitor_flags"):
                if not out.get(key) and dc.get(key):
                    out[key] = dc[key]
            if not out.get("quotes") and (dc.get("quotes") or dc.get("verified_quotes")):
                out["quotes"] = dc.get("quotes") or dc.get("verified_quotes")
        if not out.get("quotes") and out.get("verified_quotes"):
            out["quotes"] = out["verified_quotes"]
        cont = out.get("continuity")
        if isinstance(cont, dict):
            for key in ("opening_balance", "closing_balance", "transactions", "page_footers"):
                if out.get(key) in (None, []) and cont.get(key) not in (None, []):
                    out[key] = cont[key]
        return out


class LLMInstructorExtractor:
    """Multi-provider Instructor extractor (Local Ollama or any OpenAI-compatible BYOK endpoint).

    Loads live `<6k`-token windows from `factory/` `.md` packs and deterministically post-verifies
    quotes (`quotes.py`) and bank math continuity (`continuity.py`).
    """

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
        self.max_tokens = int(max_tokens or (os.environ.get("CODA_AI_MAX_TOKENS") or "").strip() or "4096")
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

    def classify_and_extract(
        self,
        pages: list[dict[str, Any]],
        filename: str,
        route_pack_id: str = "appendix-fm",
    ) -> DocumentExtractionOutput:
        # Text-only LLM backends cannot inspect scanned/image-only pages: fail cleanly to manual/vision review
        if not any(p.get("lines") for p in pages):
            page_nums = [int(p.get("page_num", 1)) for p in pages] or [1]
            return DocumentExtractionOutput(
                doc_type="supporting_doc",
                title=filename[:200],
                page_start=min(page_nums),
                page_end=max(page_nums),
                dossier_card=DossierCardPayload(
                    doc_type="supporting_doc",
                    summary=f"No digital text extracted from {filename} (scan or image-only document).",
                    key_dates=[],
                    verified_quotes=[],
                    solicitor_flags=[
                        "Scan/image-only document: inspect rendered pages/page_NNNN.png and import facts via a vision coding agent (`./coda import-facts`)."
                    ],
                ),
                facts=[],
                continuity_issues=[],
                factory_packs_used=[],
                window_count=0,
            )

        client = self._get_client()
        allowed_types = set(list_specialist_doc_types(route_pack_id)) | {"supporting_doc"}
        safe_filename = _strip_fence_tags(filename)

        sample_pages = pages[:2] + ([pages[-1]] if len(pages) > 2 else [])
        classify_windows = chunk_pages_for_budget(
            pages=sample_pages,
            doc_type="classify",
            route_pack_id=route_pack_id,
        )
        if len(classify_windows) > 1:
            classify_windows = chunk_pages_for_budget(
                pages=_trim_pages_for_single_window(sample_pages, max_lines_per_page=20),
                doc_type="classify",
                route_pack_id=route_pack_id,
                max_window_tokens=DEFAULT_WINDOW_TOKENS,
            )
        cls_ctx = classify_windows[0][1]
        safe_cls_lines = _strip_fence_tags(cls_ctx.numbered_lines_text)
        cls_res: LLMClassificationSchema = client.chat.completions.create(
            model=self.model_id,
            max_tokens=min(512, self.max_tokens),
            temperature=0,
            response_model=LLMClassificationSchema,
            messages=[
                {"role": "system", "content": cls_ctx.system_instructions},
                {
                    "role": "user",
                    "content": (
                        f"<document_filename>{safe_filename}</document_filename>\n\n"
                        f"<document_lines>\n{safe_cls_lines}\n</document_lines>"
                    ),
                },
            ],
        )
        doc_type = cls_res.doc_type.strip().lower()
        if doc_type not in allowed_types:
            doc_type = "supporting_doc"

        extract_windows = chunk_pages_for_budget(
            pages=pages,
            doc_type=doc_type,
            route_pack_id=route_pack_id,
        )
        all_facts: list[ExtractedFactCandidate] = []
        all_quotes: list[ExtractedQuote] = []
        all_dates: list[str] = []
        all_flags: list[str] = []
        summaries: list[str] = []
        tx_rows: list[BankTxRow] = []
        footers: list[str] = []
        opening_bal: Decimal | None = None
        closing_bal: Decimal | None = None
        title = cls_res.title or filename

        for win_idx, (_win_pages, ctx) in enumerate(extract_windows, start=1):
            safe_lines = _strip_fence_tags(ctx.numbered_lines_text)
            win_res: LLMWindowExtractionSchema = client.chat.completions.create(
                model=self.model_id,
                max_tokens=self.max_tokens,
                temperature=0,
                response_model=LLMWindowExtractionSchema,
                messages=[
                    {"role": "system", "content": ctx.system_instructions},
                    {
                        "role": "user",
                        "content": (
                            f"<document_filename>{safe_filename} (window {win_idx}/{len(extract_windows)})</document_filename>\n\n"
                            f"<document_lines>\n{safe_lines}\n</document_lines>"
                        ),
                    },
                ],
            )
            if win_idx == 1 and win_res.title:
                title = win_res.title
            if win_res.summary:
                summaries.append(win_res.summary.strip())
            all_dates.extend(win_res.key_dates)
            for q in win_res.quotes:
                q.page_num = _infer_page_from_line_ids(q.source_line_ids, fallback=q.page_num)
                all_quotes.append(q)
            all_flags.extend(fl.strip() for fl in win_res.solicitor_flags if fl.strip())
            for f in win_res.facts:
                # Text-only LLM backends must never supply guessed bbox_norm over pdfplumber coordinates
                f.bbox_norm = None
                f.source_page = _infer_page_from_line_ids(f.source_line_ids, fallback=f.source_page)
                all_facts.append(f)
            if opening_bal is None and win_res.opening_balance is not None:
                opening_bal = win_res.opening_balance
            if win_res.closing_balance is not None:
                closing_bal = win_res.closing_balance
            footers.extend(win_res.page_footers)
            for row_idx, tx in enumerate(win_res.transactions, start=1):
                try:
                    raw_cr = _coerce_opt_dec(tx.get("credit"))
                    raw_dr = _coerce_opt_dec(tx.get("debit"))
                    raw_rb = _coerce_opt_dec(tx.get("running_balance"))
                    tx_rows.append(
                        BankTxRow(
                            row_id=f"w{win_idx}_tx_{row_idx}",
                            tx_date=str(tx["tx_date"]),
                            credit=Decimal("0.00") if raw_cr is None else raw_cr,
                            debit=Decimal("0.00") if raw_dr is None else raw_dr,
                            running_balance=raw_rb,
                            page_num=max(1, int(tx.get("page_num") or 1)),
                        )
                    )
                except (KeyError, ValueError, TypeError, ArithmeticError):
                    all_flags.append(f"Window {win_idx} transaction row {row_idx} could not be parsed cleanly.")

        all_facts = _merge_multi_window_facts(all_facts)

        # Deterministic post-verification: quotes.py + continuity.py (with auto-derived footers & derived lowest balance)
        _, page_text = _line_index(pages)
        valid_page_nums = {int(p.get("page_num", 1)) for p in pages}
        verified_quotes = _verify_quotes(all_quotes, page_text)
        cont_msgs: list[str] = []
        cont_summary: dict[str, Any] | None = None
        derived_lowest: Decimal | None = None
        effective_footers = [f.strip() for f in footers if f and f.strip()] or extract_page_footers_from_page_lines(pages)

        if doc_type in ("bank_statement", "savings_account"):
            if opening_bal is not None and closing_bal is not None:
                cont_issues = verify_bank_continuity(
                    [
                        StatementPeriodInput(
                            statement_id=filename,
                            opening_balance=opening_bal,
                            closing_balance=closing_bal,
                            transactions=tx_rows,
                            page_footer_texts=effective_footers,
                        )
                    ]
                )
                cont_msgs = [ci.message for ci in cont_issues]
                cont_msgs.extend(verify_statement_grounding(opening_bal, closing_bal, tx_rows, pages))
                all_flags.extend(cont_msgs)
                derived_lowest = compute_lowest_balance_from_statement(opening_bal, closing_bal, tx_rows)
                cont_summary = {
                    "account_key": "",
                    "statement_id": filename,
                    "statement_date": "",
                    "opening_balance": str(opening_bal),
                    "closing_balance": str(closing_bal),
                    "derived_lowest_balance": str(derived_lowest),
                    "has_transactions": bool(tx_rows),
                }
            else:
                missing_cont = "Opening/closing balance not extracted — deterministic bank continuity check skipped; review statement manually."
                cont_msgs = [missing_cont]
                all_flags.append(missing_cont)

        for fact in all_facts:
            if fact.fact_type in ("payslip", "employer_letter") and fact.payload.get("employer_name"):
                fact.entity_key = employer_entity_key(str(fact.payload["employer_name"]), default=fact.entity_key)
            if cont_summary is not None and fact.fact_type in ("bank_statement_meta", "savings_account"):
                cont_summary["account_key"] = (
                    f"{str(fact.payload.get('bank_name') or '').strip().lower()}:"
                    f"{str(fact.payload.get('account_last4') or '').strip()}"
                )
                cont_summary["statement_date"] = str(fact.payload.get("statement_date") or "")
            if fact.fact_type == "savings_account":
                if derived_lowest is not None and tx_rows:
                    fact.payload["derived_lowest_balance_native"] = str(derived_lowest)
                    fact.continuity_ok = not bool(cont_msgs)
                else:
                    fact.continuity_ok = False
                    fact.needs_review = True
                    fact.trust_flags.append("No statement transactions extracted to verify 6-month minimum balance.")
            elif doc_type == "bank_statement":
                fact.continuity_ok = not bool(cont_msgs)

            if cont_msgs:
                fact.needs_review = True
                fact.continuity_ok = False
                fact.confidence = min(fact.confidence, Decimal("0.500"))
            if fact.source_page not in valid_page_nums:
                fact.needs_review = True
                fact.quote_verified = False
                fact.confidence = min(fact.confidence, Decimal("0.500"))
                all_flags.append(f"Fact '{fact.fact_type}' cited non-existent page {fact.source_page}.")
                continue
            cited_haystack = page_text.get(fact.source_page, "")
            if fact.verbatim_quote:
                qres = verify_quote_on_page(fact.verbatim_quote, cited_haystack)
                if not qres.ok:
                    fact.needs_review = True
                    fact.quote_verified = False
                    fact.confidence = min(fact.confidence, Decimal("0.500"))
                    all_flags.append(f"Quote verification flagged on p.{fact.source_page}: {qres.error}")
            elif cited_haystack:
                fact.needs_review = True
                fact.quote_verified = False
                fact.confidence = min(fact.confidence, Decimal("0.500"))
                all_flags.append(f"Fact '{fact.fact_type}' on p.{fact.source_page} omitted verbatim_quote.")

        page_nums = [int(p.get("page_num", 1)) for p in pages] or [1]
        card = DossierCardPayload(
            doc_type=doc_type,
            summary=" ".join(summaries)[:800] or f"Extracted {doc_type} ({filename}).",
            key_dates=sorted(set(all_dates)),
            verified_quotes=verified_quotes,
            solicitor_flags=sorted(set(all_flags)),
        )
        return DocumentExtractionOutput(
            doc_type=doc_type,
            title=title.strip()[:200],
            page_start=min(page_nums),
            page_end=max(page_nums),
            dossier_card=card,
            facts=all_facts,
            continuity_issues=cont_msgs,
            continuity_summary=cont_summary,
            factory_packs_used=[cls_ctx.pack_filename, extract_windows[0][1].pack_filename],
            window_count=len(extract_windows),
        )


def get_extractor(backend: str | None = None) -> DocumentExtractor:
    chosen = (
        backend
        or os.environ.get("CODA_AI_PROVIDER")
        or os.environ.get("CODA_EXTRACTOR_BACKEND")
        or ""
    ).strip().lower()
    if chosen in ("ollama", "openai"):
        return LLMInstructorExtractor(provider=chosen)
    raise ValueError(
        f"Automated extraction requires --provider ollama|openai (got {chosen or 'none'!r}). "
        "For £0 coding-agent mode, run `coda ingest` (ingest-only by default) and submit JSON via `coda import-facts`."
    )
