"""Local Zero-AGPL PDF & Image Processor (`sandbox_cli.py`).

Pure-Python local processing using commercially permissive libraries only:
- filetype (MIT): magic-byte validation
- pikepdf (MPL-2.0): RAM-only password unlock, strip active scripting/metadata, <5 MB split
- pypdfium2 (Apache-2.0) + Pillow (MIT-CMU): on-demand page PNGs, EXIF strip & zoomed proof crops
- pdfplumber (MIT, pdfminer.six >= 20251107): CropBox-aligned digital text + normalized bboxes
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import re
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import filetype
import pdfplumber
import pikepdf
import pypdfium2 as pdfium
from PIL import Image, ImageOps

# Silence harmless pdfminer FontBBox stderr spam on older PDFs
logging.getLogger("pdfminer").setLevel(logging.ERROR)

ALLOWED_MIME_TYPES = {"application/pdf", "image/jpeg", "image/png"}

MAX_RENDER_DIM_PX = 4096
MAX_TOTAL_DECOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MB per PDF anti-flate-bomb cap (LOW-02)
_UNSAFE_BOOKMARK_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\ufdd0-\ufdef\ufffe\uffff]")

# Active/scripting keys scrubbed BEFORE flatten_annotations() so signatures/stamps survive flattening (HIGH-09)
PRE_FLATTEN_DANGEROUS_KEYS = (
    "/JS",
    "/JavaScript",
    "/OpenAction",
    "/AA",
    "/Launch",
    "/EmbeddedFiles",
    "/EF",
    "/Filespec",
    "/RichMedia",
    "/XFA",
    "/AF",
    "/SubmitForm",
    "/ImportData",
    "/GoToR",
    "/GoToE",
    "/URI",
    "/Metadata",
    "/PieceInfo",
)
DANGEROUS_PDF_KEYS = (*PRE_FLATTEN_DANGEROUS_KEYS, "/AcroForm")
DANGEROUS_ACTION_TYPES = frozenset({
    "/JavaScript",
    "/Launch",
    "/SubmitForm",
    "/ImportData",
    "/GoToR",
    "/GoToE",
    "/URI",
})


class SandboxValidationError(ValueError):
    """Raised when a file is empty, corrupted, or not a PDF/JPEG/PNG."""


class PasswordProtectedPDFError(SandboxValidationError):
    """Raised cleanly when a UK bank statement PDF requires an unlock password."""


@dataclass(frozen=True)
class NormalizedLine:
    line_id: str
    page_num: int
    text: str
    # Normalized 0..1 coordinates relative to visible CropBox (immune to DPI/Rotate drift)
    bbox_norm: tuple[float, float, float, float]


@dataclass(frozen=True)
class SanitizedPageResult:
    page_num: int
    width_px: int
    height_px: int
    png_path: Path | None
    lines: list[NormalizedLine]
    needs_ocr: bool
    has_embedded_images: bool = False


def validate_magic_bytes(data: bytes) -> str:
    if not data:
        raise SandboxValidationError("File is empty.")
    kind = filetype.guess(data)
    if kind is None or kind.mime not in ALLOWED_MIME_TYPES:
        detected = kind.mime if kind else "unknown"
        raise SandboxValidationError(f"Unsupported file type (magic bytes): {detected}")
    return kind.mime


def _is_unsafe_action(obj: Any) -> bool:
    if not isinstance(obj, pikepdf.Dictionary):
        return False
    act_type = str(obj.get("/S", ""))
    return act_type in DANGEROUS_ACTION_TYPES or "/JS" in obj or "/JavaScript" in obj


def _strip_jpeg_exif_segments(raw_jpeg: bytes) -> bytes:
    """Losslessly remove EXIF/GPS/XMP (APP1), IPTC (APP13), and COM markers from a JPEG stream (MED-08)."""
    if len(raw_jpeg) < 4 or raw_jpeg[:2] != b"\xff\xd8":
        return raw_jpeg
    out = bytearray(b"\xff\xd8")
    i = 2
    n = len(raw_jpeg)
    # Markers to drop: APP1 (0xE1: EXIF/GPS/XMP), APP12 (0xEC), APP13 (0xED: IPTC/Photoshop), COM (0xFE)
    drop_markers = {0xE1, 0xEC, 0xED, 0xFE}
    while i < n:
        if raw_jpeg[i] != 0xFF:
            # Unexpected non-marker data: bail safely and return original
            return raw_jpeg
        while i < n and raw_jpeg[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = raw_jpeg[i]
        i += 1
        # Start of Scan (0xDA) or End of Image (0xD9): copy remainder verbatim
        if marker == 0xDA:
            out.extend(b"\xff\xda")
            out.extend(raw_jpeg[i:])
            return bytes(out)
        if marker == 0xD9:
            out.extend(b"\xff\xd9")
            return bytes(out)
        # Standalone markers without length (RST0..RST7, TEM)
        if marker == 0x01 or (0xD0 <= marker <= 0xD7):
            out.extend(bytes((0xFF, marker)))
            continue
        if i + 2 > n:
            return raw_jpeg
        seg_len = int.from_bytes(raw_jpeg[i : i + 2], "big")
        if seg_len < 2 or i + seg_len > n:
            return raw_jpeg
        if marker not in drop_markers:
            out.extend(bytes((0xFF, marker)))
            out.extend(raw_jpeg[i : i + seg_len])
        i += seg_len
    return bytes(out)


def _normalize_filter_names(filt: Any) -> list[str]:
    if filt is None:
        return []
    if isinstance(filt, pikepdf.Array):
        return [str(f) for f in filt]
    return [str(filt)]


def _bounded_inflate(data: bytes, max_bytes: int, limit_mb: int) -> bytes:
    decomp = zlib.decompressobj()
    chunk = decomp.decompress(data, max_bytes + 1)
    if len(chunk) > max_bytes or decomp.unconsumed_tail:
        raise SandboxValidationError(
            f"PDF decompressed stream size exceeds safety limit ({limit_mb} MB)."
        )
    return chunk


def _check_flate_bomb(pdf: pikepdf.Pdf, max_total_bytes: int = MAX_TOTAL_DECOMPRESSED_BYTES) -> None:
    """Reject flate-bomb PDFs including filter arrays & stacked FlateDecode chains (LOW-02 / RT-HIGH-03)."""
    total_inflated = 0
    seen_objgens: set[tuple[int, int]] = set()
    limit_mb = max_total_bytes // (1024 * 1024)
    for obj in pdf.objects:
        if not isinstance(obj, pikepdf.Stream):
            continue
        objgen = getattr(obj, "objgen", (0, 0))
        if objgen != (0, 0):
            if objgen in seen_objgens:
                continue
            seen_objgens.add(objgen)
        filters = _normalize_filter_names(obj.stream_dict.get("/Filter"))
        if "/FlateDecode" not in filters:
            continue
        if len(filters) > 6:
            raise SandboxValidationError(f"PDF stream has excessive filter chain depth ({len(filters)}).")
        try:
            data = obj.read_raw_bytes()
        except (pikepdf.PdfError, ValueError, RuntimeError):
            continue
        for fname in filters:
            remaining = max_total_bytes - total_inflated
            if remaining <= 0:
                raise SandboxValidationError(
                    f"PDF decompressed stream size exceeds safety limit ({limit_mb} MB)."
                )
            if fname == "/ASCII85Decode":
                try:
                    data = base64.a85decode(data, adobe=True)
                except ValueError:
                    break
            elif fname == "/ASCIIHexDecode":
                try:
                    hex_clean = data.split(b">", 1)[0].translate(None, b" \t\r\n\f\x00")
                    if len(hex_clean) % 2 == 1:
                        hex_clean += b"0"
                    data = bytes.fromhex(hex_clean.decode("ascii"))
                except ValueError:
                    break
            elif fname == "/FlateDecode":
                try:
                    data = _bounded_inflate(data, remaining, limit_mb)
                    total_inflated += len(data)
                except zlib.error:
                    # Non-standard predictor/stream: stop checking further layers on this stream
                    break
            else:
                break


def _scrub_keys_pass(pdf: pikepdf.Pdf, keys_to_strip: tuple[str, ...]) -> list[str]:
    stripped_keys: list[str] = []
    seen_objgens: set[tuple[int, int]] = set()
    stack: list[Any] = [pdf.Root, *list(pdf.objects)]

    while stack:
        cur = stack.pop()
        if not isinstance(cur, pikepdf.Object):
            continue
        objgen = getattr(cur, "objgen", (0, 0))
        if objgen != (0, 0):
            if objgen in seen_objgens:
                continue
            seen_objgens.add(objgen)

        if isinstance(cur, pikepdf.Stream):
            cur = cur.stream_dict

        if isinstance(cur, pikepdf.Dictionary):
            for key in keys_to_strip:
                if key in cur:
                    del cur[key]
                    stripped_keys.append(key)
            for act_key in ("/A", "/Next"):
                if act_key in cur:
                    act_val = cur[act_key]
                    if _is_unsafe_action(act_val):
                        act_type = str(act_val.get("/S", ""))
                        del cur[act_key]
                        stripped_keys.append(f"{act_key}:{act_type or 'unsafe'}")
                    elif isinstance(act_val, pikepdf.Array):
                        kept = [item for item in act_val if not _is_unsafe_action(item)]
                        if len(kept) != len(act_val):
                            stripped_keys.append(f"{act_key}:unsafe_array_item")
                            if kept:
                                cur[act_key] = pikepdf.Array(kept)
                            else:
                                del cur[act_key]
            for k in list(cur.keys()):
                val = cur[k]
                if isinstance(val, (pikepdf.Dictionary, pikepdf.Array, pikepdf.Stream)):
                    stack.append(val)
        elif isinstance(cur, pikepdf.Array):
            for item in cur:
                if isinstance(item, (pikepdf.Dictionary, pikepdf.Array, pikepdf.Stream)):
                    stack.append(item)
    return stripped_keys


def _scrub_pdf_tree(pdf: pikepdf.Pdf) -> list[str]:
    """Cycle-safe scrub: strip scripts/actions, flatten visual Fill & Sign stamps, strip EXIF/metadata & AcroForm."""
    # Pass 1: Remove dangerous actions/scripts/files BEFORE flattening so no active triggers survive
    stripped_keys = _scrub_keys_pass(pdf, PRE_FLATTEN_DANGEROUS_KEYS)

    # Pass 2 (HIGH-09 / RT-MED-05): Generate appearances for /NeedAppearances AcroForm /V values, then flatten into page streams!
    had_acroform = "/AcroForm" in pdf.Root
    had_annots = any("/Annots" in page for page in pdf.pages)
    if had_acroform or had_annots:
        try:
            if had_acroform:
                pdf.generate_appearance_streams()
            pdf.flatten_annotations("all")
            if had_acroform:
                stripped_keys.append("/AcroForm")
            if had_annots:
                stripped_keys.append("page/Annots:flattened")
        except pikepdf.PdfError:
            pass

    # Pass 3: Remove AcroForm and any residual non-visual/unflattened annotations + metadata + docinfo
    stripped_keys.extend(_scrub_keys_pass(pdf, DANGEROUS_PDF_KEYS))

    for page in pdf.pages:
        if "/Annots" in page:
            del page["/Annots"]
            stripped_keys.append("page/Annots")
        if "/Metadata" in page:
            del page["/Metadata"]
            stripped_keys.append("page/Metadata")

    # Pass 4 (MED-08 / RT-HIGH-04): Strip EXIF/GPS/XMP metadata from embedded JPEG streams (/DCTDecode, [/DCTDecode], [/FlateDecode /DCTDecode])
    # while preserving /DecodeParms (e.g. CMYK /ColorTransform)
    for obj in list(pdf.objects):
        if not isinstance(obj, pikepdf.Stream):
            continue
        sd = obj.stream_dict
        if str(sd.get("/Subtype", "")) != "/Image":
            continue
        filters = _normalize_filter_names(sd.get("/Filter"))
        if filters == ["/DCTDecode"]:
            try:
                old_parms = sd.get("/DecodeParms")
                raw_jpg = obj.read_raw_bytes()
                cleaned_jpg = _strip_jpeg_exif_segments(raw_jpg)
                if len(cleaned_jpg) < len(raw_jpg):
                    obj.write(cleaned_jpg, filter=pikepdf.Name.DCTDecode)
                    if old_parms is not None:
                        obj.stream_dict["/DecodeParms"] = old_parms
                    stripped_keys.append("/Image:EXIF")
            except (pikepdf.PdfError, ValueError, RuntimeError):
                continue
        elif filters == ["/FlateDecode", "/DCTDecode"]:
            try:
                old_parms = sd.get("/DecodeParms")
                raw_flate = obj.read_raw_bytes()
                raw_jpg = _bounded_inflate(
                    raw_flate, MAX_TOTAL_DECOMPRESSED_BYTES, MAX_TOTAL_DECOMPRESSED_BYTES // (1024 * 1024)
                )
                cleaned_jpg = _strip_jpeg_exif_segments(raw_jpg)
                if len(cleaned_jpg) < len(raw_jpg):
                    recompressed = zlib.compress(cleaned_jpg)
                    obj.write(
                        recompressed,
                        filter=pikepdf.Array([pikepdf.Name.FlateDecode, pikepdf.Name.DCTDecode]),
                    )
                    if old_parms is not None:
                        obj.stream_dict["/DecodeParms"] = old_parms
                    stripped_keys.append("/Image:EXIF")
            except (pikepdf.PdfError, SandboxValidationError, zlib.error, ValueError, RuntimeError):
                continue

    if "/Metadata" in pdf.Root:
        del pdf.Root["/Metadata"]
        stripped_keys.append("/Metadata")
    if pdf.docinfo:
        for info_key in list(pdf.docinfo.keys()):
            del pdf.docinfo[info_key]
        stripped_keys.append("/Info")

    return sorted(set(stripped_keys))


def sanitize_pdf_bytes(
    raw: bytes,
    password: str | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Unlock (if password given), check flate-bomb limits, flatten visual stamps, and strip active content in RAM."""
    mime = validate_magic_bytes(raw)
    if mime != "application/pdf":
        raise SandboxValidationError(f"Expected PDF, got {mime}")

    sha256 = hashlib.sha256(raw).hexdigest()
    try:
        pdf = pikepdf.open(io.BytesIO(raw), password=password or "")
    except pikepdf.PasswordError as exc:
        raise PasswordProtectedPDFError("PDF is password-protected; unlock required") from exc
    except pikepdf.PdfError as exc:
        raise SandboxValidationError(f"Invalid or corrupted PDF: {exc}") from exc

    out_buf = io.BytesIO()
    try:
        with pdf:
            page_count = len(pdf.pages)
            if page_count == 0:
                raise SandboxValidationError("PDF contains 0 pages.")
            _check_flate_bomb(pdf)
            stripped_keys = _scrub_pdf_tree(pdf)
            pdf.save(out_buf)
    except SandboxValidationError:
        raise
    except pikepdf.PdfError as exc:
        raise SandboxValidationError(f"Failed to sanitize PDF: {exc}") from exc

    return out_buf.getvalue(), {
        "sha256": sha256,
        "page_count": page_count,
        "stripped_keys": stripped_keys,
    }


