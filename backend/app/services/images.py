import io
from typing import Tuple

from PIL import Image

from app.config import get_settings


def read_dimensions(data: bytes) -> Tuple[int, int]:
    with Image.open(io.BytesIO(data)) as im:
        return im.size


def make_thumbnail_webp(data: bytes, max_edge: int | None = None) -> tuple[bytes, int, int]:
    settings = get_settings()
    edge = max_edge or settings.thumb_max_edge
    with Image.open(io.BytesIO(data)) as im:
        im = im.convert("RGBA") if im.mode in ("P", "RGBA") else im.convert("RGB")
        w, h = im.size
        scale = min(edge / max(w, h), 1.0)
        if scale < 1.0:
            nw, nh = int(w * scale), int(h * scale)
            im = im.resize((nw, nh), Image.Resampling.LANCZOS)
        else:
            nw, nh = w, h
        buf = io.BytesIO()
        im.save(buf, format="WEBP", quality=82, method=4)
        out = buf.getvalue()
    return out, nw, nh
