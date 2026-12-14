"""End-to-end tests for local zero-AGPL PDF/Image processor (`sandbox_cli.py`)."""

from __future__ import annotations

import importlib.util
import random
import sys
from pathlib import Path

import pikepdf
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[3]
SANDBOX_PATH = ROOT / "services" / "pdf-sandbox" / "sandbox_cli.py"
spec = importlib.util.spec_from_file_location("sandbox_cli", SANDBOX_PATH)
assert spec and spec.loader
sandbox_cli = importlib.util.module_from_spec(spec)
sys.modules["sandbox_cli"] = sandbox_cli
spec.loader.exec_module(sandbox_cli)

FIXTURE_GEN_PATH = ROOT / "fixtures" / "generator" / "build_fixtures.py"
fspec = importlib.util.spec_from_file_location("build_fixtures", FIXTURE_GEN_PATH)
assert fspec and fspec.loader
build_fixtures = importlib.util.module_from_spec(fspec)
sys.modules["build_fixtures"] = build_fixtures
fspec.loader.exec_module(build_fixtures)


@pytest.fixture(scope="module")
def built_fixtures() -> list[Path]:
    generated = build_fixtures.build_all()
    assert len(generated) >= 15
    return generated


def test_sandbox_cleans_extracts_lazily_crops_and_bundles_synthetic_uk_pdfs(
    tmp_path: Path, built_fixtures: list[Path]
) -> None:
    bank_pdf = ROOT / "fixtures" / ".build" / "cat-a-clean" / "bank_statement_1_4821.pdf"
    assert bank_pdf.is_file()

    # Inject /OpenAction, /AcroForm/XFA, and an indirect /A /Launch action to verify scrubbing
    poisoned_pdf = tmp_path / "poisoned.pdf"
    with pikepdf.open(bank_pdf) as pdf:
        pdf.Root["/OpenAction"] = pikepdf.Dictionary(
            S=pikepdf.Name("/JavaScript"),
            JS=pikepdf.String("app.alert('xss')"),
        )
        pdf.Root["/AcroForm"] = pdf.make_indirect(
            pikepdf.Dictionary(XFA=pikepdf.String("<xdp:xdp/>"))
        )
        pdf.Root["/CodaTestObj"] = pdf.make_indirect(
            pikepdf.Dictionary(
                A=pikepdf.Dictionary(S=pikepdf.Name("/Launch"), F=pikepdf.String("/bin/sh"))
            )
        )
        pdf.save(poisoned_pdf)

    sanitized_pdf = tmp_path / "sanitized.pdf"
    meta = sandbox_cli.sanitize_pdf(poisoned_pdf, sanitized_pdf)
    assert meta["page_count"] == 1
    assert "/OpenAction" in meta["stripped_keys"]
    assert "/AcroForm" in meta["stripped_keys"]
    assert "/A:/Launch" in meta["stripped_keys"]

    with pikepdf.open(sanitized_pdf) as clean_pdf:
        assert "/OpenAction" not in clean_pdf.Root
        assert "/AcroForm" not in clean_pdf.Root
        assert "/A" not in clean_pdf.Root["/CodaTestObj"]

    # Digital PDF extracts text lines WITHOUT eagerly rendering page PNGs (lazy rendering!)
    pages = sandbox_cli.extract_pages_and_render(sanitized_pdf, tmp_path / "pages")
    assert len(pages) == 1
    p1 = pages[0]
    assert p1.needs_ocr is False
    assert p1.png_path is None

    payroll_lines = [line for line in p1.lines if "THAMES ENG PAYROLL" in line.text]
    assert len(payroll_lines) == 6

    # Render single page PNG on demand & crop zoomed proof strip from exact normalized bbox
    rendered_png = sandbox_cli.render_page_png(sanitized_pdf, 1, tmp_path / "pages" / "page_0001.png")
    assert rendered_png.is_file()
    crop_path = sandbox_cli.crop_proof_strip(rendered_png, payroll_lines[0].bbox_norm, tmp_path / "crop.png")
    with Image.open(crop_path) as crop_img:
        assert crop_img.width > 50 and crop_img.height > 15

    # Build bookmarked UKVI PDF bundle under < 5 MB (newline in label cleaned!)
    case_pdfs = sorted((ROOT / "fixtures" / ".build" / "cat-a-clean").glob("*.pdf"))
    parts = sandbox_cli.build_split_ukvi_bundle(
        [(f"{p.stem}\nLine2", p) for p in case_pdfs],
        tmp_path / "bundle",
    )
    assert len(parts) == 1
    assert parts[0].stat().st_size < (5 * 1024 * 1024)
    with pikepdf.open(parts[0]) as bpdf, bpdf.open_outline() as ol:
        assert all("\n" not in item.title for item in ol.root)


