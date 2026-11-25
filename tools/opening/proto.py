#!/usr/bin/env python3
"""Prototype of the XFRAME opening: a truecolor half-block logo, [X]FRAME.
Draws layers with PIL at high resolution, shades them with numpy, and writes
PNG previews (each logical pixel = half a terminal cell, shown as a square)."""
import sys
from pathlib import Path
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageFilter

OUT = Path("/tmp/xframe-opening-preview")
OUT.mkdir(exist_ok=True)
SS = 6                                   # supersample
CRISP = 0.85                             # 1 = hard pixel edges, 0 = smooth averaged edges
GLOW = 0.30                              # strength of the soft light around the art
FONT = "/usr/share/fonts/truetype/noto/NotoSansDisplay-BlackItalic.ttf"
if not Path(FONT).exists():
    FONT = "/usr/share/fonts/truetype/noto/NotoSansDisplay-Black.ttf"


STYLE = {}                               # overrides for one variant; see samples.py


def S(key, default):
    return STYLE.get(key, default)


def hexrgb(h):
    h = h.lstrip("#")
    return np.array([int(h[i:i + 2], 16) for i in (0, 2, 4)], float) / 255


def ramp(stops, t):
    """Colour ramp: stops = [(pos, hex)], t array in 0..1 -> rgb array."""
    t = np.clip(t, 0, 1)
    out = np.zeros(t.shape + (3,))
    for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
        m = (t >= p0) & (t <= p1)
        k = ((t - p0) / max(p1 - p0, 1e-9))[..., None]
        out = np.where(m[..., None], hexrgb(c0) * (1 - k) + hexrgb(c1) * k, out)
    return out


def hsv(h, s, v):
    """Arrays of hue (turns), saturation, value -> rgb array."""
    h = (h % 1.0) * 6
    i = np.floor(h)
    f = h - i
    s = np.broadcast_to(s, h.shape)
    v = np.broadcast_to(v, h.shape)
    p, q, t = v * (1 - s), v * (1 - s * f), v * (1 - s * (1 - f))
    i = i.astype(int) % 6
    r = np.choose(i, [v, q, p, p, t, v])
    g = np.choose(i, [t, v, v, q, p, p])
    b = np.choose(i, [p, p, t, v, v, q])
    return np.dstack([r, g, b])


def blur(a, r):
    im = Image.fromarray((np.clip(a, 0, 1) * 255).astype("uint8"))
    return np.asarray(im.filter(ImageFilter.GaussianBlur(r)), float) / 255


def shift(a, dx, dy):
    out = np.zeros_like(a)
    h, w = a.shape
    xs, xd = (0, dx) if dx >= 0 else (-dx, 0)
    ys, yd = (0, dy) if dy >= 0 else (-dy, 0)
    out[yd:h - ys, xd:w - xs] = a[ys:h - yd, xs:w - xd]
    return out


