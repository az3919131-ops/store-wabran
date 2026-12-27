"""Keep stored files small: the database lives on a plan with limited space
(Supabase free = 500 MB) and every file is stored inside it."""
import io
import os
import shutil
import subprocess
import tempfile

IMAGE_SHRINK_FROM = 700 * 1024      # photos above ~0.7 MB are re-encoded
IMAGE_MAX_SIDE = 2400               # still sharp enough for OCR and for reading by eye
IMAGE_QUALITY = 80
PDF_SHRINK_FROM = 2 * 1024 * 1024   # scanned books above 2 MB are rebuilt from page images
PDF_DPI = 110
PDF_QUALITY = 72


def shrink_image(raw, max_side=IMAGE_MAX_SIDE, quality=IMAGE_QUALITY):
    """Return a smaller JPEG of ``raw`` or None when it would not be smaller."""
    try:
        from PIL import Image, ImageOps
        try:
            from pillow_heif import register_heif_opener
            register_heif_opener()
        except ImportError:  # pragma: no cover
            pass
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw)))
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        if max(img.size) > max_side:
            ratio = max_side / max(img.size)
            img = img.resize((max(1, int(img.width * ratio)), max(1, int(img.height * ratio))))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        out = buf.getvalue()
    except Exception:  # unreadable image: keep the original untouched
        return None
    return out if len(out) < len(raw) else None


def shrink_pdf(raw, dpi=PDF_DPI, quality=PDF_QUALITY):
    """Rebuild a scanned PDF from compressed page images.

    Only for scans (the text layer is not kept), so callers use it for daily
    issue-book scans whose pages are already archived as images. Returns None
    when the tools are missing or the result is not smaller."""
    if not shutil.which("pdftoppm"):
        return None
    try:
        from PIL import Image
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "in.pdf")
            with open(src, "wb") as f:
                f.write(raw)
            subprocess.run(["pdftoppm", "-jpeg", "-jpegopt", "quality=%s" % quality, "-r", str(dpi), src,
                            os.path.join(tmp, "p")], check=True, capture_output=True, timeout=600)
            names = sorted((n for n in os.listdir(tmp) if n.endswith(".jpg")),
                           key=lambda n: int("".join(c for c in n if c.isdigit()) or 0))
            if not names:
                return None
            pages = [Image.open(os.path.join(tmp, n)).convert("RGB") for n in names]
            buf = io.BytesIO()
            pages[0].save(buf, format="PDF", save_all=True, append_images=pages[1:], resolution=dpi,
                          quality=quality)
            out = buf.getvalue()
    except Exception:
        return None
    return out if len(out) < len(raw) else None