def test_sandbox_rejects_fake_pdf_extension_and_detects_password_pdf(
    tmp_path: Path, built_fixtures: list[Path]
) -> None:
    fake_pdf = tmp_path / "malware.pdf"
    fake_pdf.write_bytes(b"#!/bin/sh\nrm -rf /\n")
    with pytest.raises(sandbox_cli.SandboxValidationError):
        sandbox_cli.sanitize_pdf(fake_pdf, tmp_path / "out.pdf")

    src = ROOT / "fixtures" / ".build" / "cat-a-clean" / "employer_letter.pdf"
    locked = tmp_path / "locked.pdf"
    with pikepdf.open(src) as pdf:
        pdf.save(locked, encryption=pikepdf.Encryption(user="secret123", owner="owner123"))

    with pytest.raises(sandbox_cli.PasswordProtectedPDFError):
        sandbox_cli.sanitize_pdf(locked, tmp_path / "unlocked.pdf")

    meta = sandbox_cli.sanitize_pdf(locked, tmp_path / "unlocked.pdf", password="secret123")
    assert meta["page_count"] == 1


def test_sandbox_sanitizes_image_bakes_exif_rotation_and_strips_metadata(tmp_path: Path) -> None:
    in_jpg = tmp_path / "phone_scan.jpg"
    img = Image.new("RGB", (80, 40), color=(12, 34, 56))
    exif = img.getexif()
    exif[274] = 6  # Orientation: Rotate 90 CW -> 80x40 becomes 40x80
    exif[315] = "Sensitive Client Phone"
    img.save(in_jpg, format="JPEG", exif=exif)

    out_png = tmp_path / "clean.png"
    meta = sandbox_cli.sanitize_image(in_jpg, out_png)
    assert meta["mime"] == "image/jpeg"
    assert meta["needs_ocr"] is True
    assert (meta["width_px"], meta["height_px"]) == (40, 80)

    with Image.open(out_png) as cleaned:
        assert cleaned.size == (40, 80)
        assert len(cleaned.getexif()) == 0


def test_sandbox_auto_renders_scanned_pdf_and_allows_over_150_pages(tmp_path: Path) -> None:
    # Scanned image-only PDF triggers needs_ocr=True and auto-renders page_0001.png
    scan_pdf = tmp_path / "scan.pdf"
    Image.new("RGB", (120, 120), color=(200, 200, 200)).save(scan_pdf, format="PDF")
    pages = sandbox_cli.extract_pages_and_render(scan_pdf, tmp_path / "scan_pages")
    assert len(pages) == 1
    assert pages[0].needs_ocr is True
    assert pages[0].png_path is not None and pages[0].png_path.is_file()

    # Digital PDF with intro text + large embedded raster table (>=15% page area) auto-renders PNG too!
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    embedded_pdf = tmp_path / "digital_with_raster_table.pdf"
    c = canvas.Canvas(str(embedded_pdf), pagesize=A4)
    c.drawString(50, 780, "Understanding your payslip — introductory text layer with more than 25 chars.")
    raster_tbl = Image.new("RGB", (400, 300), color=(230, 240, 250))
    c.drawImage(ImageReader(raster_tbl), 50, 300, width=420, height=320)
    c.showPage()
    c.save()
    emb_pages = sandbox_cli.extract_pages_and_render(embedded_pdf, tmp_path / "emb_pages")
    assert len(emb_pages) == 1
    assert emb_pages[0].needs_ocr is False
    assert emb_pages[0].has_embedded_images is True
    assert emb_pages[0].png_path is not None and emb_pages[0].png_path.is_file()

    # >150-page PDF is NOT blocked by legacy SaaS caps
    big_doc = pikepdf.Pdf.new()
    for _ in range(160):
        big_doc.add_blank_page(page_size=(200, 200))
    big_pdf = tmp_path / "160pages.pdf"
    big_doc.save(big_pdf)
    big_doc.close()
    meta = sandbox_cli.sanitize_pdf(big_pdf, tmp_path / "160pages_clean.pdf")
    assert meta["page_count"] == 160


