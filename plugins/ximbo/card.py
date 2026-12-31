"""Le lecteur en image : pochette, titre, artiste, qui a demandé la chanson, volume, à suivre et progression.

Dessiné avec Pillow, dans un fil à part (environ 50 ms). Police Inter (SIL Open Font License 1.1, voir fonts/OFL.txt).
Sans Pillow, Ximbo garde son lecteur en texte : rien ne casse.
"""
from __future__ import annotations

import colorsys
import io
import json
import logging
from collections import OrderedDict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import aiohttp

try:
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps
except ImportError:  # pragma: no cover  (Pillow s'installe avec le plugin)
    Image = None  # type: ignore[assignment]

log = logging.getLogger("plugin.ximbo")

FONTS = Path(__file__).with_name("fonts")
W, H = 1200, 440                 # affichée à ~550 px de large dans Discord : tout est dessiné en double
PAD = 36
COVER = H - 2 * PAD              # 368
X0 = PAD + COVER + 46            # colonne de droite
X1 = W - PAD - 6
GREEN = (29, 185, 84)            # la couleur de Ximbo, quand la pochette en donne pas
WHITE = (255, 255, 255)


@dataclass
class NowPlaying:
    title: str
    artist: str
    cover: bytes | None = None
    requester: str | None = None     # None : ajoutée par l'autoplay
    volume: int = 100
    position: int = 0                # ms
    length: int = 0                  # ms
    paused: bool = False
    live: bool = False
    next_up: str | None = None       # « Titre — Artiste »
    queued: int = 0
    source: str = ""                 # « Spotify »
    effect: str | None = None        # filtre audio actif
    loop: str | None = None          # « Titre » ou « File »


def available() -> bool:
    return Image is not None and (FONTS / "Inter-SemiBold.otf").is_file()


# ---------------------------------------------------------------- texte
@lru_cache(maxsize=1)
def _coverage() -> list[tuple[int, int]]:
    try:
        return [tuple(r) for r in json.loads((FONTS / "coverage.json").read_text("utf-8"))]
    except (OSError, ValueError):
        return [(0x20, 0x7E)]


def _drawable(ch: str) -> bool:
    code = ord(ch)
    return any(lo <= code <= hi for lo, hi in _coverage())


def clean(text: str | None) -> str:
    """Le texte sans les caractères que la police a pas (japonais, emojis…), espaces remis d'aplomb."""
    kept = "".join(ch if _drawable(ch) else " " for ch in (text or ""))
    return " ".join(kept.split())


def fully_drawable(text: str | None) -> bool:
    return all(_drawable(ch) or ch.isspace() for ch in (text or ""))


@lru_cache(maxsize=32)
def font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS / f"Inter-{weight}.otf"), size)


def _width(text: str, f, tracking: float = 0) -> float:
    return f.getlength(text) + tracking * max(0, len(text) - 1)


def fit(text: str, f, width: float, tracking: float = 0) -> str:
    """Coupé avec « … » s'il dépasse."""
    if _width(text, f, tracking) <= width:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _width(text[:mid].rstrip() + "…", f, tracking) <= width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + "…"


def wrap(text: str, f, width: float, lines: int = 2) -> list[str]:
    """Au plus `lines` lignes, la dernière coupée avec « … » au besoin."""
    words, out = text.split(), []
    while words and len(out) < lines:
        line = words.pop(0)
        while words and _width(f"{line} {words[0]}", f) <= width:
            line = f"{line} {words.pop(0)}"
        out.append(line)
    if words:
        out[-1] = fit(f"{out[-1]} {' '.join(words)}", f, width)
    return [fit(line, f, width) for line in out]


def _text(draw: ImageDraw.ImageDraw, xy: tuple[float, float], text: str, f, fill, tracking: float = 0,
          anchor: str = "la") -> None:
    if not tracking:
        draw.text(xy, text, font=f, fill=fill, anchor=anchor)
        return
    x, y = xy
    if anchor[0] == "r":
        x -= _width(text, f, tracking)
    for ch in text:
        draw.text((x, y), ch, font=f, fill=fill, anchor="l" + anchor[1])
        x += f.getlength(ch) + tracking