def build(W, H):
    """Layers at W*SS x H*SS. Returns dict of float masks.
    One word, XFRAME, in one typeface; by default the X sits inside four corner brackets
    that hug it and FRAME follows with the normal letter gap: [X]FRAME, no hole between."""
    w, h = W * SS, H * SS
    u = SS                                # one logical pixel
    small = H < 20                        # the short logos: less margin, thinner 3D edge, no haze
    mode = S("brackets", "corners")       # corners | glyph | none | block
    tiny = H <= 8
    t = int((0.7 if tiny else 1.0 if small else 1.5) * u)  # bracket thickness
    inner = int((0.8 if small else 1.4) * u)   # air between the X and its brackets
    gap = int(S("gap", 1.0) * u)          # between letters, and between the bracket and F
    left = int(1.0 * u)
    px = int((H - (4 if small else 9)) * u * 1.40 * S("scale", 1.0))
    probe = ImageDraw.Draw(Image.new("L", (w, h), 0))
    word_text = S("word", "FRAME")
    x_text = S("x", "X")
    while True:                           # largest size whose whole mark fits the width
        L = {"small": small}
        font = ImageFont.truetype(S("font", FONT), px)
        bbox = probe.textbbox((0, 0), x_text + word_text, font=font)
        ty = (h - (bbox[3] - bbox[1])) // 2 - bbox[1] - int((0.4 if small else 0.8) * u)
        L["word_top"], L["word_bot"] = (ty + bbox[1]) / u, (ty + bbox[3]) / u
        zero = np.zeros((h, w))
        if mode == "glyph":               # real [ and ] of the typeface
            im = Image.new("L", (w, h), 0)
            d = ImageDraw.Draw(im)
            d.text((left, ty), "[", font=font, fill=255)
            gx = left + d.textlength("[", font=font) + gap // 2
            rb = gx + d.textlength(x_text, font=font) + gap // 2
            d.text((rb, ty), "]", font=font, fill=255)
            L["brackets"] = np.asarray(im, float) / 255
            x0, x1 = left, int(rb + d.textlength("]", font=font))
            y0, y1 = int(ty + bbox[1]), int(ty + bbox[3])
        elif mode == "none":
            gx = left
            L["brackets"] = zero
            gb = probe.textbbox((gx, ty), x_text, font=font)
            x0, x1, y0, y1 = left, int(gb[2]), int(gb[1]), int(gb[3])
        else:                             # corners, or a filled block behind the X
            gx = left + t + inner
            gb = probe.textbbox((gx, ty), x_text, font=font)
            x0, x1 = left, int(gb[2] + inner + t)
            y0, y1 = max(int(gb[1] - inner - t), 0), min(int(gb[3] + inner + t), h - int(1.2 * u))
            box = Image.new("L", (w, h), 0)
            d = ImageDraw.Draw(box)
            if mode == "block":
                d.rounded_rectangle((x0, y0, x1, y1), radius=int(1.2 * u), fill=255)
            else:
                arm_x, arm_y = int((x1 - x0) * 0.30), int((y1 - y0) * 0.30)
                for cx, cy, sx, sy in ((x0, y0, 1, 1), (x1, y0, -1, 1), (x0, y1, 1, -1), (x1, y1, -1, -1)):
                    d.rectangle(sorted_box(cx, cy, cx + sx * arm_x, cy + sy * t), fill=255)
                    d.rectangle(sorted_box(cx, cy, cx + sx * t, cy + sy * arm_y), fill=255)
            L["brackets"] = np.asarray(box, float) / 255
        im = Image.new("L", (w, h), 0)
        ImageDraw.Draw(im).text((gx, ty), x_text, font=font, fill=255)
        glyph = np.asarray(im, float) / 255
        if S("x_style", "strokes") == "strokes":       # the first design: a drawn X between brackets
            full = S("full_brackets", True)          # real [ ] shapes instead of four corners
            size = (H - (3 if small else 6)) * u
            x0 = y0 = (1 if small else 3) * u
            y1 = y0 + size
            x1 = x0 + (int(size * (1.60 if tiny else 1.34)) if full else size)
            box = Image.new("L", (w, h), 0)
            d = ImageDraw.Draw(box)
            if full:
                arm = int(1.8 * u) if tiny else int(max(2.6 * u, size * 0.28))
                for cx, sx in ((x0, 1), (x1, -1)):
                    d.rectangle(sorted_box(cx, y0, cx + sx * t, y1), fill=255)            # the upright
                    d.rectangle(sorted_box(cx, y0, cx + sx * arm, y0 + t), fill=255)      # top arm
                    d.rectangle(sorted_box(cx, y1, cx + sx * arm, y1 - t), fill=255)      # bottom arm
                pad_x, pad_y = (t + int(1.5 * u), int(size * 0.14)) if tiny else (t + int(1.7 * u), int(size * 0.17))
            else:
                arm = int(size * 0.30)
                for cx, cy, sx, sy in ((x0, y0, 1, 1), (x1, y0, -1, 1), (x0, y1, 1, -1), (x1, y1, -1, -1)):
                    d.rectangle(sorted_box(cx, cy, cx + sx * arm, cy + sy * t), fill=255)
                    d.rectangle(sorted_box(cx, cy, cx + sx * t, cy + sy * arm), fill=255)
                pad_x = pad_y = int(size * 0.22)
            L["brackets"] = np.asarray(box, float) / 255
            thick = int(1.25 * u) if tiny else int(size * (0.19 if full else 0.20))
            im = Image.new("L", (w, h), 0)
            d = ImageDraw.Draw(im)
            d.line((x0 + pad_x, y0 + pad_y, x1 - pad_x, y1 - pad_y), fill=255, width=thick)
            d.line((x1 - pad_x, y0 + pad_y, x0 + pad_x, y1 - pad_y), fill=255, width=thick)
            glyph = np.asarray(im, float) / 255
        if mode == "block":               # the X is cut out of the block
            glyph, L["brackets"] = np.clip(L["brackets"] - glyph, 0, 1), zero
        L["x1"] = L["x2"] = glyph
        L["emblem_box"] = (x0 / u, y0 / u, max(x1 - x0, y1 - y0) / u)
        L["emblem_rect"] = (x0, y0, x1, y1)
        tx = x1 + gap
        im = Image.new("L", (w, h), 0)
        d = ImageDraw.Draw(im)
        x = tx
        for ch in word_text:
            d.text((x, ty), ch, font=font, fill=255)
            x += d.textlength(ch, font=font) + gap
        L["word"] = np.asarray(im, float) / 255
        L["word_x0"], L["word_x1"] = tx / u, x / u
        if x <= (W - 2) * u or px <= 8:
            return L
        px -= 2