def test_sandbox_splits_single_oversized_multipage_pdf_page_by_page(tmp_path: Path) -> None:
    rng = random.Random(42)
    imgs = [Image.frombytes("RGB", (180, 180), rng.randbytes(180 * 180 * 3)) for _ in range(4)]

    one_page_pdf = tmp_path / "one_page.pdf"
    imgs[0].save(one_page_pdf, format="PDF")
    single_size = one_page_pdf.stat().st_size

    big_pdf = tmp_path / "four_pages.pdf"
    imgs[0].save(big_pdf, format="PDF", save_all=True, append_images=imgs[1:])

    cap = int(single_size * 1.6)
    parts = sandbox_cli.build_split_ukvi_bundle([("Big Scan", big_pdf)], tmp_path / "split", max_part_bytes=cap)
    assert len(parts) >= 2
    total_pages = 0
    for part in parts:
        assert part.stat().st_size <= cap
        with pikepdf.open(part) as pdoc:
            total_pages += len(pdoc.pages)
    assert total_pages == 4

    with pytest.raises(sandbox_cli.SandboxValidationError, match="Single page"):
        sandbox_cli.build_split_ukvi_bundle([("Too Huge", big_pdf)], tmp_path / "fail", max_part_bytes=1024)


def test_sandbox_strips_uri_actions_xmp_metadata_and_docinfo(
    tmp_path: Path, built_fixtures: list[Path]
) -> None:
    src = ROOT / "fixtures" / ".build" / "cat-a-clean" / "employer_letter.pdf"
    poisoned = tmp_path / "uri_meta.pdf"
    with pikepdf.open(src) as pdf:
        pdf.Root["/Metadata"] = pdf.make_stream(b"<x:xmpmeta>Author Meta</x:xmpmeta>")
        pdf.docinfo["/Author"] = "Jane Author"
        pdf.docinfo["/Creator"] = "InternalTool"
        pdf.Root["/LinkHolder"] = pdf.make_indirect(
            pikepdf.Dictionary(
                A=pikepdf.Dictionary(S=pikepdf.Name("/URI"), URI=pikepdf.String("https://evil.example/track"))
            )
        )
        pdf.save(poisoned)

    cleaned = tmp_path / "cleaned.pdf"
    meta = sandbox_cli.sanitize_pdf(poisoned, cleaned)
    assert "/Metadata" in meta["stripped_keys"]
    assert "/A:/URI" in meta["stripped_keys"]

    with pikepdf.open(cleaned) as out_pdf:
        assert "/Metadata" not in out_pdf.Root
        assert "/A" not in out_pdf.Root["/LinkHolder"]
        assert "/Author" not in out_pdf.docinfo
        assert "/Creator" not in out_pdf.docinfo