def fmt(ms: int) -> str:
    s = max(0, int(ms // 1000))
    h, m, s = s // 3600, s // 60 % 60, s % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# ---------------------------------------------------------------- formes douces (dessinées en 4x puis réduites)
def _smooth(size: tuple[int, int], radius: float, fill, scale: int = 4) -> Image.Image:
    big = Image.new("RGBA", (size[0] * scale, size[1] * scale), (0, 0, 0, 0))
    ImageDraw.Draw(big).rounded_rectangle((0, 0, big.width - 1, big.height - 1), radius * scale, fill=fill)
    return big.resize(size, Image.LANCZOS)


@lru_cache(maxsize=1)
def _cover_mask() -> Image.Image:
    return _smooth((COVER, COVER), 26, (255, 255, 255, 255)).getchannel("A")


@lru_cache(maxsize=1)
def _cover_shadow() -> Image.Image:
    """L'ombre sous la pochette, floutée une fois pour toutes (seulement autour de la pochette)."""
    margin = 48
    patch = Image.new("RGBA", (COVER + 2 * margin, COVER + 2 * margin), (0, 0, 0, 0))
    patch.alpha_composite(_smooth((COVER, COVER), 26, (0, 0, 0, 170)), (margin, margin + 12))
    return patch.filter(ImageFilter.GaussianBlur(16))


def _shape(size: tuple[int, int], paint, scale: int = 4) -> Image.Image:
    big = Image.new("RGBA", (size[0] * scale, size[1] * scale), (0, 0, 0, 0))
    paint(ImageDraw.Draw(big), scale)
    return big.resize(size, Image.LANCZOS)


# ---------------------------------------------------------------- couleurs
def accent_of(cover: Image.Image | None) -> tuple[int, int, int]:
    """La couleur vive dominante de la pochette, éclaircie pour se lire sur le fond foncé."""
    if cover is None:
        return GREEN
    buckets: dict[int, list[float]] = {}
    raw = cover.convert("RGB").resize((36, 36)).tobytes()
    for i in range(0, len(raw), 3):
        r, g, b = raw[i], raw[i + 1], raw[i + 2]
        h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        if s < 0.28 or v < 0.22:
            continue
        acc = buckets.setdefault(int(h * 18) % 18, [0.0, 0.0, 0.0, 0.0])
        weight = s * v
        acc[0] += weight
        acc[1] += r * weight
        acc[2] += g * weight
        acc[3] += b * weight
    if not buckets:
        return (230, 230, 235)  # pochette en noir et blanc
    weight, r, g, b = max(buckets.values(), key=lambda a: a[0])
    h, s, v = colorsys.rgb_to_hsv(r / weight / 255, g / weight / 255, b / weight / 255)
    r, g, b = colorsys.hsv_to_rgb(h, max(s, 0.55), max(v, 0.92))
    return int(r * 255), int(g * 255), int(b * 255)


def _background(cover: Image.Image | None, accent: tuple[int, int, int]) -> Image.Image:
    if cover is not None:  # la pochette, floue et foncée : chaque chanson a son ambiance
        small = ImageOps.fit(cover.convert("RGB"), (W // 8, H // 8), Image.BILINEAR)
        bg = small.filter(ImageFilter.GaussianBlur(3)).resize((W, H), Image.BICUBIC)
        bg = ImageEnhance.Color(bg).enhance(1.25)
        bg = ImageEnhance.Brightness(bg).enhance(0.40)
    else:
        bg = Image.new("RGB", (W, H), tuple(int(c * 0.22) for c in accent))
    shade = Image.linear_gradient("L").rotate(90, expand=True).resize((W, H))  # foncé vers la droite, pour le texte
    dark = Image.new("RGB", (W, H), (10, 10, 14))
    bg = Image.composite(dark, bg, shade.point(lambda p: int(70 + p * 0.45)))
    return bg.convert("RGBA")


def _placeholder(accent: tuple[int, int, int]) -> Image.Image:
    """Pas de pochette : un carré aux couleurs de Ximbo avec une note de musique."""
    img = Image.new("RGB", (COVER, COVER), tuple(int(c * 0.55) for c in accent))
    glow = Image.linear_gradient("L").resize((COVER, COVER))
    img = Image.composite(Image.new("RGB", img.size, tuple(int(c * 0.25) for c in accent)), img, glow)

    def note(d: ImageDraw.ImageDraw, k: int) -> None:
        s = COVER * k
        d.ellipse((s * .30, s * .58, s * .46, s * .72), fill=(255, 255, 255, 235))
        d.ellipse((s * .56, s * .52, s * .72, s * .66), fill=(255, 255, 255, 235))
        d.rectangle((s * .425, s * .28, s * .46, s * .66), fill=(255, 255, 255, 235))
        d.rectangle((s * .685, s * .22, s * .72, s * .60), fill=(255, 255, 255, 235))
        d.polygon([(s * .425, s * .28), (s * .72, s * .22), (s * .72, s * .30), (s * .425, s * .36)], fill=(255, 255, 255, 235))
    img = img.convert("RGBA")
    img.alpha_composite(_shape((COVER, COVER), note))
    return img


# ---------------------------------------------------------------- le dessin
def render(np: NowPlaying) -> bytes:
    """La carte en JPEG (Discord arrondit lui-même les coins)."""
    cover = None
    if np.cover:
        try:
            cover = Image.open(io.BytesIO(np.cover))
            cover.load()
            cover = ImageOps.exif_transpose(cover).convert("RGB")
        except Exception:  # noqa: BLE001  (image abîmée : on dessine sans)
            cover = None
    accent = accent_of(cover)
    img = _background(cover, accent)

    # la pochette, avec une ombre douce
    shadow = _cover_shadow()
    img.alpha_composite(shadow, (max(0, PAD - 48), max(0, PAD - 48)),
                        (max(0, 48 - PAD), max(0, 48 - PAD)))
    art = ImageOps.fit(cover, (COVER, COVER), Image.LANCZOS).convert("RGBA") if cover is not None else _placeholder(accent)
    art.putalpha(_cover_mask())
    img.alpha_composite(art, (PAD, PAD))

    draw = ImageDraw.Draw(img)
    width = X1 - X0

    # état : ▶ EN LECTURE / ❚❚ EN PAUSE / ● EN DIRECT, et la source à droite
    y = PAD + 10
    state = "EN DIRECT" if np.live else "EN PAUSE" if np.paused else "EN LECTURE"
    label = font("SemiBold", 22)

    def icon(d: ImageDraw.ImageDraw, k: int) -> None:
        if np.live:
            d.ellipse((2 * k, 4 * k, 18 * k, 20 * k), fill=accent + (255,))
        elif np.paused:
            d.rounded_rectangle((3 * k, 3 * k, 8 * k, 21 * k), 1.5 * k, fill=accent + (255,))
            d.rounded_rectangle((12 * k, 3 * k, 17 * k, 21 * k), 1.5 * k, fill=accent + (255,))
        else:  # petit égaliseur
            for i, (top, bottom) in enumerate(((9, 21), (3, 21), (13, 21))):
                d.rounded_rectangle(((1 + i * 6.5) * k, top * k, (5.5 + i * 6.5) * k, bottom * k), 1.5 * k, fill=accent + (255,))
    img.alpha_composite(_shape((22, 24), icon), (X0, y - 1))
    _text(draw, (X0 + 32, y + 11), state, label, accent, tracking=2.5, anchor="lm")
    bits = [f"BOUCLE : {np.loop}" if np.loop else None, np.effect, np.source]
    extra = " · ".join(clean(x).upper() for x in bits if x and clean(x))
    if extra:
        small = font("SemiBold", 20)
        _text(draw, (X1, y + 11), fit(extra, small, width - 250, 2), small, (255, 255, 255, 150), tracking=2, anchor="rm")

    # titre (une ligne en gros, sinon deux un peu plus petites) et artiste
    title = clean(np.title) if fully_drawable(np.title) or len(clean(np.title)) >= 0.7 * len(np.title.strip()) else ""
    title = title or "Titre au-dessus ↑"  # japonais, emojis… : écrit en texte au-dessus de l'image
    big = font("ExtraBold", 60)
    if _width(title, big) <= width:
        lines, size, step = [title], 60, 70
    else:
        size, step = 50, 57
        lines = wrap(title, font("ExtraBold", size), width, 2)
    y = PAD + 54
    for line in lines:
        draw.text((X0 - 2, y), line, font=font("ExtraBold", size), fill=WHITE)
        y += step
    artist = font("Regular", 32)
    who = clean(np.artist) if fully_drawable(np.artist) or clean(np.artist) else ""
    draw.text((X0, y + 4), fit(who or "↑", artist, width), font=artist, fill=(255, 255, 255, 190))

    # trois cases : demandée par, volume, à suivre
    top, box_h, gap = H - PAD - 138, 82, 14
    widths = [210, 128]
    widths.append(width - sum(widths) - 2 * gap)
    cells = [("DEMANDÉE PAR", clean(np.requester) if np.requester else "Autoplay"),
             ("VOLUME", f"{np.volume} %"),
             (f"À SUIVRE · {np.queued}" if np.queued > 1 else "À SUIVRE",
              clean(np.next_up) if np.next_up and clean(np.next_up) else "Rien pour l'instant")]
    x = X0
    tag, value = font("SemiBold", 17), font("SemiBold", 27)
    for (name, text), w in zip(cells, widths):
        img.alpha_composite(_smooth((w, box_h), 16, (255, 255, 255, 22)), (x, top))
        _text(draw, (x + 18, top + 22), name, tag, (255, 255, 255, 140), tracking=1.8, anchor="lm")
        draw.text((x + 18, top + 56), fit(text, value, w - 36), font=value, fill=WHITE, anchor="lm")
        x += w + gap

    # progression
    bar_y = H - PAD - 34
    if np.live:
        img.alpha_composite(_smooth((width, 10), 5, accent + (200,)), (X0, bar_y))
    else:
        done = 0.0 if np.length <= 0 else min(1.0, max(0.0, np.position / np.length))
        img.alpha_composite(_smooth((width, 10), 5, (255, 255, 255, 52)), (X0, bar_y))
        filled = int(width * done)
        if filled >= 10:
            img.alpha_composite(_smooth((filled, 10), 5, accent + (255,) if not np.paused else accent + (150,)), (X0, bar_y))
        knob = _shape((30, 30), lambda d, k: d.ellipse((2 * k, 2 * k, 28 * k, 28 * k), fill=(255, 255, 255, 255)))
        img.alpha_composite(knob, (X0 + max(0, min(width - 30, filled - 15)), bar_y - 10))
        times = font("SemiBold", 20)
        draw.text((X0, bar_y + 38), fmt(np.position), font=times, fill=(255, 255, 255, 175), anchor="lm")
        draw.text((X1, bar_y + 38), fmt(np.length), font=times, fill=(255, 255, 255, 175), anchor="rm")

    out = io.BytesIO()
    img.convert("RGB").save(out, "JPEG", quality=90, subsampling=0, optimize=False)
    return out.getvalue()


# ---------------------------------------------------------------- pochettes
class Covers:
    """Les pochettes téléchargées (Spotify, YouTube), gardées en mémoire pour les prochaines mises à jour du lecteur."""

    def __init__(self, size: int = 48) -> None:
        self._items: OrderedDict[str, bytes | None] = OrderedDict()
        self._size = size
        self._http: aiohttp.ClientSession | None = None

    async def get(self, url: str | None) -> bytes | None:
        if not url or not url.startswith(("https://", "http://")):
            return None
        if url in self._items:
            self._items.move_to_end(url)
            return self._items[url]
        data = None
        try:
            if self._http is None or self._http.closed:
                self._http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8))
            async with self._http.get(url) as r:
                if r.status == 200 and (r.content_length or 0) <= 4_000_000:
                    data = await r.content.read(4_000_001)
                    data = data if len(data) <= 4_000_000 else None
        except (aiohttp.ClientError, TimeoutError) as e:
            log.debug("Pochette pas téléchargée (%s) : %s", url, e)
        self._items[url] = data
        while len(self._items) > self._size:
            self._items.popitem(last=False)
        return data

    async def close(self) -> None:
        if self._http is not None:
            await self._http.close()
