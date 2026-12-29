"""The server's name and logo, everywhere they show: the top bar, page titles, the
favicon, and Keycloak's sign-in and account pages.

The admin uploads one square-ish picture (PNG, JPEG or WebP). From it, files are made in
`<upload_dir>/brand/`, a folder Keycloak's theme mounts too (deploy/keycloak, the
`brand` mounts), so its pages change with the site's, without a rebuild:

- `mark.png`             512×512, the logo on a transparent square
- `favicon.ico`          16, 32, 48 and 64 px
- `apple-touch-icon.png` 180×180 on a solid square (iOS paints transparency black)
- `icon-192.png`, `icon-512.png`  for the home-screen app (manifest.webmanifest)
- `icon-maskable.png`    512×512 on a solid square, the logo in the middle 80%: Android
                         cuts it to its own shape (a circle, a squircle…)
- `favicon.svg`          the 64 px mark in an SVG (Keycloak's account console declares
                         its icon as SVG)
- `logo.svg`             the mark and the server's name, white, for Keycloak's dark
                         account header

Without an upload, they're made from Fedisport's own mark, and the solid squares are its
green; behind an uploaded logo they're white. They're written again when
the name changes (logo.svg has it) and when a new version of the defaults ships.
"""

import base64
import io
import os
from pathlib import Path

from markupsafe import escape
from PIL import Image, ImageOps
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.config import get_settings
from fedisport.db.models import InstanceSettings

DEFAULT_MARK = Path(__file__).resolve().parent.parent / "web/static/brand/mark.png"
MAX_UPLOAD = 4 * 1024 * 1024
MIN_SIDE = 128
FILES = ("mark.png", "favicon.ico", "favicon.svg", "apple-touch-icon.png", "logo.svg",
         "icon-192.png", "icon-512.png", "icon-maskable.png")  # fmt: skip
DEFAULT_BACKGROUND = (15, 110, 99)  # the mark's own green (app.css --accent)
UPLOAD_BACKGROUND = (255, 255, 255)
FORMATS = {"PNG", "JPEG", "WEBP"}
STALE_S = 30


class BrandError(Exception):
    """Shown to the admin as is."""


def folder() -> Path:
    return Path(get_settings().upload_dir) / "brand"


# --- what pages need, cached per process ---------------------------------------------------


_name, _version, _at = "Fedisport", 0, 0.0


async def fresh(db: AsyncSession, force: bool = False) -> None:
    import time

    global _name, _version, _at
    if not force and time.monotonic() - _at < STALE_S:
        return
    row = (await db.execute(select(InstanceSettings.name, InstanceSettings.logo_version))).first()
    _name, _version = (row[0] or "Fedisport", row[1] or 0) if row else ("Fedisport", 0)
    _at = time.monotonic()


def invalidate() -> None:
    global _at
    _at = 0.0


def site_name() -> str:
    return _name


def logo_version() -> int:
    """0: Fedisport's own mark. Goes into the URLs, so browsers fetch a new logo at once."""
    return _version


# --- making the files ---------------------------------------------------------------------------


