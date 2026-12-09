"""Generate the PWA icons (run once; the PNGs are committed): python scripts/make_icons.py"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parents[1] / "src" / "stashbot" / "web" / "static" / "icons"
BLUE = (31, 111, 209, 255)
WHITE = (255, 255, 255, 255)
LIGHT = (205, 226, 252, 255)


def draw(size: int, *, maskable: bool) -> Image.Image:
    scale = 4  # supersampling for smooth edges
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if maskable:
        d.rectangle((0, 0, s, s), fill=BLUE)
        pad = s * 0.22  # keep the glyph inside the maskable safe zone (80 %)
    else:
        d.rounded_rectangle((0, 0, s - 1, s - 1), radius=s * 0.22, fill=BLUE)
        pad = s * 0.18
    inner = s - 2 * pad
    # A tray (inbox) with two stacked sheets above it.
    sheet_w, sheet_h = inner * 0.62, inner * 0.16
    x0 = pad + (inner - sheet_w) / 2
    for i, color in enumerate((LIGHT, WHITE)):
        y0 = pad + inner * 0.08 + i * sheet_h * 1.25
        d.rounded_rectangle((x0, y0, x0 + sheet_w, y0 + sheet_h), radius=sheet_h * 0.3, fill=color)
    tray_top = pad + inner * 0.55
    w = inner * 0.08
    d.line(
        [
            (pad, tray_top),
            (pad + inner * 0.28, tray_top),
            (pad + inner * 0.36, tray_top + inner * 0.14),
            (pad + inner * 0.64, tray_top + inner * 0.14),
            (pad + inner * 0.72, tray_top),
            (pad + inner, tray_top),
        ],
        fill=WHITE,
        width=int(w),
        joint="curve",
    )
    d.rounded_rectangle(
        (pad, tray_top, pad + inner, pad + inner * 0.95),
        radius=inner * 0.1,
        outline=WHITE,
        width=int(w),
    )
    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    draw(192, maskable=False).save(OUT / "icon-192.png", optimize=True)
    draw(512, maskable=False).save(OUT / "icon-512.png", optimize=True)
    draw(512, maskable=True).save(OUT / "icon-maskable-512.png", optimize=True)


if __name__ == "__main__":
    main()
