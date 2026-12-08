"""Animated 'spiders hanging from the top' strip for the VoiceMaster panel.

Drawn once with Pillow (no image files needed), cached in memory, and sent as a
GIF attachment that Discord plays inside the first embed of the panel message.
"""
import io
import math

try:
    from PIL import Image, ImageDraw
except ImportError:          # Pillow missing -> panel just posts without spiders
    Image = ImageDraw = None

SPIDER_NAME = "vm_spiders.gif"

W, H = 900, 230               # final size
SS = 2                        # supersampling for smooth edges
FRAMES = 28
FRAME_MS = 70

BG = (11, 10, 16)             # matches the dark banner
WEB = (58, 16, 18)
THREAD = (150, 150, 160)
RED = (224, 49, 49)
DARK_RED = (140, 25, 28)
EYE = (255, 255, 255)

# (x, thread length, size, phase)  -> spiders hanging at different heights
SPIDERS = [
    (110, 70, 1.05, 0.0),
    (300, 135, 1.45, 1.7),
    (470, 55, 0.85, 3.1),
    (640, 120, 1.25, 4.4),
    (810, 85, 1.0, 5.6),
]

_cache = None


def _web_corner(d, ox, oy, flip):
    """A faint cobweb in a top corner."""
    sx = -1 if flip else 1
    rays = [0, 15, 35, 55, 75, 90]
    reach = 170 * SS
    for a in rays:
        r = math.radians(a)
        d.line([(ox, oy), (ox + sx * math.cos(r) * reach, oy + math.sin(r) * reach)], fill=WEB, width=SS)
    for k in range(1, 6):
        rad = k * 32 * SS
        pts = [(ox + sx * math.cos(math.radians(a)) * rad, oy + math.sin(math.radians(a)) * rad) for a in rays]
        d.line(pts, fill=WEB, width=SS)


def _spider(d, cx, cy, s, t):
    """One spider centred at (cx, cy); s = scale, t = leg-wiggle phase."""
    k = s * SS
    for side in (-1, 1):
        for i in range(4):
            wig = math.sin(t * 2 + i * 0.9 + (0 if side < 0 else 1.3)) * 3 * k
            row = (i - 1.5)
            start = (cx + side * 4 * k, cy + row * 3 * k)
            knee = (cx + side * (17 + (i % 2) * 4) * k, cy + row * 8 * k - 13 * k + wig)
            foot = (cx + side * (28 + (i % 2) * 3) * k, cy + row * 13 * k + 7 * k + wig)
            d.line([start, knee, foot], fill=RED, width=max(2, int(2.2 * k)), joint="curve")
    d.ellipse([cx - 9 * k, cy - 6 * k, cx + 9 * k, cy + 18 * k], fill=RED)          # abdomen
    d.ellipse([cx - 5 * k, cy - 16 * k, cx + 5 * k, cy - 5 * k], fill=DARK_RED)     # head
    d.polygon([(cx - 3 * k, cy + 3 * k), (cx + 3 * k, cy + 3 * k), (cx, cy + 8 * k)], fill=DARK_RED)
    d.polygon([(cx - 3 * k, cy + 13 * k), (cx + 3 * k, cy + 13 * k), (cx, cy + 8 * k)], fill=DARK_RED)
    for ex in (-2.2, 2.2):
        d.ellipse([cx + ex * k - 1.1 * k, cy - 12 * k - 1.1 * k, cx + ex * k + 1.1 * k, cy - 12 * k + 1.1 * k], fill=EYE)


def _frame(n):
    img = Image.new("RGB", (W * SS, H * SS), BG)
    d = ImageDraw.Draw(img)
    _web_corner(d, 0, 0, False)
    _web_corner(d, W * SS, 0, True)
    phase = 2 * math.pi * n / FRAMES
    for x, length, size, ph in SPIDERS:
        bob = math.sin(phase + ph) * 11
        sway = math.sin(phase * 1 + ph * 1.3) * 3
        body_y = length + 22 * size + bob
        cx = x + sway
        d.line([(x * SS, 0), (cx * SS, (body_y - 16 * size) * SS)], fill=THREAD, width=SS)
        _spider(d, cx * SS, body_y * SS, size, phase + ph)
    return img.resize((W, H), Image.LANCZOS)


def _build() -> bytes:
    frames = [_frame(i) for i in range(FRAMES)]
    pal = [f.quantize(colors=48, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE) for f in frames]
    buf = io.BytesIO()
    pal[0].save(buf, format="GIF", save_all=True, append_images=pal[1:],
                duration=FRAME_MS, loop=0, optimize=True, disposal=1)
    return buf.getvalue()


def spiders_file():
    """A fresh discord.File with the animated strip, or None if Pillow isn't installed."""
    import discord
    global _cache
    if Image is None:
        return None
    if _cache is None:
        _cache = _build()
    return discord.File(io.BytesIO(_cache), filename=SPIDER_NAME)


if __name__ == "__main__":      # python vm_spiders.py  -> writes a preview GIF
    open("spiders_preview.gif", "wb").write(_build() if Image else b"")
    print("wrote spiders_preview.gif")
