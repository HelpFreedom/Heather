"""Иконки приложения «Хизер» из её портрета — тот же кадр лица, что в трее (tray.py).

  python3 make_icons.py <portrait.jpg> <res-папка>

Пишет mipmap-*/ic_launcher.png и ic_launcher_round.png (круг) для старых лаунчеров и
адаптивную иконку (mipmap-anydpi-v26): лицо на весь передний слой, лаунчер сам вырежет круг
или «каплю». Сами картинки в git не попадают (её портрет живёт в её папке).
"""

import sys
from pathlib import Path

from PIL import Image, ImageDraw

LEGACY = {"mdpi": 48, "hdpi": 72, "xhdpi": 96, "xxhdpi": 144, "xxxhdpi": 192}
ADAPTIVE = {"mdpi": 108, "hdpi": 162, "xhdpi": 216, "xxhdpi": 324, "xxxhdpi": 432}


def face(path: Path) -> Image.Image:
    img = Image.open(path).convert("RGBA")
    w, h = img.size
    side = int(min(w, h) * 0.56)                    # как в tray.py: лицо чуть выше середины
    cx, cy = w // 2, int(h * 0.47)
    x0, y0 = max(cx - side // 2, 0), max(cy - side // 2, 0)
    return img.crop((x0, y0, x0 + side, y0 + side))


def circle(img: Image.Image, size: int) -> Image.Image:
    big = img.resize((size * 4, size * 4), Image.LANCZOS)
    mask = Image.new("L", big.size, 0)
    ImageDraw.Draw(mask).ellipse((0, 0, big.size[0] - 1, big.size[1] - 1), fill=255)
    out = Image.new("RGBA", big.size, (0, 0, 0, 0))
    out.paste(big, (0, 0), mask)
    return out.resize((size, size), Image.LANCZOS)


def main() -> None:
    src, res = Path(sys.argv[1]), Path(sys.argv[2])
    f = face(src)
    for dens, size in LEGACY.items():
        d = res / f"mipmap-{dens}"
        d.mkdir(parents=True, exist_ok=True)
        c = circle(f, size)
        c.save(d / "ic_launcher.png")
        c.save(d / "ic_launcher_round.png")
        # передний слой адаптивной иконки: лицо на весь слой (108 dp; видно ~72 dp в центре —
        # поэтому кадр чуть шире, чтобы в маску попало всё лицо)
        a = ADAPTIVE[dens]
        wide = Image.open(src).convert("RGBA")
        w, h = wide.size
        side = int(min(w, h) * 0.78)
        cx, cy = w // 2, int(h * 0.47)
        x0, y0 = max(min(cx - side // 2, w - side), 0), max(min(cy - side // 2, h - side), 0)
        wide.crop((x0, y0, x0 + side, y0 + side)).resize((a, a), Image.LANCZOS).save(
            d / "ic_launcher_fg.png")
    any_dir = res / "mipmap-anydpi-v26"
    any_dir.mkdir(parents=True, exist_ok=True)
    xml = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">\n'
           '    <background android:drawable="@color/icon_bg"/>\n'
           '    <foreground android:drawable="@mipmap/ic_launcher_fg"/>\n'
           '</adaptive-icon>\n')
    for name in ("ic_launcher.xml", "ic_launcher_round.xml"):
        (any_dir / name).write_text(xml)


if __name__ == "__main__":
    main()
