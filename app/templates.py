"""Motion-design ad templates, rendered on the CPU with Pillow and streamed into ffmpeg.

render(template, cutout_png, out_path, headline, subline, badge, colors, logo_path, duration)

Templates: premium | sale | natural. The product is only ever scaled uniformly and moved a little,
so its label is never distorted. All text is drawn here (perfect spelling, no AI text).
Everything static is rendered once; per frame we only crop/scale/composite small layers and write
the frame straight into ffmpeg's stdin, so memory stays flat (one frame at a time).
"""
import colorsys
import glob
import io
import math
import os
import random
import subprocess

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

W, H, FPS = 720, 1280, 25
TEMPLATES = ("premium", "sale", "natural")


# ------------------------------------------------------------------ fonts

def _find_font(*names):
    for n in names:
        hits = glob.glob(f"/usr/share/fonts/**/{n}", recursive=True)
        if hits:
            return hits[0]
    return os.environ.get("FONT", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")


FONT_BLACK = _find_font("Montserrat-ExtraBold.otf", "Montserrat-ExtraBold.ttf", "DejaVuSans-Bold.ttf")
FONT_BOLD = _find_font("Montserrat-Bold.otf", "Montserrat-Bold.ttf", "DejaVuSans-Bold.ttf")
FONT_MEDIUM = _find_font("Montserrat-SemiBold.otf", "Montserrat-SemiBold.ttf", "DejaVuSans-Bold.ttf")
_font_cache = {}


def _font(path, size):
    key = (path, size)
    if key not in _font_cache:
        _font_cache[key] = ImageFont.truetype(path, size)
    return _font_cache[key]


def _wrap(text, font, max_w):
    words, lines, cur = text.split(), [], ""
    for w in words:
        test = (cur + " " + w).strip()
        if font.getlength(test) <= max_w or not cur:
            cur = test
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _fit(text, path, max_w, max_h, max_size, min_size, max_lines, spacing=0.12):
    """Largest font size where the wrapped text fits into max_w x max_h."""
    for size in range(max_size, min_size - 1, -2):
        f = _font(path, size)
        lines = _wrap(text, f, max_w)
        if len(lines) > max_lines or any(f.getlength(l) > max_w for l in lines):
            continue
        line_h = int(size * (1 + spacing))
        if line_h * len(lines) <= max_h:
            return f, lines, line_h
    f = _font(path, min_size)
    return f, _wrap(text, f, max_w)[:max_lines], int(min_size * (1 + spacing))


def _text_layer(text, path, max_w, max_h, max_size, min_size, max_lines, fill, shadow=None, stroke=0,
                stroke_fill=None):
    """Centred multi-line text on a transparent layer (tight size), optional soft shadow."""
    if not text:
        return None
    f, lines, line_h = _fit(text, path, max_w, max_h, max_size, min_size, max_lines)
    pad = 30
    lw = int(max(f.getlength(l) for l in lines)) + 2 * pad
    lh = line_h * len(lines) + 2 * pad
    layer = Image.new("RGBA", (lw, lh), (0, 0, 0, 0))

    def draw_on(img, color, sw=0, sf=None):
        d = ImageDraw.Draw(img)
        for i, l in enumerate(lines):
            x = (lw - f.getlength(l)) / 2
            d.text((x, pad + i * line_h), l, font=f, fill=color, stroke_width=sw, stroke_fill=sf)

    if shadow:
        sh = Image.new("RGBA", (lw, lh), (0, 0, 0, 0))
        draw_on(sh, shadow, stroke + 2, shadow)
        sh = sh.filter(ImageFilter.GaussianBlur(8))
        layer.alpha_composite(sh, (0, 4))
    draw_on(layer, fill, stroke, stroke_fill)
    return layer


# ------------------------------------------------------------------ colour helpers

def _hex(c):
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def _mix(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _hls(c):
    return colorsys.rgb_to_hls(*(v / 255 for v in c))


def _from_hls(h, l, s):
    return tuple(int(v * 255) for v in colorsys.hls_to_rgb(h, max(0, min(1, l)), max(0, min(1, s))))


def _lum(c):
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def colors_from_image(png_bytes, n=3):
    """Dominant non-grey colours of the product cutout (stand-in until a brand kit gives real colours)."""
    im = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    im.thumbnail((160, 160))
    pixels = [p[:3] for p in im.getdata() if p[3] > 200]
    if not pixels:
        return []
    flat = Image.new("RGB", (len(pixels), 1))
    flat.putdata(pixels)
    q = flat.quantize(colors=8, method=Image.Quantize.MEDIANCUT)
    pal = q.getpalette()[:24]
    counts = sorted(q.getcolors(), reverse=True)
    out = []
    for cnt, idx in counts:
        c = tuple(pal[idx * 3: idx * 3 + 3])
        h, l, s = _hls(c)
        if s < 0.18 or l < 0.08 or l > 0.92:       # drop greys, near-black, near-white
            continue
        if all(sum(abs(c[i] - o[i]) for i in range(3)) > 60 for o in out):
            out.append(c)
        if len(out) >= n:
            break
    return ["#%02x%02x%02x" % c for c in out]


# ------------------------------------------------------------------ drawing helpers

def ease_out_cubic(t):
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


def ease_out_back(t, s=1.70158):
    t = max(0.0, min(1.0, t))
    return 1 + (s + 1) * (t - 1) ** 3 + s * (t - 1) ** 2


def ease_in_out(t):
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


def _prog(t, start, dur):
    return max(0.0, min(1.0, (t - start) / dur))


def _paste(base, layer, x, y, opacity=1.0):
    """alpha_composite that tolerates negative / out-of-frame positions and an opacity factor."""
    if layer is None or opacity <= 0.01:
        return
    x, y = int(round(x)), int(round(y))
    l, t = max(0, -x), max(0, -y)
    r, b = min(layer.width, base.width - x), min(layer.height, base.height - y)
    if r <= l or b <= t:
        return
    if (l, t, r, b) != (0, 0, layer.width, layer.height):
        layer = layer.crop((l, t, r, b))
    if opacity < 0.99:
        layer = layer.copy()
        a = layer.getchannel("A").point(lambda v: int(v * opacity))
        layer.putalpha(a)
    base.alpha_composite(layer, (x + l, y + t))


def _scaled(img, s):
    if abs(s - 1) < 0.002:
        return img
    return img.resize((max(1, int(img.width * s)), max(1, int(img.height * s))), Image.BILINEAR)


def _vgradient(top, bottom, size=(W, H)):
    g = Image.linear_gradient("L").resize(size)
    return Image.composite(Image.new("RGB", size, bottom), Image.new("RGB", size, top), g)


def _radial(size, color, alpha=255, blur=0, softness=1.0):
    """Round blob of a colour on transparent, fading to 0 before the layer edge.

    softness 0..1: 0 = crisp disc (bokeh), 1 = very soft glow. blur adds extra edge blur.
    """
    w, h = size
    n = 128
    inset = int(n * (0.06 + 0.3 * softness))
    m = Image.new("L", (n, n), 0)
    ImageDraw.Draw(m).ellipse((inset, inset, n - inset, n - inset), fill=alpha)
    m = m.filter(ImageFilter.GaussianBlur(max(0.6, n * 0.2 * softness)))
    m = m.resize((w, h), Image.BILINEAR)
    if blur:
        m = m.filter(ImageFilter.GaussianBlur(blur))
    img = Image.new("RGBA", size, color + (0,))
    img.putalpha(m)
    return img


def _shadow_of(prod, blur=22, opacity=0.45, color=(0, 0, 0)):
    pad = blur * 3
    a = prod.getchannel("A").point(lambda v: int(v * opacity))
    sh = Image.new("RGBA", (prod.width + 2 * pad, prod.height + 2 * pad), color + (0,))
    m = Image.new("L", sh.size, 0)
    m.paste(a, (pad, pad))
    sh.putalpha(m.filter(ImageFilter.GaussianBlur(blur)))
    return sh, pad


def _fit_product(cut, box_w, box_h):
    s = min(box_w / cut.width, box_h / cut.height)
    return cut.resize((max(1, int(cut.width * s)), max(1, int(cut.height * s))), Image.LANCZOS)


def _logo_layer(logo_path, max_w=200, max_h=70):
    if not logo_path or not os.path.exists(logo_path):
        return None
    try:
        lg = Image.open(logo_path).convert("RGBA")
    except Exception:
        return None
    lg.thumbnail((max_w, max_h), Image.LANCZOS)
    pad = 14
    pill = Image.new("RGBA", (lg.width + 2 * pad, lg.height + 2 * pad), (0, 0, 0, 0))
    ImageDraw.Draw(pill).rounded_rectangle((0, 0, pill.width - 1, pill.height - 1), radius=pad + 4,
                                           fill=(255, 255, 255, 235))
    pill.alpha_composite(lg, (pad, pad))
    return pill


def _shine_mask(w, h):
    """A wide L image with a soft diagonal light band in the middle; crop a window per frame to sweep it."""
    band_w = max(40, int(w * 0.22))
    full = Image.new("L", (w * 3 + band_w, h), 0)
    band = Image.linear_gradient("L").rotate(90, expand=True).resize((band_w, 256))
    band = ImageChops.multiply(band, ImageOps.mirror(band)).point(lambda v: min(255, int(v * 3.2)))
    band = band.resize((band_w, h))
    full.paste(band, (w + w // 2, 0))
    # shear so the band is diagonal
    shear = 0.35
    full = full.transform(full.size, Image.AFFINE, (1, shear, -shear * h / 2, 0, 1, 0), Image.BILINEAR)
    return full, band_w


def _apply_shine(prod, mask_full, progress, strength=0.6):
    """Overlay the light band onto the product (only where the product is opaque)."""
    w, h = prod.size
    span = mask_full.width - w
    x = int(span * (1 - progress))
    m = mask_full.crop((x, 0, x + w, h))
    m = ImageChops.multiply(m, prod.getchannel("A")).point(lambda v: int(v * strength))
    out = prod.copy()
    out.paste(Image.new("RGB", prod.size, (255, 255, 255)), (0, 0), m)
    out.putalpha(prod.getchannel("A"))
    return out


# ------------------------------------------------------------------ layout

TEXT_TOP, TEXT_H = 90, 330                     # top third is for text
PROD_TOP, PROD_BOTTOM = int(H * 0.38), int(H * 0.88)
PROD_BOX_W, PROD_BOX_H = int(W * 0.78), PROD_BOTTOM - PROD_TOP


def _palette(colors, fallback):
    cols = [_hex(c) for c in (colors or []) if c]
    return cols or [_hex(c) for c in fallback]


# ------------------------------------------------------------------ templates
# Each template is a generator factory: setup(...) returns frame(t) -> RGB Image.

def _premium(cut, headline, subline, badge, colors, logo, dur):
    cols = _palette(colors, ["#c9a24a", "#3a6ea5"])
    h0, l0, s0 = _hls(cols[0])
    top = _from_hls(h0, 0.16, min(s0, 0.55))
    bottom = _from_hls(h0, 0.04, min(s0, 0.4))
    bg = _vgradient(top, bottom).convert("RGBA")
    glow_c1 = _from_hls(h0, 0.55, min(1, s0 + 0.2))
    c2 = cols[1] if len(cols) > 1 else _from_hls((h0 + 0.08) % 1, 0.5, 0.5)
    glow_c2 = _from_hls(_hls(c2)[0], 0.55, min(1, _hls(c2)[2] + 0.2))
    blob1 = _radial((760, 760), glow_c1, 170)
    blob2 = _radial((640, 640), glow_c2, 140)
    halo = _radial((680, 680), _from_hls(h0, 0.7, 0.4), 95)

    prod = _fit_product(cut, PROD_BOX_W, PROD_BOX_H)
    shadow, spad = _shadow_of(prod, blur=26, opacity=0.55)
    px = (W - prod.width) // 2
    py = PROD_TOP + (PROD_BOX_H - prod.height) // 2
    shine, _ = _shine_mask(prod.width, prod.height)

    head = _text_layer(headline, FONT_BLACK, W - 100, 200, 84, 40, 3, (255, 255, 255, 255),
                       shadow=(0, 0, 0, 160))
    sub = _text_layer(subline, FONT_MEDIUM, W - 140, 110, 40, 24, 2, _from_hls(h0, 0.82, 0.5) + (255,),
                      shadow=(0, 0, 0, 140))
    badge_l = None
    if badge:
        badge_l = _text_layer(badge, FONT_BLACK, 300, 70, 52, 28, 1, glow_c1 + (255,), shadow=(0, 0, 0, 160))

    def frame(t):
        f = bg.copy()
        a = t * 0.35
        _paste(f, blob1, -200 + 120 * math.sin(a), 120 + 90 * math.cos(a * 0.8))
        _paste(f, blob2, 300 + 110 * math.cos(a * 0.9), 650 + 120 * math.sin(a * 1.1))
        _paste(f, halo, (W - halo.width) / 2, py + prod.height / 2 - halo.height / 2, 0.8)
        p = ease_out_cubic(_prog(t, 0.15, 1.1))
        s = 0.9 + 0.1 * p
        pr = prod
        sp = _prog(t, 1.45, 0.75)
        if 0 < sp < 1:
            pr = _apply_shine(prod, shine, ease_in_out(sp))
        pr = _scaled(pr, s)
        sh = _scaled(shadow, s)
        cx, cy = px + prod.width / 2, py + prod.height / 2
        _paste(f, sh, cx - sh.width / 2 + 10, cy - sh.height / 2 + 24, p)
        _paste(f, pr, cx - pr.width / 2, cy - pr.height / 2, p)
        # slow push-in on the scene (text stays crisp on top)
        z = 1 + 0.05 * (t / dur)
        cw, ch = W / z, H / z
        f = f.crop((int((W - cw) / 2), int((H - ch) / 2), int((W + cw) / 2), int((H + ch) / 2))).resize(
            (W, H), Image.BILINEAR)
        if head:
            q = ease_out_cubic(_prog(t, 0.6, 0.8))
            _paste(f, head, (W - head.width) / 2, TEXT_TOP + 40 * (1 - q), q)
        if sub:
            q = ease_out_cubic(_prog(t, 0.95, 0.8))
            y = TEXT_TOP + (head.height - 20 if head else 0)
            _paste(f, sub, (W - sub.width) / 2, y + 30 * (1 - q), q)
        if badge_l:
            q = ease_out_cubic(_prog(t, 1.8, 0.6))
            _paste(f, badge_l, (W - badge_l.width) / 2, PROD_BOTTOM - 20 + 20 * (1 - q), q)
        if logo:
            _paste(f, logo, (W - logo.width) / 2, H - logo.height - 34, ease_out_cubic(_prog(t, 0.3, 0.8)))
        return f
    return frame


def _star(d, x, y, r, color):
    r2 = r * 0.28
    d.polygon([(x, y - r), (x + r2, y - r2), (x + r, y), (x + r2, y + r2), (x, y + r), (x - r2, y + r2),
               (x - r, y), (x - r2, y - r2)], fill=color)


def _sale(cut, headline, subline, badge, colors, logo, dur):
    cols = _palette(colors, ["#d62828", "#f7b801"])
    h0, l0, s0 = _hls(cols[0])
    base = _from_hls(h0, max(0.38, min(l0, 0.5)), max(0.65, s0))
    stripe = _from_hls(h0, max(0.38, min(l0, 0.5)) + 0.07, max(0.65, s0))
    dark = _from_hls(h0, 0.18, 0.6)
    # badge accent contrasts with background: yellow on red-ish backgrounds, red elsewhere
    reddish = h0 < 0.05 or h0 > 0.92
    accent = (255, 205, 40) if reddish else (225, 32, 48)
    accent_text = (40, 20, 10) if reddish else (255, 255, 255)

    period = 90
    wide = Image.new("RGB", (W + period * 2, H), base)
    d = ImageDraw.Draw(wide)
    for x in range(-H, wide.width + H, period):
        d.polygon([(x, 0), (x + period // 2, 0), (x + period // 2 + H, H), (x + H, H)], fill=stripe)
    wide = wide.transpose(Image.FLIP_LEFT_RIGHT)
    glow = _radial((900, 900), (255, 255, 255), 110)
    bottom_fade = Image.new("RGBA", (W, 380), dark + (0,))
    bottom_fade.putalpha(Image.linear_gradient("L").resize((W, 380)).point(lambda v: int(v * 0.75)))

    prod = _fit_product(cut, PROD_BOX_W, int(PROD_BOX_H * 0.95))
    shadow, _ = _shadow_of(prod, blur=18, opacity=0.5)
    px = (W - prod.width) // 2
    py = PROD_TOP + 20 + (int(PROD_BOX_H * 0.95) - prod.height) // 2

    head = _text_layer((headline or "").upper(), FONT_BLACK, W - 80, 210, 96, 44, 3, (255, 255, 255, 255),
                       shadow=(0, 0, 0, 190), stroke=3, stroke_fill=dark + (255,))
    sub_bg = None
    if subline:
        sub_txt = _text_layer(subline, FONT_BOLD, W - 160, 90, 40, 24, 2, dark + (255,))
        sub_bg = Image.new("RGBA", (sub_txt.width + 10, sub_txt.height - 22), (0, 0, 0, 0))
        ImageDraw.Draw(sub_bg).rounded_rectangle((0, 0, sub_bg.width - 1, sub_bg.height - 1), radius=26,
                                                 fill=(255, 255, 255, 240))
        sub_bg.alpha_composite(sub_txt, (5, -11))

    badge_l = None
    if badge:
        D = 210
        b = Image.new("RGBA", (D + 40, D + 40), (0, 0, 0, 0))
        bs = Image.new("L", b.size, 0)
        ImageDraw.Draw(bs).ellipse((24, 28, 24 + D, 28 + D), fill=140)
        b.putalpha(bs.filter(ImageFilter.GaussianBlur(9)))
        bd = ImageDraw.Draw(b)
        bd.ellipse((20, 20, 20 + D, 20 + D), fill=accent + (255,), outline=(255, 255, 255, 255), width=6)
        f, lines, lh = _fit(badge, FONT_BLACK, D - 50, D - 70, 78, 26, 2)
        total = lh * len(lines)
        for i, l in enumerate(lines):
            bd.text((20 + D / 2, 20 + D / 2 - total / 2 + i * lh + lh / 2), l, font=f, fill=accent_text,
                    anchor="mm")
        badge_l = b.rotate(-12, resample=Image.BICUBIC, expand=True)

    rnd = random.Random(7)
    sparks = [(rnd.uniform(60, W - 60), rnd.uniform(PROD_TOP - 40, PROD_BOTTOM), rnd.uniform(7, 16),
               rnd.uniform(0, math.tau), rnd.uniform(1.5, 3.0)) for _ in range(16)]

    def frame(t):
        off = int((t * 60) % period)
        f = wide.crop((off, 0, off + W, H)).convert("RGBA")
        _paste(f, glow, (W - glow.width) / 2, py + prod.height / 2 - glow.height / 2,
               0.75 + 0.15 * math.sin(t * 3))
        _paste(f, bottom_fade, 0, H - bottom_fade.height)
        p = _prog(t, 0.1, 0.65)
        if p > 0:
            s = max(0.05, 0.3 + 0.7 * ease_out_back(p, 2.2))
            pr, sh = _scaled(prod, s), _scaled(shadow, s)
            cx, cy = px + prod.width / 2, py + prod.height / 2
            op = min(1, p * 3)
            _paste(f, sh, cx - sh.width / 2 + 8, cy - sh.height / 2 + 20, op)
            _paste(f, pr, cx - pr.width / 2, cy - pr.height / 2, op)
        # sparkles twinkle around the product
        d = ImageDraw.Draw(f)
        for (sx, sy, r, ph, sp) in sparks:
            k = math.sin(t * sp * 2 + ph)
            if k > 0.2 and t > 0.5:
                _star(d, sx, sy, r * k, (255, 255, 255, 255))
        if head:
            q = ease_out_cubic(_prog(t, 0.35, 0.55))
            _paste(f, head, (W - head.width) / 2 - (W + 40) * (1 - q), TEXT_TOP - 10)
        if sub_bg:
            q = ease_out_cubic(_prog(t, 0.65, 0.55))
            y = TEXT_TOP - 10 + (head.height - 10 if head else 0)
            _paste(f, sub_bg, (W - sub_bg.width) / 2 + (W + 40) * (1 - q), y)
        if badge_l:
            q = _prog(t, 1.2, 0.5)
            if q > 0:
                s = max(0.05, ease_out_back(q, 2.6)) * (1 + 0.045 * math.sin((t - 1.7) * 7) * (q >= 1))
                bl = _scaled(badge_l, s)
                bx, by = W - 150, PROD_TOP + 40
                _paste(f, bl, bx - bl.width / 2, by - bl.height / 2)
        if logo:
            _paste(f, logo, (W - logo.width) / 2, H - logo.height - 34, ease_out_cubic(_prog(t, 0.3, 0.6)))
        return f
    return frame


def _natural(cut, headline, subline, badge, colors, logo, dur):
    cols = _palette(colors, ["#7a8b4a", "#c08b5c"])
    h0, l0, s0 = _hls(cols[0])
    cream, beige = (248, 242, 230), (230, 214, 190)
    top = _mix(cream, cols[0], 0.06)
    bottom = _mix(beige, cols[0], 0.18)
    bg = _vgradient(top, bottom).convert("RGBA")
    sun = _radial((1000, 1000), (255, 250, 238), 200)
    bg.alpha_composite(sun, ((W - 1000) // 2, -380))
    text_col = _from_hls(h0, 0.2, min(0.45, s0)) if s0 > 0.15 else (59, 47, 37)
    sub_col = _from_hls(h0, 0.35, min(0.4, s0)) if s0 > 0.15 else (110, 90, 70)

    rnd = random.Random(11)
    bokeh = []
    for i in range(11):
        c = cols[i % len(cols)]
        c = _mix(c, (255, 255, 255), rnd.uniform(0.25, 0.6))
        size = rnd.randint(60, 220)
        spr = _radial((size, size), c, rnd.randint(60, 120), softness=0.08)
        bokeh.append((spr, rnd.uniform(-60, W - 60), rnd.uniform(0, H), rnd.uniform(8, 26),
                      rnd.uniform(0, math.tau)))

    prod = _fit_product(cut, int(PROD_BOX_W * 0.95), int(PROD_BOX_H * 0.92))
    px = (W - prod.width) // 2
    py = PROD_BOTTOM - prod.height - 10
    floor_w = int(prod.width * 1.1)
    floor = Image.new("RGBA", (floor_w + 120, 160), (0, 0, 0, 0))
    fm = Image.new("L", floor.size, 0)
    ImageDraw.Draw(fm).ellipse((60, 55, 60 + floor_w, 105), fill=120)
    floor.putalpha(fm.filter(ImageFilter.GaussianBlur(20)))
    floor_c = Image.new("RGBA", floor.size, _from_hls(h0, 0.2, 0.3) + (255,))
    floor_c.putalpha(floor.getchannel("A"))
    floor = floor_c

    head = _text_layer(headline, FONT_BOLD, W - 110, 200, 80, 40, 3, text_col + (255,))
    sub = _text_layer(subline, FONT_MEDIUM, W - 150, 110, 38, 24, 2, sub_col + (255,))
    badge_l = None
    if badge:
        bt = _text_layer(badge, FONT_BOLD, 280, 60, 40, 24, 1, (255, 255, 255, 255))
        badge_l = Image.new("RGBA", (bt.width, bt.height - 24), (0, 0, 0, 0))
        ImageDraw.Draw(badge_l).rounded_rectangle((0, 0, badge_l.width - 1, badge_l.height - 1),
                                                  radius=badge_l.height // 2, fill=text_col + (235,))
        badge_l.alpha_composite(bt, (0, -12))

    def frame(t):
        f = bg.copy()
        for spr, x0, y0, sp, ph in bokeh:
            y = (y0 - sp * t) % (H + spr.height) - spr.height
            _paste(f, spr, x0 + 14 * math.sin(t * 0.6 + ph), y, 0.8 + 0.2 * math.sin(t + ph))
        p = ease_out_cubic(_prog(t, 0.2, 1.4))
        _paste(f, floor, (W - floor.width) / 2, PROD_BOTTOM - 95, p)
        s = 0.97 + 0.03 * p
        pr = _scaled(prod, s)
        _paste(f, pr, (W - pr.width) / 2, py + (prod.height - pr.height) + 70 * (1 - p), p)
        if head:
            q = ease_in_out(_prog(t, 0.8, 1.0))
            _paste(f, head, (W - head.width) / 2, TEXT_TOP + 10 * (1 - q), q)
        if sub:
            q = ease_in_out(_prog(t, 1.3, 1.0))
            _paste(f, sub, (W - sub.width) / 2, TEXT_TOP + (head.height - 20 if head else 0), q)
        if badge_l:
            q = ease_in_out(_prog(t, 1.8, 0.8))
            _paste(f, badge_l, W - badge_l.width - 40, PROD_TOP - 10, q)
        if logo:
            _paste(f, logo, (W - logo.width) / 2, H - logo.height - 30, ease_in_out(_prog(t, 0.5, 1.0)))
        return f
    return frame


_FACTORIES = {"premium": _premium, "sale": _sale, "natural": _natural}


# ------------------------------------------------------------------ public API

def render(template, cutout_png, out_path, headline="", subline="", badge="", colors=None, logo_path=None,
           duration=5):
    """Render one template ad to out_path (H.264, no audio). Frames are streamed, never all held in RAM."""
    factory = _FACTORIES.get(template, _premium)
    cut = Image.open(io.BytesIO(cutout_png)).convert("RGBA")
    frame = factory(cut, (headline or "").strip(), (subline or "").strip(), (badge or "").strip(), colors,
                    _logo_layer(logo_path), float(duration))
    n = int(round(duration * FPS))
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
           "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
           "-pix_fmt", "yuv420p", "-threads", "2", "-movflags", "+faststart", out_path]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for i in range(n):
            img = frame(i / FPS).convert("RGB")
            proc.stdin.write(img.tobytes())
        proc.stdin.close()
        err = proc.stderr.read().decode(errors="replace")
        if proc.wait() != 0:
            raise RuntimeError(f"template ffmpeg failed: {err[-300:]}")
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    return out_path


# ------------------------------------------------------------------ overlays for an uploaded clip (Task 4b)

def clip_overlays(out_dir, idx, headline="", subline="", badge="", colors=None, logo_path=None):
    """Transparent 720x1280 PNGs to lay over a customer's own clip: text (+ logo) and an optional badge.

    Returns (text_png_path, badge_png_path_or_None, badge_xy).
    """
    cols = _palette(colors, ["#d62828", "#f7b801"])
    h0, l0, s0 = _hls(cols[0])
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    # dark gradient behind the text so it reads on any footage
    shade = Image.new("RGBA", (W, 560), (0, 0, 0, 0))
    shade.putalpha(ImageOps.invert(Image.linear_gradient("L").resize((W, 560))).point(lambda v: int(v * 0.62)))
    layer.alpha_composite(shade, (0, 0))
    head = _text_layer(headline, FONT_BLACK, W - 100, 210, 84, 40, 3, (255, 255, 255, 255), shadow=(0, 0, 0, 200))
    sub = _text_layer(subline, FONT_MEDIUM, W - 140, 110, 40, 24, 2, (255, 255, 255, 235), shadow=(0, 0, 0, 200))
    y = TEXT_TOP - 10
    if head:
        layer.alpha_composite(head, ((W - head.width) // 2, y))
        y += head.height - 20
    if sub:
        layer.alpha_composite(sub, ((W - sub.width) // 2, y))
    logo = _logo_layer(logo_path)
    if logo:
        layer.alpha_composite(logo, ((W - logo.width) // 2, H - logo.height - 34))
    text_path = os.path.join(out_dir, f"overlay_{idx}.png")
    layer.save(text_path, "PNG")

    badge_path, xy = None, (0, 0)
    if badge:
        reddish = h0 < 0.05 or h0 > 0.92
        accent = (255, 205, 40) if reddish else (225, 32, 48)
        accent_text = (40, 20, 10) if reddish else (255, 255, 255)
        D = 200
        b = Image.new("RGBA", (D + 40, D + 40), (0, 0, 0, 0))
        bs = Image.new("L", b.size, 0)
        ImageDraw.Draw(bs).ellipse((24, 28, 24 + D, 28 + D), fill=140)
        b.putalpha(bs.filter(ImageFilter.GaussianBlur(9)))
        bd = ImageDraw.Draw(b)
        bd.ellipse((20, 20, 20 + D, 20 + D), fill=accent + (255,), outline=(255, 255, 255, 255), width=6)
        f, lines, lh = _fit(badge, FONT_BLACK, D - 50, D - 70, 74, 26, 2)
        total = lh * len(lines)
        for i, l in enumerate(lines):
            bd.text((20 + D / 2, 20 + D / 2 - total / 2 + i * lh + lh / 2), l, font=f, fill=accent_text, anchor="mm")
        b = b.rotate(-12, resample=Image.BICUBIC, expand=True)
        badge_path = os.path.join(out_dir, f"badge_{idx}.png")
        b.save(badge_path, "PNG")
        xy = (W - b.width - 20, PROD_TOP - 10)
    return text_path, badge_path, xy