def sanitize_pdf(
    input_path: Path,
    output_path: Path,
    password: str | None = None,
) -> dict[str, Any]:
    """Read a local PDF, scrub active content/metadata, and write the cleaned copy."""
    if not input_path.is_file():
        raise SandboxValidationError(f"Input file does not exist: {input_path}")
    cleaned_bytes, meta = sanitize_pdf_bytes(input_path.read_bytes(), password=password)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(cleaned_bytes)
    return meta


def flatten_to_rgb(img: Image.Image) -> Image.Image:
    """Scale 16-bit/32-bit/float grayscale cleanly (MED-12) and composite transparent images onto white before RGB conversion."""
    if img.mode.startswith("I;16"):
        # Properly scale 16-bit 0..65535 luminance to 8-bit 0..255 instead of Pillow clamping >255 to white!
        img = img.convert("I").point(lambda v: v * (1.0 / 257.0)).convert("L")
    elif img.mode == "I":
        lo, hi = img.getextrema()
        if 0 <= lo and hi <= 255:
            img = img.convert("L")
        elif 0 <= lo and hi <= 65535:
            img = img.point(lambda v: v * (1.0 / 257.0)).convert("L")
        else:
            span = float(hi - lo) if hi > lo else 1.0
            img = img.point(lambda v: (v - lo) * (255.0 / span)).convert("L")
    elif img.mode == "F":
        extrema = img.getextrema()
        lo, hi = float(extrema[0]), float(extrema[1])
        span = (hi - lo) if hi > lo else 1.0
        img = img.point(lambda v: (v - lo) * (255.0 / span)).convert("L")
    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    if has_alpha:
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(bg, rgba).convert("RGB")
    return img.convert("RGB")