def test_4auditor_rotation_cropbox_chained_next_rgba_and_unicode_bundle_cap(tmp_path: Path) -> None:
    import io

    from PIL import Image
    from reportlab.pdfgen import canvas

    # 1. All 4 /Rotate angles + asymmetric /CropBox stay aligned within 2% of pypdfium2 pixels
    for rot in (0, 90, 180, 270):
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=(600, 800))
        c.setFont("Helvetica-Bold", 20)
        c.drawString(120, 300, "GROSSPAY 3250")
        c.save()
        pdf = pikepdf.open(io.BytesIO(buf.getvalue()))
        pdf.pages[0]["/CropBox"] = pikepdf.Array([50, 100, 450, 650])
        if rot:
            pdf.pages[0]["/Rotate"] = rot
        p_path = tmp_path / f"rot_{rot}.pdf"
        pdf.save(p_path)
        res = sandbox_cli.extract_pages_and_render(p_path, tmp_path / f"pages_{rot}", render_all_pages=True)
        assert res[0].lines and res[0].png_path is not None
        bx0 = min(ln.bbox_norm[0] for ln in res[0].lines)
        by0 = min(ln.bbox_norm[1] for ln in res[0].lines)
        bx1 = max(ln.bbox_norm[2] for ln in res[0].lines)
        by1 = max(ln.bbox_norm[3] for ln in res[0].lines)
        img = Image.open(res[0].png_path).convert("L")
        w, h = img.size
        px = img.load()
        xs = [x for y in range(h) for x in range(w) if px[x, y] < 200]
        ys = [y for y in range(h) for x in range(w) if px[x, y] < 200]
        gt = (min(xs) / w, min(ys) / h, max(xs) / w, max(ys) / h)
        assert max(abs(bx0 - gt[0]), abs(by0 - gt[1]), abs(bx1 - gt[2]), abs(by1 - gt[3])) < 0.02

    # 2. Chained /Next Launch action & per-page /Metadata XMP are scrubbed
    pdf = pikepdf.new()
    pg = pdf.add_blank_page(page_size=(400, 400))
    pg["/Metadata"] = pdf.make_stream(b"<xmp>SECRET_CAMERA_GPS</xmp>")
    with pdf.open_outline() as out:
        out.root.append(pikepdf.OutlineItem("Trap", 0))
    pdf.Root["/Outlines"]["/First"]["/A"] = pikepdf.Dictionary(
        S=pikepdf.Name("/GoTo"),
        Next=pikepdf.Dictionary(S=pikepdf.Name("/Launch"), F=pikepdf.String("calc.exe")),
    )
    raw_buf = io.BytesIO()
    pdf.save(raw_buf)
    clean_bytes, _ = sandbox_cli.sanitize_pdf_bytes(raw_buf.getvalue())
    assert b"calc.exe" not in clean_bytes and b"SECRET_CAMERA_GPS" not in clean_bytes

    # 3. Transparent RGBA PNG composites cleanly onto white (255, 255, 255), never solid black
    rgba_in = tmp_path / "sig_rgba.png"
    rgba_out = tmp_path / "sig_clean.png"
    Image.new("RGBA", (20, 20), (0, 0, 0, 0)).save(rgba_in)
    sandbox_cli.sanitize_image(rgba_in, rgba_out)
    assert Image.open(rgba_out).getpixel((0, 0)) == (255, 255, 255)

    # 4. Long Unicode bookmark titles never cause VFS splitter to exceed max_part_bytes
    items = []
    for i in range(15):
        sp = tmp_path / f"uni_{i}.pdf"
        dp = pikepdf.new()
        dp.add_blank_page(page_size=(200, 200))
        dp.save(sp)
        items.append(("£" * 180 + f"_{i}", sp))
    parts = sandbox_cli.build_split_ukvi_bundle(items, tmp_path / "uni_split", max_part_bytes=12000)
    assert len(parts) >= 2
    assert all(pt.stat().st_size <= 12000 for pt in parts)


