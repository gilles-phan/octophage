"""Génère les visuels de l'app à partir de la planche de marque.

Dépendances (développement uniquement) : Pillow, numpy.
    python3 scripts/make_icons.py

Entrée  : assets/brand/octophage-brand-sheet.jpg (logo principal recadré)
Sorties : octophage/web/img/logo.png, favicon.png
          packaging/macos/OctoPhage.icns, packaging/windows/OctoPhage.ico,
          assets/brand/app-icon-1024.png
"""

from collections import deque
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
SHEET = ROOT / "assets" / "brand" / "octophage-brand-sheet.jpg"
LOGO_BOX = (325, 270, 855, 780)  # logo principal dans la planche (2000 x 1125)


def cutout(im: Image.Image) -> Image.Image:
    """Rend transparent le fond blanc relié aux bords ; le blanc de la pieuvre,
    entouré par le contour sombre, est conservé."""
    a = np.asarray(im.convert("RGB")).astype(np.float32)
    mn = a.min(axis=2)
    light = mn > 225
    h, w = light.shape
    bg = np.zeros_like(light)
    q = deque()
    for x in range(w):
        for y in (0, h - 1):
            if light[y, x] and not bg[y, x]:
                bg[y, x] = True
                q.append((y, x))
    for y in range(h):
        for x in (0, w - 1):
            if light[y, x] and not bg[y, x]:
                bg[y, x] = True
                q.append((y, x))
    while q:  # remplissage 4-connexe
        y, x = q.popleft()
        for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            ny, nx = y + dy, x + dx
            if 0 <= ny < h and 0 <= nx < w and light[ny, nx] and not bg[ny, nx]:
                bg[ny, nx] = True
                q.append((ny, nx))
    # Anneau de transition : alpha déduit de la « blancheur », couleur dé-mélangée du blanc.
    ring = np.asarray(Image.fromarray((bg * 255).astype(np.uint8)).filter(ImageFilter.MaxFilter(5))) > 0
    alpha = np.ones_like(mn)
    alpha[bg] = 0
    edge = ring & ~bg
    alpha[edge] = np.clip((255 - mn[edge]) / 70.0, 0, 1)
    rgb = a.copy()
    m = edge & (alpha > 0)
    for c in range(3):
        rgb[..., c][m] = np.clip((a[..., c][m] - (1 - alpha[m]) * 255) / alpha[m], 0, 255)
    out = Image.fromarray(np.dstack([rgb, alpha * 255]).astype(np.uint8), "RGBA")
    return out.crop(out.getbbox())


def square(img: Image.Image, size: int, fill: float = 1.0) -> Image.Image:
    """Centre ``img`` dans un carré transparent de ``size`` px (occupation ``fill``)."""
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    target = int(size * fill)
    scale = target / max(img.size)
    logo = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    canvas.alpha_composite(logo, ((size - logo.width) // 2, (size - logo.height) // 2))
    return canvas


def app_icon(logo: Image.Image, size: int = 1024) -> Image.Image:
    """Icône façon macOS : plaque blanche arrondie (grille Apple : 824 px sur 1024),
    légère ombre portée, logo centré."""
    s = size / 1024
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    body = (round(100 * s), round(100 * s), round(924 * s), round(924 * s))
    radius = round(185 * s)
    shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (body[0], body[1] + round(12 * s), body[2], body[3] + round(12 * s)), radius, fill=(0, 0, 0, 70))
    canvas.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(round(18 * s))))
    plate = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    grad = Image.linear_gradient("L").resize((size, size)).point(lambda v: 255 - v // 14)
    white = Image.merge("RGBA", (grad, grad, grad, Image.new("L", (size, size), 255)))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(body, radius, fill=255)
    plate.paste(white, (0, 0), mask)
    canvas.alpha_composite(plate)
    canvas.alpha_composite(square(logo, round(700 * s)), (round(162 * s), round(162 * s)))
    return canvas


def main() -> None:
    sheet = Image.open(SHEET)
    logo = cutout(sheet.crop(LOGO_BOX))
    web = ROOT / "octophage" / "web" / "img"
    web.mkdir(parents=True, exist_ok=True)
    square(logo, 512).save(web / "logo.png", optimize=True)
    square(logo, 64, fill=0.98).save(web / "favicon.png", optimize=True)
    icon = app_icon(logo)
    icon.save(ROOT / "assets" / "brand" / "app-icon-1024.png", optimize=True)
    (ROOT / "packaging" / "macos").mkdir(parents=True, exist_ok=True)
    icon.save(ROOT / "packaging" / "macos" / "OctoPhage.icns")
    (ROOT / "packaging" / "windows").mkdir(parents=True, exist_ok=True)
    square(logo, 256).save(ROOT / "packaging" / "windows" / "OctoPhage.ico",
                           sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print("Visuels générés.")


if __name__ == "__main__":
    main()