def sanitize_image(input_path: Path, output_path: Path) -> dict[str, Any]:
    """Validate JPEG/PNG, bake EXIF orientation, composite transparency cleanly, strip metadata, and save."""
    if not input_path.is_file():
        raise SandboxValidationError(f"Input file does not exist: {input_path}")
    raw = input_path.read_bytes()
    mime = validate_magic_bytes(raw)
    if mime not in {"image/jpeg", "image/png"}:
        raise SandboxValidationError(f"Expected JPEG/PNG image, got {mime}")

    sha256 = hashlib.sha256(raw).hexdigest()
    try:
        with Image.open(io.BytesIO(raw)) as src:
            transposed = ImageOps.exif_transpose(src)
            save_as_jpeg = output_path.suffix.lower() in {".jpg", ".jpeg"}
            converted = flatten_to_rgb(transposed)
            clean = Image.frombytes(converted.mode, converted.size, converted.tobytes())
            output_path.parent.mkdir(parents=True, exist_ok=True)
            if save_as_jpeg:
                clean.save(output_path, format="JPEG", quality=92)
            else:
                clean.save(output_path, format="PNG")
            width_px, height_px = clean.size
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise SandboxValidationError(f"Invalid image: {exc}") from exc

    return {
        "sha256": sha256,
        "mime": mime,
        "width_px": width_px,
        "height_px": height_px,
        "needs_ocr": True,
    }


