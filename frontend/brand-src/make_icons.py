"""Build Pond's icon set from the logo source (run from anywhere: python3 frontend/brand-src/make_icons.py).

Source: pond-logo-source.webp, a navy rounded square with ">_ pond" and sky-blue ripples on a white margin.
Writes frontend/public/icons/: icon-192/512 (the rounded square, transparent corners), maskable-512 (full-bleed
navy, artwork inside the 80% safe zone), apple-touch-icon (180, opaque navy), favicon-32, and badge-96 (Android
notification badge: the ">_" mark as a white glyph on transparent). This folder is not part of the build.
"""
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

HERE = Path(__file__).resolve().parent
OUT = HERE.parent / "public" / "icons"
SRC = HERE / "pond-logo-source.webp"


def tile(src: Image.Image, inset_px: float = 2) -> tuple[Image.Image, tuple[int, int, int]]:
    """The navy rounded square cut from the white margin (RGBA, transparent corners) and its navy colour.
    `inset_px` trims the edge: 2 drops the white fringe, 10 also drops the source's darker 2-3 px rim."""
    dark = src.convert("L").point(lambda v: 255 if v < 110 else 0)
    x0, y0, x1, y1 = dark.getbbox()
    w, h = x1 - x0, y1 - y0
    # Corner radius from the 45-degree point where the navy starts: t = R * (1 - 1/sqrt 2).
    t = next(i for i in range(min(w, h) // 2) if dark.getpixel((x0 + i, y0 + i)))
    radius = round(t / 0.2929)
    crop = src.crop((x0, y0, x1, y1)).convert("RGB")
    # The navy is the tile's most common colour (its rim is a little darker, its corners white).
    navy = max(crop.getcolors(w * h), key=lambda c: c[0])[1]
    # Anti-aliased mask, inset from the edge so no white fringe (or rim) survives.
    k = 4
    big = Image.new("L", (w * k, h * k), 0)
    inset = round(inset_px * k)
    radius = max(1, radius - round(inset_px))
    ImageDraw.Draw(big).rounded_rectangle((inset, inset, w * k - 1 - inset, h * k - 1 - inset),
                                          radius=radius * k, fill=255)
    rect = crop.convert("RGBA")
    rect.putalpha(big.resize((w, h), Image.LANCZOS))
    # The source tile is a few pixels off square: centre it on a square transparent canvas (no stretching).
    side = max(w, h)
    out = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    out.alpha_composite(rect, ((side - w) // 2, (side - h) // 2))
    return out, navy


def on_navy(art: Image.Image, navy, size: int, scale: float) -> Image.Image:
    """Opaque navy square of `size` with the tile scaled to `scale` of it, centred (its corners melt into the navy)."""
    bg = Image.new("RGBA", (size, size), navy + (255,))
    n = round(size * scale)
    a = art.resize((n, n), Image.LANCZOS)
    bg.alpha_composite(a, ((size - n) // 2, (size - n) // 2))
    return bg.convert("RGB")


def badge(art: Image.Image, size: int = 96) -> Image.Image:
    """The ">_" prompt mark as a white glyph on transparent (Android draws the badge as a one-colour mask)."""
    w = art.width
    rgb = art.convert("RGB")
    # The prompt mark sits in the left third, on the text line (about 33-50 % down the tile).
    region = rgb.crop((0, int(w * 0.28), int(w * 0.36), int(w * 0.52)))
    white = region.convert("L").point(lambda v: 255 if v > 150 else 0)
    alpha = region.convert("L").point(lambda v: max(0, min(255, (v - 60) * 255 // 150)))
    alpha = ImageChops.multiply(alpha, white.filter(ImageFilter.MaxFilter(5)))
    box = alpha.getbbox()
    glyph = alpha.crop(box)
    pad = round(size * 0.14)
    room = size - 2 * pad
    f = room / max(glyph.size)
    glyph = glyph.resize((max(1, round(glyph.width * f)), max(1, round(glyph.height * f))), Image.LANCZOS)
    out = Image.new("RGBA", (size, size), (255, 255, 255, 0))
    solid = Image.new("RGBA", glyph.size, (255, 255, 255, 255))
    solid.putalpha(glyph)
    out.alpha_composite(solid, ((size - glyph.width) // 2, (size - glyph.height) // 2))
    return out


def main() -> None:
    src = Image.open(SRC)
    art, navy = tile(src)
    core, _ = tile(src, inset_px=10)  # for the full-bleed icons: no rim line against the navy fill
    OUT.mkdir(parents=True, exist_ok=True)
    for size in (512, 192):
        art.resize((size, size), Image.LANCZOS).save(OUT / f"icon-{size}.png", optimize=True)
    art.resize((32, 32), Image.LANCZOS).save(OUT / "favicon-32.png", optimize=True)
    # Maskable: the launcher may cut a circle of 80 % (radius 0.40 of the icon). The farthest artwork points (the
    # outer ripple's tips) sit about 0.51 tile-widths from the centre, so the tile at 70 % keeps them at 0.36, a
    # margin inside the circle.
    on_navy(core, navy, 512, 0.70).save(OUT / "maskable-512.png", optimize=True)
    # iOS rounds the corners itself and shows transparency as black: opaque navy, tile almost full size.
    on_navy(core, navy, 180, 1.0).save(OUT / "apple-touch-icon.png", optimize=True)
    badge(art).save(OUT / "badge-96.png", optimize=True)
    print("navy", "#%02x%02x%02x" % navy, "tile", art.size)


if __name__ == "__main__":
    main()
