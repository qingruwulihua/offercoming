"""生成 macOS 应用图标 resources/AppIcon.icns。"""

from __future__ import annotations

import tempfile
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
RESOURCES = ROOT / "resources"
ICNS = RESOURCES / "AppIcon.icns"


def _draw_master(size: int = 1024) -> Image.Image:
    """Draw the same five voice bars and amber dot as the console, without fonts."""
    canvas = Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(canvas)
    inset = round(size * .096)
    edge = size - inset
    radius = round(size * .195)
    origin, unit = inset, (edge - inset) / 36

    def point(x, y):
        return round(origin + unit * x), round(origin + unit * y)

    # Build the rounded background at full resolution for the smaller icon sizes.
    mask = Image.new("L", canvas.size)
    ImageDraw.Draw(mask).rounded_rectangle((inset, inset, edge, edge), radius, fill=255)
    for y in range(inset, edge + 1):
        t = (y - inset) / (edge - inset)
        rgb = tuple(round(a + (b - a) * t) for a, b in ((22, 5), (151, 79), (129, 72)))
        draw.line((inset, y, edge, y), fill=rgb)
    canvas.putalpha(mask)
    for x, start, stop in ((8, 16, 21), (13, 11, 25), (18, 7, 29), (23, 13, 23), (28, 17, 20)):
        bar = (point(x - 1.45, start - 1.45), point(x + 1.45, stop + 1.45))
        draw.rounded_rectangle(bar, round(1.45 * unit), fill="#f5fffc")
    draw.ellipse((point(25.9, 7.9), point(30.1, 12.1)), fill="#ffc285")
    return canvas


def main() -> int:
    RESOURCES.mkdir(parents=True, exist_ok=True)
    master = _draw_master()
    master.save(RESOURCES / "AppIcon.png", optimize=True)
    if sys.platform == "darwin":
        with tempfile.TemporaryDirectory() as tmp:
            iconset = Path(tmp) / "AppIcon.iconset"
            iconset.mkdir()
            for px in (16, 32, 128, 256, 512):
                for scale, suffix in ((1, ""), (2, "@2x")):
                    size = px * scale
                    icon = master.resize((size, size), Image.Resampling.LANCZOS)
                    icon.save(iconset / f"icon_{px}x{px}{suffix}.png", optimize=True)
            subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(ICNS)], check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
