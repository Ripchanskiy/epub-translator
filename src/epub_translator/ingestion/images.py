"""Images for the Markdown output (the EPUB output keeps the original images untouched).

Book images are often far bigger than needed (a 7650x9900 px scan shown 5 cm wide);
downscaling to MAX_PX keeps them sharp and the Markdown folder small.
"""

from __future__ import annotations

import io

from PIL import Image

MAX_PX = 2000  # longest side
WEB_EXT = {"png", "jpg", "jpeg", "gif", "webp"}

Image.MAX_IMAGE_PIXELS = 200_000_000  # book scans are large but trusted local files


def prepare_image(data: bytes, ext: str, max_px: int = MAX_PX) -> tuple[bytes, str] | None:
    """Return (data, ext) ready for the output, or None if unreadable.

    Re-encodes only when the image has to be downscaled.
    """
    ext = ext.lower()
    if ext not in WEB_EXT:
        return None
    try:
        im = Image.open(io.BytesIO(data))
        im.size  # noqa: B018 — forces header parsing
    except Exception:
        return None
    if max(im.size) <= max_px:
        return data, ("jpg" if ext == "jpeg" else ext)

    im.thumbnail((max_px, max_px), Image.LANCZOS)
    buf = io.BytesIO()
    if ext in ("jpg", "jpeg"):
        im.convert("RGB").save(buf, "JPEG", quality=90)
        ext = "jpg"
    else:
        if im.mode not in ("RGB", "RGBA", "L", "LA", "P"):
            im = im.convert("RGBA")
        im.save(buf, "PNG", optimize=True)
        ext = "png"
    return buf.getvalue(), ext