def _group_words_into_lines(
    words: list[dict[str, Any]],
    page_num: int,
    page_w: float,
    page_h: float,
    origin_x: float = 0.0,
    origin_y: float = 0.0,
    y_tolerance: float = 3.5,
) -> list[NormalizedLine]:
    if not words or page_w <= 0 or page_h <= 0:
        return []
    sorted_words = sorted(words, key=lambda w: (round(w["top"] / y_tolerance), w["x0"]))
    buckets: list[list[dict[str, Any]]] = []
    for w in sorted_words:
        if not buckets or abs(w["top"] - buckets[-1][0]["top"]) > y_tolerance:
            buckets.append([w])
        else:
            buckets[-1].append(w)

    lines: list[NormalizedLine] = []
    for idx, bucket in enumerate(buckets, start=1):
        bucket.sort(key=lambda w: w["x0"])
        text = " ".join(w["text"] for w in bucket).strip()
        if not text:
            continue
        x0 = max(0.0, min(1.0, (min(w["x0"] for w in bucket) - origin_x) / page_w))
        y0 = max(0.0, min(1.0, (min(w["top"] for w in bucket) - origin_y) / page_h))
        x1 = max(0.0, min(1.0, (max(w["x1"] for w in bucket) - origin_x) / page_w))
        y1 = max(0.0, min(1.0, (max(w["bottom"] for w in bucket) - origin_y) / page_h))
        lines.append(
            NormalizedLine(
                line_id=f"p{page_num}:L{idx:03d}",
                page_num=page_num,
                text=text,
                bbox_norm=(round(x0, 5), round(y0, 5), round(x1, 5), round(y1, 5)),
            )
        )
    return lines


