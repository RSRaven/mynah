"""Build every Mynah icon from one bird shape.

The bird is the brand bird in ``site/public/brand/mynah-bird.png`` (blue on white). This
script cuts its silhouette out, then draws:

- ``mynah/assets/tray-<state>.png``   256 px rounded tile per status (Windows tray; Settings icon)
- ``mynah/assets/bird-<state>.png``   256 px bare bird per status, transparent (macOS menu bar;
                                      the idle one is also the first-run welcome logo)
- ``mynah/assets/mynah.ico``          Windows app icon: the idle tile, 16-256 px
- ``mynah/assets/mynah.icns``         macOS app icon: the idle tile on Apple's 1024 px grid
- ``site/public/brand/favicon-32.png``        site favicon: the bare idle bird (64 px, crisp at 2x)
- ``site/public/brand/apple-touch-icon.png``  iOS home-screen icon: a square idle tile (iOS
                                              rounds the corners itself)

The state colours match ``mynah.tray._STATES``. Run it from the repo root after a change:

    python scripts/make_icons.py
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "site" / "public" / "brand" / "mynah-bird.png"
ASSETS = ROOT / "mynah" / "assets"
BRAND = ROOT / "site" / "public" / "brand"

STATES = {
    "idle": (76, 110, 245),
    "recording": (225, 29, 72),
    "transcribing": (245, 158, 11),
    "loading": (124, 58, 237),
    "error": (153, 27, 27),
}
BIG = 1024           # master render size; every output is a downscale of a 1024 px render
BIRD_IN_TILE = 0.70  # bird size as a share of the tile
BIRD_PAD = 0.08      # empty margin around a bare bird, each side
BIRD_SHADE = 0.55    # the bird on a tile is the tile colour at this brightness


def bird_mask() -> Image.Image:
    """The bird as a 1024 px mask (255 = bird), centred in a square.

    The source bird is blue on white with a grey drop shadow; "blue minus red" is high on
    the bird and near zero on white and grey. The mask is upscaled, blurred and cut again
    at 50 %, which smooths the jagged edge of the small source."""
    im = Image.open(SRC).convert("RGB")
    r, _g, b = im.split()
    m = ImageChops.subtract(b, r).point(lambda v: 255 if v > 60 else 0)
    m = m.crop(m.getbbox())
    side = max(m.size)
    sq = Image.new("L", (side, side), 0)
    sq.paste(m, ((side - m.width) // 2, (side - m.height) // 2))
    sq = sq.resize((BIG, BIG), Image.LANCZOS).filter(ImageFilter.GaussianBlur(BIG / 250))
    return sq.point(lambda v: 255 if v > 127 else 0)


def _shade(color: tuple[int, int, int], f: float) -> tuple[int, int, int]:
    return tuple(max(0, min(255, round(v * f))) for v in color)


def _gradient(color: tuple[int, int, int], size: int) -> Image.Image:
    """A square, lighter at the top and darker at the bottom."""
    top, bot = _shade(color, 1.08), _shade(color, 0.88)
    g = Image.new("RGBA", (size, size))
    d = ImageDraw.Draw(g)
    for y in range(size):
        t = y / (size - 1)
        d.line([(0, y), (size, y)], fill=tuple(round(top[i] * (1 - t) + bot[i] * t) for i in range(3)) + (255,))
    return g


def _paste_bird(canvas: Image.Image, mask: Image.Image, color, box: int, center) -> None:
    bm = mask.resize((box, box), Image.LANCZOS)
    canvas.paste(Image.new("RGBA", (box, box), color + (255,)),
                 (round(center[0] - box / 2), round(center[1] - box / 2)), bm)


def tile(color, mask, rounded: bool = True) -> Image.Image:
    """A full-canvas 1024 px tile: gradient, rounded corners, darker bird in the middle."""
    img = Image.new("RGBA", (BIG, BIG), (0, 0, 0, 0))
    shape = Image.new("L", (BIG, BIG), 0)
    if rounded:
        ImageDraw.Draw(shape).rounded_rectangle([0, 0, BIG - 1, BIG - 1], radius=round(BIG * 0.22), fill=255)
    else:
        shape.paste(255, (0, 0, BIG, BIG))
    img.paste(_gradient(color, BIG), (0, 0), shape)
    _paste_bird(img, mask, _shade(color, BIRD_SHADE), round(BIG * BIRD_IN_TILE), (BIG / 2, BIG / 2))
    return img


def mac_tile(color, mask) -> Image.Image:
    """The tile on Apple's macOS icon grid: an 824 px body in a 1024 px canvas, soft shadow."""
    body = 824
    t = tile(color, mask).resize((body, body), Image.LANCZOS)
    img = Image.new("RGBA", (BIG, BIG), (0, 0, 0, 0))
    off = (BIG - body) // 2
    shadow = Image.new("RGBA", (BIG, BIG), (0, 0, 0, 0))
    shadow.paste((0, 0, 0, 70), (off, off + 12), t.getchannel("A"))
    img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(14)))
    img.alpha_composite(t, (off, off))
    return img


def bare(color, mask) -> Image.Image:
    """The bird alone in `color`, transparent around it, 1024 px."""
    img = Image.new("RGBA", (BIG, BIG), (0, 0, 0, 0))
    _paste_bird(img, mask, color, round(BIG * (1 - 2 * BIRD_PAD)), (BIG / 2, BIG / 2))
    return img


def _down(img: Image.Image, px: int) -> Image.Image:
    return img.resize((px, px), Image.LANCZOS)


def main() -> int:
    mask = bird_mask()
    for state, color in STATES.items():
        _down(tile(color, mask), 256).save(ASSETS / f"tray-{state}.png", optimize=True)
        _down(bare(color, mask), 256).save(ASSETS / f"bird-{state}.png", optimize=True)

    idle = STATES["idle"]
    big_tile = tile(idle, mask)
    ico_sizes = [16, 24, 32, 48, 64, 128, 256]
    frames = [_down(big_tile, s) for s in ico_sizes]
    frames[-1].save(ASSETS / "mynah.ico", format="ICO", sizes=[(s, s) for s in ico_sizes],
                    append_images=frames[:-1])
    mac_tile(idle, mask).save(ASSETS / "mynah.icns", format="ICNS")

    _down(bare(idle, mask), 64).save(BRAND / "favicon-32.png", optimize=True)
    _down(tile(idle, mask, rounded=False), 180).convert("RGB").save(BRAND / "apple-touch-icon.png", optimize=True)
    print("icons written to", ASSETS, "and", BRAND)
    return 0


if __name__ == "__main__":
    sys.exit(main())