def test_root_cause_f_flatten_annots_exif_16bit_downscale_flate_bomb_and_surrogates(tmp_path: Path) -> None:
    import io
    import zlib

    from PIL import Image

    # 1. HIGH-09: Fill & Sign visual stamp/signature annotation survives flattening into page content!
    annot_pdf = tmp_path / "fill_and_sign.pdf"
    with pikepdf.new() as pdf:
        pg = pdf.add_blank_page(page_size=(300, 300))
        ap_stream = pdf.make_stream(b"0 0 0 rg 0 0 100 40 re f")
        ap_stream["/Type"] = pikepdf.Name("/XObject")
        ap_stream["/Subtype"] = pikepdf.Name("/Form")
        ap_stream["/BBox"] = pikepdf.Array([0, 0, 100, 40])
        stamp = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name("/Annot"),
                Subtype=pikepdf.Name("/Stamp"),
                Rect=pikepdf.Array([50, 50, 150, 90]),
                AP=pikepdf.Dictionary(N=ap_stream),
                F=4,
            )
        )
        pg["/Annots"] = pikepdf.Array([stamp])
        pdf.save(annot_pdf)

    clean_annot = tmp_path / "fill_and_sign_clean.pdf"
    meta = sandbox_cli.sanitize_pdf(annot_pdf, clean_annot)
    assert "page/Annots:flattened" in meta["stripped_keys"]
    with pikepdf.open(clean_annot) as out_pdf:
        assert "/Annots" not in out_pdf.pages[0]
    rendered_png = sandbox_cli.render_page_png(clean_annot, 1, tmp_path / "flattened.png")
    img_gray = Image.open(rendered_png).convert("L")
    dark_px = sum(1 for v in img_gray.get_flattened_data() if v < 50)
    assert dark_px > 500, f"Flattened stamp vanished! dark_px={dark_px}"

    # 2. MED-08: EXIF/GPS inside PDF-embedded JPEG is stripped cleanly
    jpg_buf = io.BytesIO()
    exif = Image.Exif()
    exif[271] = "SecretPhoneMaker"
    exif[272] = "GPSCamera9000"
    Image.new("RGB", (60, 60), color=(100, 140, 180)).save(jpg_buf, format="JPEG", exif=exif.tobytes())
    raw_jpg = jpg_buf.getvalue()
    assert b"SecretPhoneMaker" in raw_jpg
    exif_pdf = tmp_path / "jpg_exif.pdf"
    with pikepdf.new() as pdf:
        pg = pdf.add_blank_page(page_size=(200, 200))
        img_obj = pdf.make_stream(raw_jpg)
        img_obj["/Type"] = pikepdf.Name("/XObject")
        img_obj["/Subtype"] = pikepdf.Name("/Image")
        img_obj["/Width"] = 60
        img_obj["/Height"] = 60
        img_obj["/ColorSpace"] = pikepdf.Name("/DeviceRGB")
        img_obj["/BitsPerComponent"] = 8
        img_obj["/Filter"] = pikepdf.Name("/DCTDecode")
        pg["/Resources"] = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=img_obj))
        pg["/Contents"] = pdf.make_stream(b"q 60 0 0 60 10 10 cm /Im0 Do Q")
        pdf.save(exif_pdf)
    cleaned_bytes, ex_meta = sandbox_cli.sanitize_pdf_bytes(exif_pdf.read_bytes())
    assert b"SecretPhoneMaker" not in cleaned_bytes and b"GPSCamera9000" not in cleaned_bytes
    assert "/Image:EXIF" in ex_meta["stripped_keys"]

    # 3. MED-12: 16-bit grayscale PNG preserves dark ink pixels instead of blanking to (255, 255, 255)
    png16_in = tmp_path / "scan16.png"
    png16_out = tmp_path / "scan16_clean.png"
    im16 = Image.new("I;16", (40, 40), 60000)
    for x in range(10, 30):
        for y in range(10, 30):
            im16.putpixel((x, y), 2000)
    im16.save(png16_in)
    sandbox_cli.sanitize_image(png16_in, png16_out)
    out16 = Image.open(png16_out)
    assert out16.getpixel((20, 20))[0] < 30
    assert out16.getpixel((0, 0))[0] > 200

    # 4. MED-03 + LOW-08: Oversized single-page scan downscales to fit cap, and surrogate bookmark titles don't crash!
    big_scan_img = Image.new("RGB", (2400, 3200), color=(245, 245, 245))
    big_scan_pdf = tmp_path / "huge_scan.pdf"
    big_scan_img.save(big_scan_pdf, format="PDF", resolution=300.0, quality=98)
    # Build a noisy single-page PDF that exceeds 150 KB and verify auto-downscaling fits under 120 KB
    rng = random.Random(7)
    noisy = Image.frombytes("RGB", (700, 700), rng.randbytes(700 * 700 * 3))
    noisy_pdf = tmp_path / "noisy_page.pdf"
    noisy.save(noisy_pdf, format="PDF", resolution=150.0, quality=95)
    assert noisy_pdf.stat().st_size > 120_000
    parts_ds = sandbox_cli.build_split_ukvi_bundle(
        [("Scan Title \ud83d\uffff", noisy_pdf)],
        tmp_path / "downscaled",
        max_part_bytes=120_000,
    )
    assert len(parts_ds) == 1 and parts_ds[0].stat().st_size <= 120_000

    # 5. LOW-02: 120 MB FlateDecode bomb is rejected quickly with SandboxValidationError
    bomb_pdf = tmp_path / "flate_bomb.pdf"
    compressed_zeros = zlib.compress(b"\x00" * (120 * 1024 * 1024), level=9)
    with pikepdf.new() as pdf:
        pdf.add_blank_page(page_size=(200, 200))
        bomb_stream = pikepdf.Stream(pdf, compressed_zeros, Filter=pikepdf.Name("/FlateDecode"))
        pdf.Root["/Bomb"] = pdf.make_indirect(bomb_stream)
        pdf.save(bomb_pdf)
    with pytest.raises(sandbox_cli.SandboxValidationError, match="safety limit"):
        sandbox_cli.sanitize_pdf_bytes(bomb_pdf.read_bytes())