def _clamped_render_scale(pdfium_page: Any, target_dpi: int) -> float:
    """Compute pdfium render scale clamped to MAX_RENDER_DIM_PX to prevent OOM on giant MediaBoxes."""
    scale = target_dpi / 72.0
    w_pt, h_pt = pdfium_page.get_size()
    max_pt = max(float(w_pt), float(h_pt), 1.0)
    if max_pt * scale > MAX_RENDER_DIM_PX:
        scale = MAX_RENDER_DIM_PX / max_pt
    return max(0.05, scale)


def _rotated_visible_cropbox(p_page: Any) -> tuple[float, float, float, float]:
    """Map raw PDF (MediaBox ∩ CropBox) through /Rotate (0/90/180/270) into pdfplumber top-down coords."""
    raw_mb = [float(v) for v in p_page.page_obj.mediabox]
    raw_cb = [float(v) for v in (p_page.page_obj.cropbox or p_page.page_obj.mediabox)]
    mx0, my0, mx1, my1 = min(raw_mb[0], raw_mb[2]), min(raw_mb[1], raw_mb[3]), max(raw_mb[0], raw_mb[2]), max(raw_mb[1], raw_mb[3])
    cx0, cy0, cx1, cy1 = min(raw_cb[0], raw_cb[2]), min(raw_cb[1], raw_cb[3]), max(raw_cb[0], raw_cb[2]), max(raw_cb[1], raw_cb[3])
    rx0, ry0, rx1, ry1 = max(mx0, cx0), max(my0, cy0), min(mx1, cx1), min(my1, cy1)
    if rx1 <= rx0 or ry1 <= ry0:
        return tuple(float(v) for v in p_page.bbox)

    mw = mx1 - mx0
    mh = my1 - my0
    dx0, dy0, dx1, dy1 = rx0 - mx0, ry0 - my0, rx1 - mx0, ry1 - my0
    rot = int(getattr(p_page, "rotation", 0) or 0) % 360
    bx0, by0 = float(p_page.bbox[0]), float(p_page.bbox[1])

    if rot == 90:
        u0, v0, u1, v1 = dy0, dx0, dy1, dx1
    elif rot == 180:
        u0, v0, u1, v1 = mw - dx1, dy0, mw - dx0, dy1
    elif rot == 270:
        u0, v0, u1, v1 = mh - dy1, mw - dx1, mh - dy0, mw - dx0
    else:
        u0, v0, u1, v1 = dx0, mh - dy1, dx1, mh - dy0

    return (bx0 + u0, by0 + v0, bx0 + u1, by0 + v1)


