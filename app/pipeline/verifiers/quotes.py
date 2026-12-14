"""Deterministic verbatim quote verifier, payload-value binder, and UK PII scrubber.

Adapted from RinDig/icm-architect/scripts/quotes.py.
Upstream notice: Copyright (c) 2026 Jake Van Clief (MIT License).
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

# Negations & high-impact legal qualifiers that MUST NEVER be dropped inside an ellipsis (...) cut
NEGATION_RE = re.compile(
    r"\b(never|not|no|none|nothing|nobody|without|cannot|neither|nor|hardly|"
    r"unpaid|terminated|dismissed|expired|refused|withdrawn|revoked|"
    r"cant|dont|doesnt|didnt|isnt|arent|wasnt|werent|wont|wouldnt|shouldnt|couldnt|"
    r"havent|hasnt|hadnt|mustnt|neednt|non|zero|nil|unauthorised|unauthorized|"
    r"unverified|ineligible|furlough|furloughed|ceased|resigned|suspended|"
    r"cancelled|canceled|overdrawn|insufficient|absence|absent|missing|failed|"
    r"denied|rejected|except|excluding)\b",
    re.IGNORECASE,
)

# All Unicode dash/minus characters normalized to ASCII '-' for financial sign checks
_UNICODE_DASHES = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"
_DASH_TRANS = str.maketrans({ch: "-" for ch in _UNICODE_DASHES})

# Every Unicode currency symbol (category 'Sc': £, $, €, ¥, ₹, ₽, ₩, ₺, ₦, ₱, etc.)
_CURRENCY_SYMBOLS = "".join(chr(c) for c in range(0x20, 0x10000) if unicodedata.category(chr(c)) == "Sc")
_CURRENCY_SYM_CLASS = "[" + re.escape(_CURRENCY_SYMBOLS) + "]"

_ISO_CURRENCY_CODES = (
    "GBP|USD|EUR|INR|JPY|CNY|AUD|CAD|CHF|NZD|SGD|HKD|ZAR|AED|SAR|PKR|BDT|"
    "NGN|KES|PHP|PLN|SEK|NOK|DKK|TRY|MXN|BRL|KRW|THB|MYR|IDR|VND|EGP|MAD|"
    "QAR|KWD|OMR|BHD|JOD|ILS|CZK|HUF|RON|BGN|ISK|ARS|CLP|COP|PEN|TWD|UAH"
)
_ISO_CURRENCY_SET = frozenset(_ISO_CURRENCY_CODES.split("|"))

_TRAIL_MINUS_BLOCK = rf"(?!(?:\s*(?:\d|{_CURRENCY_SYM_CLASS}|(?:{_ISO_CURRENCY_CODES})\b)))"

# Negative amount indicators that must never be cut out inside an ellipsis (...) gap
RAW_GAP_NEGATIVE_AMOUNT_RE = re.compile(
    rf"(?:"
    rf"[-{_UNICODE_DASHES}]\s*(?:{_CURRENCY_SYM_CLASS}|(?:{_ISO_CURRENCY_CODES})\s+)?\d"
    rf"|\(\s*(?:{_CURRENCY_SYM_CLASS}|(?:{_ISO_CURRENCY_CODES})\s+)?\d"
    rf"|\d+(?:[.,]\d+)*\s*(?:\(\s*(?:DR|OD)\s*\)|(?:DR|OD)\b)"
    rf"|\d+(?:[.,]\d+)*[ \t]*[-{_UNICODE_DASHES}]{_TRAIL_MINUS_BLOCK}"
    rf")",
    re.IGNORECASE,
)

# Tokenizes normalized words while preserving exact raw character offsets in the source text
_WORD_SPAN_RE = re.compile(r"[A-Za-z0-9]+(?:['\u2019][A-Za-z0-9]+)*")

# Canonical financial/date/numeric token scanner evaluated strictly within the matched raw span
_VALUE_TOKEN_RE = re.compile(
    rf"(?:"
    # Accounting parenthesized negative amount: (£2,500.00), (GBP 2,500.00), (500)
    rf"\(\s*(?P<p_cur>{_CURRENCY_SYM_CLASS}|(?:{_ISO_CURRENCY_CODES})\s+)?(?P<p_num>\d+(?:[.,]\d+)*)\s*\)"
    # Hyphenated or slash dates / codes (preserves '-' vs '/' separator!)
    rf"|(?P<date>\d+(?:[-/]\d+)+)"
    # Signed/currency amount with optional trailing DR/OD/CR, (DR)/(OD), or trailing minus
    rf"|(?P<sign1>[+-](?=\s*(?:{_CURRENCY_SYM_CLASS}|(?:{_ISO_CURRENCY_CODES})\s+|\d)))?\s*"
    rf"(?:(?P<cur_code>{_ISO_CURRENCY_CODES})\s+|(?P<cur_sym>{_CURRENCY_SYM_CLASS}))?"
    rf"(?P<sign2>[+-](?=\s*\d))?\s*"
    rf"(?P<num>\d+(?:[.,]\d+)*)"
    rf"(?P<trail_minus>[ \t]*-{_TRAIL_MINUS_BLOCK})?"
    rf"(?:\s*(?:\(\s*(?P<trail_drcr_p>DR|OD|CR)\s*\)|(?P<trail_drcr>DR|OD|CR)\b))?"
    rf")",
    re.IGNORECASE,
)

# Trailing DR/OD/CR (attached, spaced, parenthesized, or next-line) and trailing minus right after a numeric token
_TRAILING_DRCR_RE = re.compile(r"^\s*(?:\(\s*(?:DR|OD|CR)\s*\)|(?:DR|OD|CR)\b)", re.IGNORECASE)
_TRAILING_MINUS_RE = re.compile(rf"^[ \t]*[-{_UNICODE_DASHES}]{_TRAIL_MINUS_BLOCK}", re.IGNORECASE)

# UK PII patterns scrubbed when exporting a shareable redacted audit summary zip
ISO_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?:[\s-]?[A-Z0-9]{4}){2,7}(?:[\s-]?[A-Z0-9]{1,4})?\b")
UK_NINO_RE = re.compile(r"\b[A-Z]{2}[\s.\-]?\d{2}[\s.\-]?\d{2}[\s.\-]?\d{2}[\s.\-]?[A-D]\b", re.IGNORECASE)
UKVI_UAN_RE = re.compile(r"\b\d{4}-\d{4}-\d{4}-\d{4}\b")
UK_BRP_BARE_RE = re.compile(r"\b[RZ][A-Z]\d{7}\b")
UK_BRP_LABELED_RE = re.compile(
    r"((?:brp|biometric\s+residence\s+permit)(?:\s+(?:card|no\.?|number|ref\.?|#))?\s*[:\-]?\s*)[A-Z]{2}\d{7}\b",
    re.IGNORECASE,
)
UK_DOB_LABELED_RE = re.compile(
    r"((?:date\s+of\s+birth|d\.?o\.?b\.?|born)\s*[:\-]?\s*)"
    r"(?:\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}|\d{4}[/\-.]\d{1,2}[/\-.]\d{1,2}"
    r"|\d{1,2}(?:st|nd|rd|th)?[\s\-/]+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*[,\s\-/]+\d{2,4}"
    r"|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*[\s\-/]+\d{1,2}(?:st|nd|rd|th)?[,\s\-/]+\d{2,4})\b",
    re.IGNORECASE,
)
UK_PASSPORT_LABEL_RE = re.compile(
    r"(passport\s*(?:(?:no\.?|number|#)\s*[:\-]?|[:\-])?\s*)(?=[A-Z0-9]{6,10}\b)(?=[A-Z0-9]*\d)[A-Z0-9]{6,10}\b",
    re.IGNORECASE,
)
UK_ROLL_NUMBER_RE = re.compile(
    r"((?:building\s+society\s+)?roll\s*(?:no\.?|number|#)?\s*[:\-]?\s*)[A-Z0-9][A-Z0-9/\-]{3,18}\b",
    re.IGNORECASE,
)
UK_LABELED_ACCOUNT_RE = re.compile(
    r"((?:account|acct|a/c)\s*(?:no\.?|number|#|ending)?\s*[:\-]?\s*)(\d[\d\s\-]{4,18}\d)\b",
    re.IGNORECASE,
)
UK_LABELED_SORT_CODE_RE = re.compile(
    r"((?:sort\s*code|sort|s/c)\s*[:\-]?\s*)(\d{2}[\s\-/]\d{2}[\s\-/]\d{2}|\d{6})\b",
    re.IGNORECASE,
)
# Bare XX-XX-XX / XX XX XX / XX/XX/XX sort code, guarded in _redact_bare_sort_code against calendar dates
UK_SORT_AND_BARE_ACCOUNT_RE = re.compile(r"\b(\d{2})([- /])(\d{2})\2(\d{2})[\s/]+(\d{4})(\d{4})\b")
UK_BARE_SORT_CODE_RE = re.compile(r"(?<!\d[-/])\b(\d{2})([- /])(\d{2})\2(\d{2})\b")
_SORT_CODE_CONTEXT_PREFIX_RE = re.compile(
    r"\b(?:sort|s/c|bank|branch|clearing|account|acct|bacs)\s*[:\-]?\s*$",
    re.IGNORECASE,
)
_DATE_CONTEXT_PREFIX_RE = re.compile(
    r"\b(?:on|dated?|issued|expires?|paid|from|to|until|before|after|since|period|between|by|for)\s*[:\-]?\s*$",
    re.IGNORECASE,
)
# Payment card candidate (13-19 digits, optional spaces/hyphens), validated via Luhn checksum
_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[ \-]?){12,18}\d(?!\d)")
# Royal Mail outward/inward postcode rules (lowercase ordinals like "E1 1st", "B2 3rd" filtered in callback)
UK_POSTCODE_RE = re.compile(
    r"\b(?:GIR\s*0AA|"
    r"(?:[A-PR-UWYZ][0-9][0-9A-HJKPSTUW]?|[A-PR-UWYZ][A-HK-Y][0-9][0-9ABEHMNPRVWXY]?)"
    r"\s*[0-9][ABD-HJLNP-UW-Z]{2})\b",
    re.IGNORECASE,
)
_ORDINAL_INWARD_RE = re.compile(r"(?:1st|2nd|3rd|[04-9]th)$")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
# UK mobile & landline candidate matcher (validated by national 9-10 digit length in _redact_uk_phone_match)
UK_PHONE_CANDIDATE_RE = re.compile(
    r"(?<!\w)(?:(?:\+44|0044)[\s\-]*(?:\(0\)[\s\-]*)?|\(?0)(?:7\d|2\d|1\d|3\d)[\d\s\-()]{6,14}\d\b"
)
# UK numbered street addresses (e.g. "42 Baker Street", "14A High Road")
UK_STREET_ADDRESS_RE = re.compile(
    r"\b\d{1,4}[A-Z]?\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2}\s+"
    r"(?:Street|St|Road|Rd|Avenue|Ave|Lane|Ln|Drive|Dr|Close|Cl|Way|Court|Ct|Place|Pl|Gardens|Gdns|Terrace|Crescent|Cres|Square|Sq|Mews|Grove|Walk)\b"
)

# Month name lookup for date parsing in payload-to-quote binding
_MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_ISO_DATE_RE = re.compile(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b")
_DMY_DATE_RE = re.compile(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})\b")
_TEXT_DMY_RE = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?[\s\-/]+(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"[,\s\-/]+(\d{2,4})\b",
    re.IGNORECASE,
)
_TEXT_MDY_RE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"[\s\-/]+(\d{1,2})(?:st|nd|rd|th)?[,\s\-/]+(\d{2,4})\b",
    re.IGNORECASE,
)
# Yearless UK bank statement row dates ("20 Jul", "20-Jul", "20th July", "July 20th", "Jul 20")
_MONTH_DAY_DM_RE = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?[\s\-/]+(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b",
    re.IGNORECASE,
)
_MONTH_DAY_MD_RE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"[\s\-/]+(\d{1,2})(?:st|nd|rd|th)?\b",
    re.IGNORECASE,
)
_YEAR_4D_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")

# Critical numeric/date fields per fact type that MUST be grounded in verified quotes / cited lines
CRITICAL_NUMERIC_FIELDS: dict[str, tuple[str, ...]] = {
    "payslip": ("gross", "net"),
    "employer_letter": ("gross_annual_salary",),
    "bank_credit": ("amount",),
    "savings_account": ("lowest_daily_balance_native",),
}
CRITICAL_DATE_FIELDS: dict[str, tuple[str, ...]] = {
    "payslip": ("pay_date",),
    "employer_letter": ("letter_date", "start_date"),
    "bank_statement_meta": ("statement_date",),
    "bank_credit": ("tx_date",),
    "savings_account": ("statement_date", "holding_start_date"),
    "cohabitation_item": ("doc_date",),
}
_PRIMARY_QUOTE_NUMERIC_FIELD: dict[str, str] = {
    "employer_letter": "gross_annual_salary",
    "bank_credit": "amount",
    "savings_account": "lowest_daily_balance_native",
}
_YTD_LINE_RE = re.compile(r"\b(?:ytd|year[\s\-]+to[\s\-]+date|to[\s\-]+date|cumulative)\b", re.IGNORECASE)
_PERIOD_YM_RE = re.compile(r"\b(\d{4})[-/](\d{2})\b")
_PERIOD_MY_RE = re.compile(r"\b(\d{2})[-/](\d{4})\b")
_PERIOD_MONTH_NAME_RE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"[\s,\-]+(\d{4})\b",
    re.IGNORECASE,
)


def normalize_text(s: str) -> str:
    s = s.lower().replace("\u2019", "'").replace("'", "")
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", s)).strip()


def _index_normalized(s: str) -> tuple[list[str], list[tuple[int, int]]]:
    words: list[str] = []
    spans: list[tuple[int, int]] = []
    for m in _WORD_SPAN_RE.finditer(s):
        w = m.group(0).lower().replace("\u2019", "").replace("'", "")
        if w:
            words.append(w)
            spans.append((m.start(), m.end()))
    return words, spans


def _normalize_dashes(s: str) -> str:
    return s.translate(_DASH_TRANS)


def _extract_value_signatures(raw_span: str) -> list[str]:
    """Extract canonical sign/currency/date/numeric signatures from a raw text span."""
    text = _normalize_dashes(raw_span)
    sigs: list[str] = []
    for m in _VALUE_TOKEN_RE.finditer(text):
        if m.group("p_num") is not None:
            cur = (m.group("p_cur") or "").strip().upper()
            sigs.append(f"-{cur}{m.group('p_num')}")
        elif m.group("date") is not None:
            sigs.append(m.group("date"))
        else:
            trail_drcr = (m.group("trail_drcr") or m.group("trail_drcr_p") or "").upper()
            trail_minus = (m.group("trail_minus") or "").strip()
            sign = m.group("sign1") or m.group("sign2") or ""
            if trail_minus or trail_drcr in ("DR", "OD"):
                sign = "-"
            elif trail_drcr == "CR" and not sign:
                sign = "+"
            cur = (m.group("cur_code") or m.group("cur_sym") or "").strip().upper()
            sigs.append(f"{sign}{cur}{m.group('num')}")
    return sigs


def _expand_raw_span(page_text: str, start: int, end: int) -> tuple[int, int]:
    """Expand a word span outward to capture attached digits, signs, ISO/symbol currency, parens, & trailing DR/OD/CR/-."""
    s = start
    prefix_chars = _CURRENCY_SYMBOLS + "+-" + _UNICODE_DASHES + "("
    # Capture leading thousands/decimal continuation (e.g. prevent "800.50" matching inside "31,800.50")
    while s > 0 and page_text[s - 1] in ".,":
        j = s - 1
        while j > 0 and page_text[j - 1].isdigit():
            j -= 1
        if j < s - 1:
            s = j
            continue
        break

    # Expand left across currency symbols, ISO 3-letter currency codes (e.g. -GBP / (GBP / JPY), signs & '('
    while s > 0:
        ch = page_text[s - 1]
        if ch in prefix_chars:
            s -= 1
            continue
        if ch in " \t":
            j = s - 1
            while j > 0 and page_text[j - 1] in " \t":
                j -= 1
            if j > 0 and page_text[j - 1] in prefix_chars:
                s = j - 1
                continue
            # Check for preceding 3-letter ISO currency code (e.g. "JPY 90,000.00", "-GBP 2,800.00", "(GBP 500.00)")
            if (
                j >= 3
                and page_text[s : s + 1]
                and (page_text[s].isdigit() or page_text[s] in ("+-" + _UNICODE_DASHES + _CURRENCY_SYMBOLS))
                and page_text[j - 3 : j].upper() in _ISO_CURRENCY_SET
                and (j == 3 or not page_text[j - 4].isalnum())
            ):
                s = j - 3
                continue
        break

    e = end
    # Capture trailing decimal/thousands continuation (e.g. prevent "£31,800" matching "£31,800.50")
    while e + 1 < len(page_text) and page_text[e] in ".," and page_text[e + 1].isdigit():
        e += 1
        while e < len(page_text) and page_text[e].isdigit():
            e += 1

    # Capture trailing minus sign attached or spaced after a number (e.g. "3,450.10-" or "1,200.00 -")
    if e > 0 and page_text[e - 1].isdigit() and (tm_m := _TRAILING_MINUS_RE.match(page_text[e:])):
        e += tm_m.end()

    # Capture trailing UK bank DR/OD/CR suffix (attached, spaced, parenthesized "(DR)", or next-line)
    if e > 0 and page_text[e - 1].isdigit() and (tm := _TRAILING_DRCR_RE.match(page_text[e:])):
        e += tm.end()

    # Include matching closing ')' for accounting negatives like (£2,500.00) or (GBP 500.00)
    if "(" in page_text[s:end]:
        k = e
        while k < len(page_text) and page_text[k] in " \t":
            k += 1
        if k < len(page_text) and page_text[k] == ")":
            e = k + 1
    return s, e


@dataclass(frozen=True)
class QuoteCheckResult:
    ok: bool
    error: str | None = None
    dropped_gaps: tuple[str, ...] = ()


def verify_quote_on_page(quote: str, page_text: str) -> QuoteCheckResult:
    """Verify `quote` exists verbatim on word boundaries in `page_text`, preserving signs/currency/negations."""
    raw_pieces = [p.strip() for p in re.split(r"\.\.\.|\u2026", quote) if normalize_text(p)]
    if not raw_pieces:
        return QuoteCheckResult(ok=False, error="empty quote")

    piece_word_lists = [_index_normalized(p)[0] for p in raw_pieces]
    if len(piece_word_lists) == 1 and len(piece_word_lists[0]) < 2 and len(" ".join(piece_word_lists[0])) < 6:
        return QuoteCheckResult(ok=False, error="quote is too short to verify (< 2 words)")
    if len(piece_word_lists) > 1 and any(len(pw) < 2 for pw in piece_word_lists):
        return QuoteCheckResult(ok=False, error="cut quote piece is too short to verify (< 2 words)")

    page_words, page_spans = _index_normalized(page_text)
    if not page_words:
        return QuoteCheckResult(ok=False, error="cited page has no extractable text")

    word_pos = 0
    matched_raw_spans: list[tuple[int, int]] = []
    matched_word_ranges: list[tuple[int, int]] = []

    for raw_piece, pw in zip(raw_pieces, piece_word_lists, strict=True):
        plen = len(pw)
        expected_sigs = _extract_value_signatures(raw_piece)
        found_word_idx: int | None = None
        found_raw: tuple[int, int] | None = None
        mismatch_reason: str | None = None

        for i in range(word_pos, len(page_words) - plen + 1):
            if page_words[i : i + plen] != pw:
                continue
            rs, re_ = _expand_raw_span(page_text, page_spans[i][0], page_spans[i + plen - 1][1])
            actual_sigs = _extract_value_signatures(page_text[rs:re_])
            if actual_sigs == expected_sigs:
                found_word_idx = i
                found_raw = (rs, re_)
                break
            mismatch_reason = (
                f"financial/date token mismatch on cited span: quote={expected_sigs} vs page={actual_sigs}"
            )

        if found_word_idx is None or found_raw is None:
            if mismatch_reason:
                return QuoteCheckResult(ok=False, error=mismatch_reason)
            return QuoteCheckResult(
                ok=False,
                error=f"quote piece not found on cited page: {' '.join(pw)[:60]}",
            )

        matched_word_ranges.append((found_word_idx, found_word_idx + plen))
        matched_raw_spans.append(found_raw)
        word_pos = found_word_idx + plen

    gaps: list[str] = []
    for idx in range(1, len(matched_raw_spans)):
        prev_raw_end = matched_raw_spans[idx - 1][1]
        cur_raw_start = matched_raw_spans[idx][0]
        raw_gap = page_text[prev_raw_end:cur_raw_start]
        norm_gap = " ".join(page_words[matched_word_ranges[idx - 1][1] : matched_word_ranges[idx][0]])
        gaps.append(norm_gap)
        if NEGATION_RE.search(norm_gap):
            return QuoteCheckResult(
                ok=False,
                error=f"ellipsis cut drops a negation word: ...{norm_gap[:60]}...",
                dropped_gaps=tuple(gaps),
            )
        if RAW_GAP_NEGATIVE_AMOUNT_RE.search(raw_gap):
            return QuoteCheckResult(
                ok=False,
                error=f"ellipsis cut drops a negative financial amount: ...{raw_gap.strip()[:60]}...",
                dropped_gaps=tuple(gaps),
            )

    return QuoteCheckResult(ok=True, dropped_gaps=tuple(gaps))


def extract_canonical_decimal_counts(text: str) -> Counter[Decimal]:
    """Extract multiset counts of signed Decimal amounts (quantized to 2dp) appearing in raw text."""
    counts: Counter[Decimal] = Counter()
    norm = _normalize_dashes(text)
    for m in _VALUE_TOKEN_RE.finditer(norm):
        if m.group("date") is not None:
            continue
        if m.group("p_num") is not None:
            raw_num = m.group("p_num")
            neg = True
        else:
            raw_num = m.group("num") or ""
            trail_drcr = (m.group("trail_drcr") or m.group("trail_drcr_p") or "").upper()
            sign1 = m.group("sign1") or ""
            sign2 = m.group("sign2") or ""
            # Avoid treating an empty table-cell dash ("SALARY - 2,100.00 3,500.00") as a negative sign
            sign = sign1 or sign2
            if sign == "-" and not m.group("cur_sym") and not m.group("cur_code"):
                span_text = m.group(0)
                if re.match(r"^[ \t]+-[ \t]+\d", span_text) and re.search(r"[A-Za-z0-9]$", norm[: m.start()]):
                    sign = ""
            neg = sign == "-" or bool((m.group("trail_minus") or "").strip()) or trail_drcr in ("DR", "OD")
        # Normalize grouping commas (handles UK 1,234.56 and Indian 50,00,000.00)
        cleaned = raw_num.replace(",", "")
        try:
            d = Decimal(cleaned)
        except InvalidOperation:
            continue
        if neg:
            d = -abs(d)
        counts[d.quantize(Decimal("0.01"))] += 1
    return counts


def extract_canonical_decimals(text: str) -> set[Decimal]:
    """Extract all signed Decimal amounts appearing in raw text (quantized to exact normalized values)."""
    found: set[Decimal] = set()
    for d in extract_canonical_decimal_counts(text):
        found.add(d.normalize())
        found.add(d)
    return found


def _safe_date(y: int, m: int, d: int) -> date | None:
    if y < 100:
        y = 2000 + y if y <= 69 else 1900 + y
    try:
        return date(y, m, d)
    except ValueError:
        return None


def extract_canonical_dates(text: str) -> set[date]:
    """Extract calendar dates across ISO, UK numeric (DD/MM/YYYY), and written UK/US month formats."""
    found: set[date] = set()
    norm = _normalize_dashes(text)
    for m in _ISO_DATE_RE.finditer(norm):
        if dt := _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3))):
            found.add(dt)
    for m in _DMY_DATE_RE.finditer(norm):
        d1, d2, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if dt := _safe_date(y, d2, d1):
            found.add(dt)
    for m in _TEXT_DMY_RE.finditer(norm):
        mon = _MONTH_MAP.get(m.group(2).lower())
        if mon and (dt := _safe_date(int(m.group(3)), mon, int(m.group(1)))):
            found.add(dt)
    for m in _TEXT_MDY_RE.finditer(norm):
        mon = _MONTH_MAP.get(m.group(1).lower())
        if mon and (dt := _safe_date(int(m.group(3)), mon, int(m.group(2)))):
            found.add(dt)
    return found


def extract_canonical_month_days(text: str) -> set[tuple[int, int]]:
    """Extract (month, day) pairs from yearless UK bank rows like '20 Jul', '20-Jul', 'July 20th'."""
    found: set[tuple[int, int]] = {(d.month, d.day) for d in extract_canonical_dates(text)}
    norm = _normalize_dashes(text)
    for m in _MONTH_DAY_DM_RE.finditer(norm):
        day = int(m.group(1))
        mon = _MONTH_MAP.get(m.group(2).lower())
        if mon and 1 <= day <= 31:
            found.add((mon, day))
    for m in _MONTH_DAY_MD_RE.finditer(norm):
        mon = _MONTH_MAP.get(m.group(1).lower())
        day = int(m.group(2))
        if mon and 1 <= day <= 31:
            found.add((mon, day))
    return found


def extract_canonical_years(text: str) -> set[int]:
    """Extract 4-digit calendar years present in text (from full dates or standalone YYYY tokens)."""
    years: set[int] = {d.year for d in extract_canonical_dates(text)}
    for m in _YEAR_4D_RE.finditer(_normalize_dashes(text)):
        years.add(int(m.group(1)))
    return years


def _extract_year_months(text: str) -> set[tuple[int, int]]:
    yms: set[tuple[int, int]] = {(d.year, d.month) for d in extract_canonical_dates(text)}
    norm = _normalize_dashes(text)
    for m in _PERIOD_YM_RE.finditer(norm):
        y, mo = int(m.group(1)), int(m.group(2))
        if 1900 <= y <= 2100 and 1 <= mo <= 12:
            yms.add((y, mo))
    for m in _PERIOD_MY_RE.finditer(norm):
        mo, y = int(m.group(1)), int(m.group(2))
        if 1900 <= y <= 2100 and 1 <= mo <= 12:
            yms.add((y, mo))
    for m in _PERIOD_MONTH_NAME_RE.finditer(norm):
        mo = _MONTH_MAP.get(m.group(1).lower())
        y = int(m.group(2))
        if mo and 1900 <= y <= 2100:
            yms.add((y, mo))
    return yms


def verify_payload_values_in_text(
    fact_type: str,
    payload: Mapping[str, Any],
    grounding_text: str,
    *,
    verbatim_quote: str = "",
    date_fallback_text: str | None = None,
    year_context_text: str | None = None,
) -> list[str]:
    """Verify critical numeric, period, and date fields in a fact payload appear verbatim in verified grounding text."""
    issues: list[str] = []
    if not grounding_text.strip():
        return [f"No verified grounding text available to bind '{fact_type}' payload values."]

    # For payslips, exclude YTD/cumulative lines from monthly gross/net grounding so YTD totals cannot be smuggled
    if fact_type == "payslip":
        filtered_lines = [
            ln for ln in grounding_text.splitlines() if not _YTD_LINE_RE.search(ln)
        ]
        numeric_grounding = "\n".join(filtered_lines) if filtered_lines else grounding_text
    else:
        numeric_grounding = grounding_text

    # Multiset counts prevent duplicating a single figure across two fields (e.g. gross=net=1200 when net is 1000)
    remaining_counts = extract_canonical_decimal_counts(numeric_grounding)
    quote_decimals = extract_canonical_decimal_counts(verbatim_quote) if verbatim_quote.strip() else Counter()
    quote_low = verbatim_quote.lower()

    primary_field = _PRIMARY_QUOTE_NUMERIC_FIELD.get(fact_type)
    for field_name in CRITICAL_NUMERIC_FIELDS.get(fact_type, ()):
        raw_val = payload.get(field_name)
        if raw_val in (None, ""):
            continue
        try:
            dval = Decimal(str(raw_val)).quantize(Decimal("0.01"))
        except InvalidOperation:
            issues.append(f"Payload field '{field_name}' ({raw_val!r}) is not a valid decimal.")
            continue

        # Primary single-amount facts must bind directly to verbatim_quote when a quote is provided
        if primary_field == field_name and verbatim_quote.strip() and quote_decimals[dval] <= 0:
            issues.append(
                f"Payload '{field_name}'={dval} does not appear in verified verbatim_quote."
            )
            continue

        # On payslips, if verbatim_quote explicitly labels "gross" or "net" with an amount, bind directly to it
        if fact_type == "payslip" and verbatim_quote.strip() and quote_decimals:
            if field_name == "gross" and "gross" in quote_low and not _YTD_LINE_RE.search(quote_low) and quote_decimals[dval] <= 0:
                issues.append(f"Payload 'gross'={dval} does not match the gross amount in verbatim_quote.")
                continue
            if field_name == "net" and "net" in quote_low and not _YTD_LINE_RE.search(quote_low) and quote_decimals[dval] <= 0:
                issues.append(f"Payload 'net'={dval} does not match the net amount in verbatim_quote.")
                continue

        if remaining_counts[dval] <= 0:
            issues.append(
                f"Payload '{field_name}'={dval} does not match any distinct amount in verified quote/cited lines."
            )
        else:
            remaining_counts[dval] -= 1

    dates_in_text = extract_canonical_dates(grounding_text)
    if date_fallback_text:
        dates_in_text |= extract_canonical_dates(date_fallback_text)
    grounded_month_days = extract_canonical_month_days(grounding_text)
    context_years = extract_canonical_years(year_context_text) if year_context_text else set()
    for field_name in CRITICAL_DATE_FIELDS.get(fact_type, ()):
        raw_val = payload.get(field_name)
        if raw_val in (None, ""):
            continue
        try:
            dt = date.fromisoformat(str(raw_val))
        except ValueError:
            issues.append(f"Payload date field '{field_name}' ({raw_val!r}) is not valid ISO YYYY-MM-DD.")
            continue
        yearless_match = (
            bool(context_years)
            and dt.year in context_years
            and (dt.month, dt.day) in grounded_month_days
        )
        if dt not in dates_in_text and not yearless_match:
            issues.append(
                f"Payload date '{field_name}'={dt.isoformat()} not found in verified quote/cited lines."
            )

    if fact_type == "payslip":
        raw_period = str(payload.get("period") or "").strip()
        if m_per := re.fullmatch(r"(\d{4})-(\d{2})", raw_period):
            expected_ym = (int(m_per.group(1)), int(m_per.group(2)))
            yms_in_text = _extract_year_months(grounding_text)
            if expected_ym not in yms_in_text:
                issues.append(
                    f"Payload period '{raw_period}' not grounded in verified quote/cited lines."
                )

    return issues


def _luhn_valid(digits: str) -> bool:
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        d = ord(ch) - 48
        if idx % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _redact_card_match(m: re.Match[str]) -> str:
    raw = m.group(0)
    digits = re.sub(r"\D", "", raw)
    if _luhn_valid(digits):
        return f"****-****-****-{digits[-4:]}"
    return raw


def _redact_iban_match(m: re.Match[str]) -> str:
    compact = re.sub(r"[\s-]+", "", m.group(0))
    if 15 <= len(compact) <= 34 and sum(ch.isdigit() for ch in compact) >= 6:
        return "[REDACTED-IBAN]"
    return m.group(0)


def _redact_labeled_account(m: re.Match[str]) -> str:
    prefix, raw_digits = m.group(1), m.group(2)
    digits = re.sub(r"\D", "", raw_digits)
    if len(digits) < 6:
        return m.group(0)
    if len(digits) <= 7:
        return f"{prefix}****"
    return f"{prefix}****{digits[-4:]}"


def _redact_postcode_match(m: re.Match[str]) -> str:
    raw = m.group(0)
    # Never corrupt lowercase English ordinals like "E1 1st", "B2 3rd", "A1 2nd"
    if _ORDINAL_INWARD_RE.search(raw):
        return raw
    return "[REDACTED-POSTCODE]"


def _redact_uk_phone_match(m: re.Match[str]) -> str:
    raw = m.group(0)
    digits = re.sub(r"\D", "", raw)
    if digits.startswith("0044"):
        nat = digits[4:]
    elif digits.startswith("44"):
        nat = digits[2:]
    else:
        nat = digits
    nat = nat.removeprefix("0")
    # Valid UK national significant numbers are 9 or 10 digits starting with 1, 2, 3, or 7
    if len(nat) in (9, 10) and nat[:1] in ("1", "2", "3", "7"):
        return "[REDACTED-PHONE]"
    return raw


def _redact_bare_sort_code(text: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        p1, sep, p2 = int(m.group(1)), m.group(2), int(m.group(3))
        prefix = text[max(0, m.start() - 32) : m.start()]
        # Preserve DD-MM-YY / DD/MM/YY calendar dates unless explicitly preceded by bank/sort-code context
        looks_like_dmy_date = 1 <= p1 <= 31 and 1 <= p2 <= 12
        if sep in ("-", "/") and looks_like_dmy_date and (
            _DATE_CONTEXT_PREFIX_RE.search(prefix) or not _SORT_CODE_CONTEXT_PREFIX_RE.search(prefix)
        ):
            return m.group(0)
        return "**-**-**"

    return UK_BARE_SORT_CODE_RE.sub(_repl, text)


def _expand_entity_redaction_terms(extra_terms: list[str]) -> list[str]:
    """Include raw entity strings plus their slug/underscore/hyphen variants so no entity keys leak."""
    expanded: set[str] = set()
    for raw in extra_terms:
        t = str(raw or "").strip()
        if len(t) < 3:
            continue
        expanded.add(t)
        slug = re.sub(r"[^a-z0-9]+", "_", t.lower()).strip("_")
        if len(slug) >= 3:
            expanded.add(slug)
            expanded.add(f"emp_{slug}")
            expanded.add(slug.replace("_", "-"))
        # Also catch underscored versions of case_ref / multi-word names (e.g. Patel_Priya_FLRM_2026)
        spaced_words = [w for w in re.split(r"[\s_\-]+", t) if len(w) >= 3]
        if len(spaced_words) >= 2:
            expanded.add("_".join(spaced_words))
            expanded.add("-".join(spaced_words))
    return sorted(expanded, key=len, reverse=True)


def redact_uk_pii(text: str, extra_terms: list[str] | None = None) -> str:
    """Mask IBANs, NI numbers, UAN/BRPs, DOBs, passports, cards, accounts/roll/sort codes, addresses, postcodes, emails & phones."""
    out = ISO_IBAN_RE.sub(_redact_iban_match, text)
    out = UK_NINO_RE.sub("[REDACTED-NI]", out)
    out = UKVI_UAN_RE.sub("[REDACTED-UAN]", out)
    out = UK_BRP_LABELED_RE.sub(r"\1[REDACTED-BRP]", out)
    out = UK_BRP_BARE_RE.sub("[REDACTED-BRP]", out)
    out = UK_DOB_LABELED_RE.sub(r"\1[REDACTED-DOB]", out)
    out = UK_PASSPORT_LABEL_RE.sub(r"\1[REDACTED-PASSPORT]", out)
    out = UK_ROLL_NUMBER_RE.sub(r"\1[REDACTED-ROLL]", out)
    out = UK_LABELED_ACCOUNT_RE.sub(_redact_labeled_account, out)
    out = UK_LABELED_SORT_CODE_RE.sub(r"\1**-**-**", out)
    out = UK_SORT_AND_BARE_ACCOUNT_RE.sub(r"**-**-** ****\6", out)
    out = _CARD_CANDIDATE_RE.sub(_redact_card_match, out)
    out = _redact_bare_sort_code(out)
    out = EMAIL_RE.sub("[REDACTED-EMAIL]", out)
    out = UK_POSTCODE_RE.sub(_redact_postcode_match, out)
    out = UK_PHONE_CANDIDATE_RE.sub(_redact_uk_phone_match, out)
    out = UK_STREET_ADDRESS_RE.sub("[REDACTED-ADDRESS]", out)
    if extra_terms:
        for term in _expand_entity_redaction_terms(extra_terms):
            out = re.sub(re.escape(term), "[REDACTED-ENTITY]", out, flags=re.IGNORECASE)
    return out