def test_redteam_flate_chains_jpeg_arrays_decodeparms_and_need_appearances(tmp_path: Path) -> None:
    """Locks RT-HIGH-03, RT-HIGH-04, and RT-MED-05 sandbox red-team fixes."""
    import io
    import zlib

    import pdfplumber
    from PIL import Image

    # 1. RT-HIGH-03: Filter array [/FlateDecode] AND 800-byte double-flate [/FlateDecode /FlateDecode] blocked!
    once = zlib.compress(b"\x00" * (120 * 1024 * 1024), level=9)
    twice = zlib.compress(once, level=9)
    for filters, payload_bytes in (
        ([pikepdf.Name("/FlateDecode")], once),
        ([pikepdf.Name("/FlateDecode"), pikepdf.Name("/FlateDecode")], twice),
    ):
        p = tmp_path / f"bomb_{len(filters)}.pdf"
        with pikepdf.new() as pdf:
            pdf.add_blank_page(page_size=(200, 200))
            st = pikepdf.Stream(pdf, payload_bytes, Filter=pikepdf.Array(filters))
            pdf.Root["/Bomb"] = pdf.make_indirect(st)
            pdf.save(p)
        with pytest.raises(sandbox_cli.SandboxValidationError, match="safety limit"):
            sandbox_cli.sanitize_pdf_bytes(p.read_bytes())

    # 2. RT-HIGH-04: EXIF stripped inside [/DCTDecode], [/FlateDecode /DCTDecode], and /DecodeParms preserved!
    jpg_buf = io.BytesIO()
    exif = Image.Exif()
    exif[271] = "SecretPhoneMaker"
    Image.new("RGB", (40, 40), color=(90, 120, 160)).save(jpg_buf, format="JPEG", exif=exif.tobytes())
    raw_jpg = jpg_buf.getvalue()
    assert b"SecretPhoneMaker" in raw_jpg

    # Case A: [/DCTDecode] array with /DecodeParms <</ColorTransform 0>>
    arr_pdf = tmp_path / "dct_arr.pdf"
    with pikepdf.new() as pdf:
        pg = pdf.add_blank_page(page_size=(100, 100))
        im = pdf.make_stream(raw_jpg)
        im["/Type"] = pikepdf.Name("/XObject")
        im["/Subtype"] = pikepdf.Name("/Image")
        im["/Width"] = 40
        im["/Height"] = 40
        im["/ColorSpace"] = pikepdf.Name("/DeviceRGB")
        im["/BitsPerComponent"] = 8
        im["/Filter"] = pikepdf.Array([pikepdf.Name("/DCTDecode")])
        im["/DecodeParms"] = pikepdf.Dictionary(ColorTransform=0)
        pg["/Resources"] = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=im))
        pg["/Contents"] = pdf.make_stream(b"q 40 0 0 40 10 10 cm /Im0 Do Q")
        pdf.save(arr_pdf)
    cleaned_arr, meta_arr = sandbox_cli.sanitize_pdf_bytes(arr_pdf.read_bytes())
    assert b"SecretPhoneMaker" not in cleaned_arr
    assert "/Image:EXIF" in meta_arr["stripped_keys"]
    with pikepdf.open(io.BytesIO(cleaned_arr)) as chk:
        im_out = chk.pages[0]["/Resources"]["/XObject"]["/Im0"]
        assert int(im_out.stream_dict["/DecodeParms"]["/ColorTransform"]) == 0

    # Case B: [/FlateDecode /DCTDecode]
    flate_dct_pdf = tmp_path / "flate_dct.pdf"
    with pikepdf.new() as pdf:
        pg = pdf.add_blank_page(page_size=(100, 100))
        im = pdf.make_stream(zlib.compress(raw_jpg))
        im["/Type"] = pikepdf.Name("/XObject")
        im["/Subtype"] = pikepdf.Name("/Image")
        im["/Width"] = 40
        im["/Height"] = 40
        im["/ColorSpace"] = pikepdf.Name("/DeviceRGB")
        im["/BitsPerComponent"] = 8
        im["/Filter"] = pikepdf.Array([pikepdf.Name("/FlateDecode"), pikepdf.Name("/DCTDecode")])
        pg["/Resources"] = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=im))
        pg["/Contents"] = pdf.make_stream(b"q 40 0 0 40 10 10 cm /Im0 Do Q")
        pdf.save(flate_dct_pdf)
    cleaned_fd, meta_fd = sandbox_cli.sanitize_pdf_bytes(flate_dct_pdf.read_bytes())
    assert "/Image:EXIF" in meta_fd["stripped_keys"]
    with pikepdf.open(io.BytesIO(cleaned_fd)) as chk_fd:
        im_fd = chk_fd.pages[0]["/Resources"]["/XObject"]["/Im0"]
        assert b"SecretPhoneMaker" not in zlib.decompress(im_fd.read_raw_bytes())

    # 3. RT-MED-05: /NeedAppearances true AcroForm text field /V without /AP survives flattening visually & in text!
    form_in = tmp_path / "need_app.pdf"
    form_out = tmp_path / "need_app_clean.pdf"
    with pikepdf.new() as pdf:
        pg = pdf.add_blank_page(page_size=(300, 120))
        font = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name("/Font"), Subtype=pikepdf.Name("/Type1"), BaseFont=pikepdf.Name("/Helvetica")))
        widget = pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name("/Annot"),
            Subtype=pikepdf.Name("/Widget"),
            FT=pikepdf.Name("/Tx"),
            T=pikepdf.String("SigField"),
            V=pikepdf.String("Signed Confirmed 2026-12-01"),
            DA=pikepdf.String("/Helv 12 Tf 0 g"),
            Rect=pikepdf.Array([20, 40, 280, 80]),
            F=4,
        ))
        pg["/Annots"] = pikepdf.Array([widget])
        pdf.Root["/AcroForm"] = pikepdf.Dictionary(
            NeedAppearances=True,
            Fields=pikepdf.Array([widget]),
            DR=pikepdf.Dictionary(Font=pikepdf.Dictionary(Helv=font)),
            DA=pikepdf.String("/Helv 12 Tf 0 g"),
        )
        pdf.save(form_in)
    sandbox_cli.sanitize_pdf(form_in, form_out)
    with pikepdf.open(form_out) as chk_form:
        assert "/AcroForm" not in chk_form.Root
    with pdfplumber.open(form_out) as pp:
        assert "Signed Confirmed 2026-12-01" in (pp.pages[0].extract_text() or "")