def sorted_box(ax, ay, bx, by):
    return (min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))


def shade(L, W, H, bg, t=None):
    """One frame. t in seconds, None = the final still. Returns HxWx3 uint8."""
    w, h = W * SS, H * SS
    u = SS
    yy, xx = np.mgrid[0:h, 0:w].astype(float)
    T = 99.0 if t is None else t

    def ease(a, b):
        k = np.clip((T - a) / (b - a), 0, 1)
        return k * k * (3 - 2 * k)

    canvas = np.zeros((h, w, 3)) + bg
    ex, ey, size = L["emblem_box"]
    rx0, ry0, rx1, ry1 = L["emblem_rect"]
    cx, cy = (rx0 + rx1) / 2, (ry0 + ry1) / 2
    hw, hh = (rx1 - rx0) / 2, (ry1 - ry0) / 2

    # --- reveal masks ---------------------------------------------------------
    pb = ease(0.00, 0.35)                 # brackets grow out of the corners
    reach = np.maximum(np.abs(xx - cx), np.abs(yy - cy)) / (size / 2 * u)
    edge = 1 - np.minimum(np.abs(np.abs(xx - cx) - hw), np.abs(np.abs(yy - cy) - hh)) / (size * 0.32 * u)
    brackets = L["brackets"] * (edge > 1 - pb * 1.05)
    p1, p2 = ease(0.12, 0.38), ease(0.24, 0.50)
    d1 = ((xx - cx) + (yy - cy)) / (size * u) + 0.5       # along stroke 1
    d2 = (-(xx - cx) + (yy - cy)) / (size * u) + 0.5      # along stroke 2
    x1 = L["x1"] * (d1 < p1 * 1.02)
    x2 = L["x2"] * (d2 < p2 * 1.02)
    xmask = np.maximum(x1, x2)
    wx0, wx1 = L["word_x0"] * u, L["word_x1"] * u
    ps = ease(0.36, 1.00)
    sweep = wx0 - 4 * u + ps * (wx1 - wx0 + 12 * u)       # sweep bar position
    slant = sweep + (h / 2 - yy) * 0.35                    # the bar leans like the letters
    word = L["word"] * (xx < slant)

    # --- glow behind everything ----------------------------------------------
    face_all = np.clip(word + xmask + brackets * 0.6, 0, 1)
    glow = (blur(face_all, 2.4 * u) * 0.55 + blur(face_all, 1.0 * u) * 0.25) * GLOW / 0.55 * (0.45 if L["small"] else 1)
    # the rainbow: hue runs left to right over the whole logo, red at the X to violet at the E.
    # While it plays the colours slide along and settle.
    span = (L["word_x1"] * u - ex * u)
    gy = (yy - L["word_top"] * u) / ((L["word_bot"] - L["word_top"]) * u)
    gyc = np.clip(gy, 0, 1)
    along = gyc if S("hue", "x") == "y" else (xx - ex * u) / span + (yy / h) * 0.05
    hue = S("hue_from", 0.0) + along * S("hue_span", 0.80) - 0.30 * (1 - ease(0.2, 1.5))
    flat, neon = S("flat", False), S("neon", False)
    glow = glow * (0 if flat else S("glow", 1.0))
    canvas += glow[..., None] * hsv(hue, 0.85, 1.0) * (0.9 + 0.25 * ease(1.0, 1.2) * (1 - ease(1.2, 1.5)))

    # --- extrusion (down-right) ----------------------------------------------
    def extrude(mask, depth):
        out = np.zeros_like(mask)
        for i in range(1, int(depth * u) + 1):
            out = np.maximum(out, shift(mask, i, i))
        return out
    for mask, depth in (() if flat or neon else ((word, 1.0 if L["small"] else 2.2), (xmask, 0.8 if L["small"] else 1.8))):
        ext = np.clip(extrude(mask, depth) - mask, 0, 1)
        col = hsv(hue, 0.90, 0.34 - 0.14 * (yy / h))
        canvas = canvas * (1 - ext[..., None]) + col * ext[..., None]

    # --- faces ----------------------------------------------------------------
    word_col = hsv(hue, np.clip(0.30 + 0.75 * gyc, 0, 0.95), 1.0 - 0.22 * gyc)
    top = np.clip(word - shift(word, 0, int(0.9 * u)), 0, 1)             # top edge light
    light = 0.0 if flat or neon else 0.55
    word_col = word_col * (1 - light * top[..., None]) + light * top[..., None]
    if flat:
        word_col = hsv(hue, 0.78, 1.0)
    if neon:                              # dark letters with a bright rim
        def rim(mask):
            inside = mask
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                inside = np.minimum(inside, shift(mask, dx * int(0.9 * u), dy * int(0.9 * u)))
            return np.clip(mask - inside, 0, 1)
        r = rim(word)[..., None]
        word_col = hsv(hue, 0.85, 0.20) * (1 - r) + hsv(hue, 0.45, 1.0) * r
    canvas = canvas * (1 - word[..., None]) + word_col * word[..., None]

    gd = np.clip(((xx - cx) + (yy - cy)) / (size * u) + 0.5, 0, 1)
    x_col = hsv(hue, np.clip(0.05 + 1.1 * gd, 0, 0.92), 1.0 - 0.15 * gd)
    if S("x_white", False):
        x_col = np.zeros_like(x_col) + (1.0 - 0.25 * gyc)[..., None]
    if flat:
        x_col = hsv(hue, 0.78, 1.0)
    if neon:
        r = rim(xmask)[..., None]
        x_col = hsv(hue, 0.85, 0.20) * (1 - r) + hsv(hue, 0.45, 1.0) * r
    canvas = canvas * (1 - xmask[..., None]) + x_col * xmask[..., None]
    b_col = hsv(hue + 0.04, 0.55 + 0.25 * (yy / h), 1.0 - 0.18 * (yy / h))
    canvas = canvas * (1 - brackets[..., None]) + b_col * brackets[..., None]

    # --- scanlines: every other logical row a touch darker on the art ----------
    art = np.clip(word + xmask, 0, 1)
    rows = ((yy // u) % 2 == 1)
    canvas *= 1 - (0.0 if L["small"] else 0.10) * (art * rows)[..., None]

    if t is not None:
        # hot edge of the sweep + just-revealed letters still glowing
        if 0 < ps < 1:
            dist = slant - xx
            heat = np.exp(-np.clip(dist, 0, None) / (7 * u)) * (dist >= 0) * L["word"]
            canvas += heat[..., None] * 0.85
            bar = np.exp(-(dist / (1.1 * u)) ** 2) * (np.abs(yy - h / 2) < h * 0.44)
            canvas += bar[..., None] * 0.95
            canvas += (blur(bar, 2.5 * u) * 0.5)[..., None] * hsv(hue, 0.6, 1.0)
        # flash when each X stroke lands
        for a in (0.38, 0.50):
            f = np.exp(-((T - a) / 0.06) ** 2) if T >= a - 0.1 else 0
            canvas += (xmask * f * 0.6)[..., None]
        # one diagonal shine across the finished logo
        sp = ease(1.00, 1.45)
        if 0 < sp < 1:
            pos = -0.2 * w + sp * 1.4 * w
            band = np.exp(-(((xx + (h - yy) * 0.9) - pos) / (5 * u)) ** 2)
            canvas += (band * np.clip(L["word"] + xmask, 0, 1) * 0.75)[..., None]

    canvas = np.clip(canvas, 0, 1)
    # Two logical pixels per half-block column (quadrant characters): blocks are SS/2 wide, SS tall.
    # Sample the middle of each block instead of averaging it: hard, crisp edges, no smear.
    bx = SS // 2
    blocks = canvas.reshape(H, SS, W * 2, bx, 3)
    core = blocks[:, SS // 2 - 1:SS // 2 + 1, :, bx // 2:bx // 2 + 1].mean(axis=(1, 3))
    soft = blocks.mean(axis=(1, 3))
    small = core * CRISP + soft * (1 - CRISP)
    return (small * 255 + 0.5).astype("uint8")


def preview(frame, scale=8):
    return Image.fromarray(frame).resize((frame.shape[1] * scale // 2, frame.shape[0] * scale), Image.NEAREST)


def main():
    W, H = (int(sys.argv[1]), int(sys.argv[2])) if len(sys.argv) > 2 else (104, 26)
    L = build(W, H)
    for name, bg in (("aubergine", "#300a24"), ("black", "#0c0c0c")):
        bgc = hexrgb(bg)
        still = shade(L, W, H, bgc)
        preview(still).save(OUT / f"still-{name}-{W}x{H}.png")
        times = [0.10, 0.30, 0.45, 0.60, 0.80, 0.95, 1.20, 1.60]
        sheet = Image.new("RGB", (W * 6 * 2 + 30, (H * 6 + 10) * 4), bg)
        for i, tt in enumerate(times):
            f = preview(shade(L, W, H, bgc, tt), 6)
            sheet.paste(f, (10 + (i % 2) * (W * 6 + 10), 5 + (i // 2) * (H * 6 + 10)))
        sheet.save(OUT / f"sheet-{name}-{W}x{H}.png")
    print("ok", W, H)


if __name__ == "__main__":
    main()