def _square(img: Image.Image, side: int) -> Image.Image:
    """The picture fitted into a transparent square, centred. Scaled premultiplied: the
    colour of see-through pixels (black, often) must not bleed into the edges."""
    img = img.convert("RGBa")
    img.thumbnail((side, side), Image.Resampling.LANCZOS)
    img = img.convert("RGBA")
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.alpha_composite(img, ((side - img.width) // 2, (side - img.height) // 2))
    return canvas


def _tile(img: Image.Image, side: int, background: tuple, scale: float = 1.0) -> Image.Image:
    """The picture on a solid square, at scale of its side."""
    canvas = Image.new("RGBA", (side, side), (*background, 255))
    inner = _square(img, round(side * scale))
    canvas.alpha_composite(inner, ((side - inner.width) // 2, (side - inner.height) // 2))
    return canvas.convert("RGB")


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _wordmark(mark_png: bytes, name: str) -> bytes:
    """The mark and the name, white on transparent (Keycloak's account header is dark).
    An SVG shown as an image: the browser draws the text in the system font."""
    b64 = base64.b64encode(mark_png).decode()
    text = escape(name.strip() or "Fedisport")
    width = 40 + 12 * max(4, len(name.strip()))
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="32" '
        f'viewBox="0 0 {width} 32" role="img" aria-label="{text}">'
        f'<image href="data:image/png;base64,{b64}" x="2" y="2" width="28" height="28"/>'
        f'<text x="38" y="22.5" fill="#ffffff" font-family="system-ui, -apple-system, '
        f'\'Segoe UI\', Roboto, sans-serif" font-size="20" font-weight="650" '
        f'letter-spacing="-0.2">{text}</text></svg>'
    ).encode()


def _icon_svg(png: bytes) -> bytes:
    b64 = base64.b64encode(png).decode()
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">'
        f'<image href="data:image/png;base64,{b64}" width="64" height="64"/></svg>'
    ).encode()


def render_files(source: Image.Image, name: str, default: bool = False) -> dict[str, bytes]:
    img = source.convert("RGBA")
    bg = DEFAULT_BACKGROUND if default else UPLOAD_BACKGROUND
    mark = _png(_square(img, 512))
    ico = io.BytesIO()
    _square(img, 64).save(ico, "ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])
    return {
        "mark.png": mark,
        "favicon.ico": ico.getvalue(),
        "apple-touch-icon.png": _png(_tile(img, 180, bg)),
        "icon-192.png": _png(_square(img, 192)),
        "icon-512.png": mark,
        "icon-maskable.png": _png(_tile(img, 512, bg, 0.8)),
        "favicon.svg": _icon_svg(_png(_square(img, 64))),
        "logo.svg": _wordmark(_png(_square(img, 128)), name),
    }


def _write(files: dict[str, bytes]) -> None:
    d = folder()
    d.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        tmp = d / f".{name}.tmp"
        tmp.write_bytes(data)
        os.chmod(tmp, 0o644)  # Keycloak reads them as another user
        tmp.replace(d / name)
    os.chmod(d, 0o755)  # noqa: S103 (Keycloak's user lists it; nothing secret here)


def _source() -> Image.Image:
    """The uploaded original, or Fedisport's mark."""
    up = folder() / "source.png"
    return Image.open(up if up.exists() else DEFAULT_MARK)


def ensure(name: str | None = None, rewrite: bool = False) -> None:
    """Make the files if any is missing (at startup and on `fedisport migrate`), or all
    again with rewrite (the name changed)."""
    d = folder()
    if not rewrite and all((d / f).exists() for f in FILES):
        return
    with _source() as src:
        _write(render_files(src, name or _name, default=not (d / "source.png").exists()))


def check_upload(data: bytes) -> Image.Image:
    if not data:
        raise BrandError("Choose a picture")
    if len(data) > MAX_UPLOAD:
        raise BrandError("That picture is over 4 MB")
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:  # noqa: BLE001 (Pillow raises many kinds)
        raise BrandError("That isn't a picture Fedisport can read") from None
    if img.format not in FORMATS:
        raise BrandError("Use a PNG, JPEG or WebP picture")
    if min(img.size) < MIN_SIDE:
        raise BrandError(f"Use a picture at least {MIN_SIDE}×{MIN_SIDE} pixels")
    if max(img.size) > 3 * min(img.size):
        raise BrandError("Use a picture that's roughly square")
    return ImageOps.exif_transpose(img)


def save_upload(img: Image.Image, name: str) -> None:
    """Keep the upload (as a clean PNG, nothing of the original file's metadata) and make
    the files from it."""
    clean = img.convert("RGBA")
    if max(clean.size) > 1024:
        clean.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
    _write({"source.png": _png(clean)})
    _write(render_files(clean, name))


def remove_upload(name: str) -> None:
    (folder() / "source.png").unlink(missing_ok=True)
    ensure(name, rewrite=True)