def render_page_png(
    sanitized_pdf_path: Path,
    page_num: int,
    out_path: Path,
    dpi: int = 150,
) -> Path:
    """Render a single 1-indexed PDF page to PNG on demand (used for zoomed proof crops & scans)."""
    if page_num < 1:
        raise SandboxValidationError(f"Invalid page number: {page_num}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        pdf_doc = pdfium.PdfDocument(str(sanitized_pdf_path))
    except pdfium.PdfiumError as exc:
        raise SandboxValidationError(f"Failed to open PDF for rendering: {exc}") from exc
    try:
        if page_num > len(pdf_doc):
            raise SandboxValidationError(f"Page {page_num} exceeds PDF page count ({len(pdf_doc)}).")
        page = pdf_doc[page_num - 1]
        try:
            scale = _clamped_render_scale(page, dpi)
            bitmap = page.render(scale=scale)
            pil_img = bitmap.to_pil()
            pil_img.save(out_path, format="PNG")
        finally:
            page.close()
    except pdfium.PdfiumError as exc:
        raise SandboxValidationError(f"Failed to render page {page_num}: {exc}") from exc
    finally:
        pdf_doc.close()
    return out_path


def extract_pages_and_render(
    sanitized_pdf_path: Path,
    pages_out_dir: Path,
    dpi: int = 150,
    min_digital_chars: int = 25,
    page_start: int = 1,
    page_end: int | None = None,
    render_all_pages: bool = False,
) -> list[SanitizedPageResult]:
    """Extract CropBox-aligned digital lines via pdfplumber; render PNGs lazily (scans or when requested)."""
    if page_start < 1 or (page_end is not None and page_end < page_start):
        raise SandboxValidationError(f"Invalid page range: {page_start}..{page_end}")

    pages_out_dir.mkdir(parents=True, exist_ok=True)
    scale = dpi / 72.0
    results: list[SanitizedPageResult] = []
    pdf_doc: pdfium.PdfDocument | None = None

    try:
        with pdfplumber.open(str(sanitized_pdf_path)) as plumber_pdf:
            total_pages = len(plumber_pdf.pages)
            stop_idx = min(total_pages, page_end) if page_end is not None else total_pages
            for idx in range(page_start - 1, stop_idx):
                page_num = idx + 1
                p_page = plumber_pdf.pages[idx]
                view = p_page
                try:
                    vis_bbox = _rotated_visible_cropbox(p_page)
                    cur_bbox = tuple(float(v) for v in p_page.bbox)
                    if vis_bbox != cur_bbox and vis_bbox[2] > vis_bbox[0] and vis_bbox[3] > vis_bbox[1]:
                        view = p_page.crop(vis_bbox, strict=False)

                    view_w = float(view.width)
                    view_h = float(view.height)
                    page_area = view_w * view_h
                    has_embedded_images = False
                    if page_area > 0:
                        vx0, vy0, vx1, vy1 = (float(v) for v in view.bbox)
                        total_im_area = 0.0
                        for im in view.images:
                            ix0 = max(vx0, float(im.get("x0", vx0)))
                            iy0 = max(vy0, float(im.get("top", vy0)))
                            ix1 = min(vx1, float(im.get("x1", vx0)))
                            iy1 = min(vy1, float(im.get("bottom", vy0)))
                            if ix1 > ix0 and iy1 > iy0:
                                total_im_area += (ix1 - ix0) * (iy1 - iy0)
                        if (total_im_area / page_area) >= 0.15:
                            has_embedded_images = True
                    words = view.extract_words(keep_blank_chars=False, use_text_flow=False)
                    lines = _group_words_into_lines(
                        words=words,
                        page_num=page_num,
                        page_w=view_w,
                        page_h=view_h,
                        origin_x=float(view.bbox[0]),
                        origin_y=float(view.bbox[1]),
                    )
                finally:
                    if view is not p_page:
                        view.flush_cache()
                    p_page.close()

                total_chars = sum(len(line.text) for line in lines)
                needs_ocr = total_chars < min_digital_chars

                png_path: Path | None = None
                w_px = max(1, round(view_w * scale))
                h_px = max(1, round(view_h * scale))
                if render_all_pages or needs_ocr or has_embedded_images:
                    if pdf_doc is None:
                        pdf_doc = pdfium.PdfDocument(str(sanitized_pdf_path))
                    pdfium_page = pdf_doc[idx]
                    try:
                        p_scale = _clamped_render_scale(pdfium_page, dpi)
                        bitmap = pdfium_page.render(scale=p_scale)
                        pil_img = bitmap.to_pil()
                        png_path = pages_out_dir / f"page_{page_num:04d}.png"
                        pil_img.save(png_path, format="PNG")
                        w_px, h_px = pil_img.size
                    finally:
                        pdfium_page.close()

                results.append(
                    SanitizedPageResult(
                        page_num=page_num,
                        width_px=w_px,
                        height_px=h_px,
                        png_path=png_path,
                        lines=lines,
                        needs_ocr=needs_ocr,
                        has_embedded_images=has_embedded_images,
                    )
                )
    except SandboxValidationError:
        raise
    except Exception as exc:
        raise SandboxValidationError(f"PDF text/page extraction failed: {exc}") from exc
    finally:
        if pdf_doc is not None:
            pdf_doc.close()

    return results


def crop_proof_strip(
    page_png_path: Path,
    bbox_norm: tuple[float, float, float, float],
    crop_out_path: Path,
    pad_px: int = 15,
) -> Path:
    """Slice a zoomed PNG proof strip from a normalized 0..1 bbox."""
    with Image.open(page_png_path) as img:
        w, h = img.size
        x0 = max(0, int(bbox_norm[0] * w) - pad_px)
        y0 = max(0, int(bbox_norm[1] * h) - pad_px)
        x1 = min(w, int(bbox_norm[2] * w) + pad_px)
        y1 = min(h, int(bbox_norm[3] * h) + pad_px)
        cropped = img.crop((x0, y0, max(x0 + 1, x1), max(y0 + 1, y1)))
        crop_out_path.parent.mkdir(parents=True, exist_ok=True)
        cropped.save(crop_out_path, format="PNG")
    return crop_out_path


def _clean_bookmark_label(label: str) -> str:
    safe = _UNSAFE_BOOKMARK_RE.sub("", str(label or ""))
    return " ".join(safe.replace("\r", " ").replace("\n", " ").replace("\t", " ").split()) or "Document"


def _downscale_single_page_pdf(src_pdf_path: Path, page_index: int, target_max_bytes: int) -> bytes | None:
    """Re-render an oversized single PDF page to stepped-down JPEG PDF so large scans fit VFS/UKVCAS caps (MED-03)."""
    try:
        pdf_doc = pdfium.PdfDocument(str(src_pdf_path))
    except (pdfium.PdfiumError, OSError, ValueError):
        return None
    try:
        if page_index < 0 or page_index >= len(pdf_doc):
            return None
        page = pdf_doc[page_index]
        try:
            for dpi, quality in ((150, 82), (130, 72), (110, 62), (96, 52), (72, 42)):
                scale = _clamped_render_scale(page, dpi)
                bitmap = page.render(scale=scale)
                pil_img = flatten_to_rgb(bitmap.to_pil())
                buf = io.BytesIO()
                pil_img.save(buf, format="PDF", resolution=float(dpi), quality=quality)
                candidate = buf.getvalue()
                if len(candidate) <= target_max_bytes:
                    return candidate
        finally:
            page.close()
    except (pdfium.PdfiumError, OSError, ValueError):
        return None
    finally:
        pdf_doc.close()
    return None


def build_split_ukvi_bundle(
    pdf_items: list[tuple[str, Path]],
    out_dir: Path,
    max_part_bytes: int = int(4.5 * 1024 * 1024),
) -> list[Path]:
    """Merge bookmarked PDFs and split under VFS 5 MB / TLScontact UKVCAS 6 MB (including page-level split)."""
    if max_part_bytes <= 0:
        raise SandboxValidationError("max_part_bytes must be positive")

    out_dir.mkdir(parents=True, exist_ok=True)
    parts: list[Path] = []
    part_idx = 1

    current_pdf = pikepdf.Pdf.new()
    current_outline_entries: list[tuple[str, int]] = []

    def _flush() -> None:
        nonlocal part_idx, current_pdf, current_outline_entries
        if len(current_pdf.pages) == 0:
            return
        with current_pdf.open_outline() as outline:
            for title, page_index in current_outline_entries:
                outline.root.append(pikepdf.OutlineItem(title, page_index))
        out_buf = io.BytesIO()
        current_pdf.save(out_buf)
        raw_part = out_buf.getvalue()
        if len(raw_part) > max_part_bytes:
            raise SandboxValidationError(
                f"Bundle volume {part_idx} serialized to {len(raw_part)} bytes, exceeding max_part_bytes ({max_part_bytes})."
            )
        out_path = out_dir / f"ukvi_bundle_part_{part_idx:02d}.pdf"
        out_path.write_bytes(raw_part)
        current_pdf.close()
        parts.append(out_path)
        part_idx += 1
        current_pdf = pikepdf.Pdf.new()
        current_outline_entries = []

    def _estimated_byte_size(doc: pikepdf.Pdf, pending_label: str = "") -> int:
        buf = io.BytesIO()
        doc.save(buf)
        # Account for UTF-16BE outline object overhead accurately (even on long Unicode bookmark titles)
        entries_overhead = 256
        for title, _ in current_outline_entries:
            entries_overhead += 220 + len(title.encode("utf-16-be")) * 2
        if pending_label:
            entries_overhead += 220 + len(pending_label.encode("utf-16-be")) * 2
        return buf.tell() + entries_overhead

    try:
        for raw_label, path in pdf_items:
            label = _clean_bookmark_label(raw_label)
            try:
                src_ctx = pikepdf.open(path)
            except (pikepdf.PasswordError, pikepdf.PdfError) as exc:
                raise SandboxValidationError(f"Cannot bundle '{label}' ({path.name}): {exc}") from exc
            with src_ctx as src:
                start_page = len(current_pdf.pages)
                current_pdf.pages.extend(src.pages)

                if _estimated_byte_size(current_pdf, label) <= max_part_bytes:
                    current_outline_entries.append((label, start_page))
                    continue

                del current_pdf.pages[start_page:]
                if start_page > 0:
                    _flush()
                    current_pdf.pages.extend(src.pages)
                    if _estimated_byte_size(current_pdf, label) <= max_part_bytes:
                        current_outline_entries.append((label, 0))
                        continue
                    del current_pdf.pages[0:]

                # Single PDF exceeds max_part_bytes: split page-by-page across volumes (auto-downscaling oversized scans, MED-03)
                for p_idx, src_page in enumerate(src.pages):
                    before = len(current_pdf.pages)
                    current_pdf.pages.append(src_page)
                    page_label = label if p_idx == 0 else f"{label} (p.{p_idx + 1})"
                    if _estimated_byte_size(current_pdf, page_label) > max_part_bytes:
                        del current_pdf.pages[-1]
                        if before > 0:
                            _flush()
                        current_pdf.pages.append(src_page)
                        if _estimated_byte_size(current_pdf, page_label) > max_part_bytes:
                            del current_pdf.pages[-1]
                            headroom = max(4096, 512 + len(page_label.encode("utf-16-be")) * 2)
                            recomp = _downscale_single_page_pdf(path, p_idx, max(1024, max_part_bytes - headroom))
                            if recomp is None:
                                raise SandboxValidationError(
                                    f"Single page {p_idx + 1} of '{label}' exceeds max_part_bytes ({max_part_bytes}) even after downscaling."
                                )
                            with pikepdf.open(io.BytesIO(recomp)) as r_pdf:
                                current_pdf.pages.append(r_pdf.pages[0])
                            if _estimated_byte_size(current_pdf, page_label) > max_part_bytes:
                                raise SandboxValidationError(
                                    f"Single page {p_idx + 1} of '{label}' exceeds max_part_bytes ({max_part_bytes})."
                                )
                        current_outline_entries.append((page_label, 0))
                    elif p_idx == 0:
                        current_outline_entries.append((label, before))

        _flush()
    finally:
        current_pdf.close()

    return parts
