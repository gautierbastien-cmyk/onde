"""Images 16:9 des radios pour les lecteurs IPTV : vignette de liste et écran de lecture."""
import io
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat

W, H = 1280, 720
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
FONT_B = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def _logo(data):
    im = Image.open(io.BytesIO(data))
    im = im.convert("RGBA")
    bbox = im.getchannel("A").point(lambda a: 255 if a > 8 else 0).getbbox()
    return im.crop(bbox) if bbox else im


def _flat(logo, bg=(0, 0, 0)):
    base = Image.new("RGB", logo.size, bg)
    base.paste(logo, mask=logo.getchannel("A"))
    return base


def _dominant(logo):
    """Couleur marquante du logo (pixels opaques et assez saturés), sinon gris foncé."""
    small = logo.resize((48, 48))
    px = [p for p in small.getdata() if p[3] > 200]
    sat = [p for p in px if max(p[:3]) - min(p[:3]) > 40 and max(p[:3]) > 60]
    pool = sat or px
    if not pool:
        return (40, 40, 48)
    r, g, b = (sum(p[i] for p in pool) // len(pool) for i in range(3))
    return (r, g, b)


def _rounded(im, radius):
    mask = Image.new("L", im.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, *im.size), radius, fill=255)
    out = im.convert("RGBA")
    out.putalpha(mask)
    return out


def _shadow(canvas, box, radius, blur=28, opacity=150):
    sh = Image.new("L", canvas.size, 0)
    x0, y0, x1, y1 = box
    ImageDraw.Draw(sh).rounded_rectangle((x0, y0 + 12, x1, y1 + 12), radius, fill=opacity)
    sh = sh.filter(ImageFilter.GaussianBlur(blur))
    canvas.paste((0, 0, 0), mask=sh)


def _place_logo(canvas, logo, cx, cy, size, radius):
    lw, lh = logo.size
    scale = size / max(lw, lh)
    tile = logo.resize((max(1, int(lw * scale)), max(1, int(lh * scale))), Image.LANCZOS)
    # logo transparent : posé sur une carte de sa couleur de fond (blanc si sombre sur transparent)
    if tile.getchannel("A").getextrema()[0] < 250:
        card = Image.new("RGBA", (size, size), (255, 255, 255, 255) if ImageStat.Stat(tile.convert("L")).mean[0] < 110 else (24, 24, 28, 255))
        card.paste(tile, ((size - tile.width) // 2, (size - tile.height) // 2), tile)
        tile = card
    tile = _rounded(tile, radius)
    box = (cx - tile.width // 2, cy - tile.height // 2, cx + tile.width // 2, cy + tile.height // 2)
    _shadow(canvas, box, radius)
    canvas.paste(tile, box[:2], tile)


def backdrop(logo, style):
    if style == "flou":
        bg = ImageOps.fit(_flat(logo), (W // 4, H // 4)).filter(ImageFilter.GaussianBlur(10)).resize((W, H), Image.BICUBIC)
        return Image.blend(bg, Image.new("RGB", (W, H), (0, 0, 0)), 0.45)
    c = _dominant(logo)
    top = tuple(min(255, int(v * 1.0)) for v in c)
    bot = tuple(int(v * 0.35) for v in c)
    grad = Image.new("RGB", (1, H))
    for y in range(H):
        t = y / (H - 1)
        grad.putpixel((0, y), tuple(int(top[i] * (1 - t) + bot[i] * t) for i in range(3)))
    return grad.resize((W, H))


def vignette(data, style="flou"):
    logo = _logo(data)
    canvas = backdrop(logo, style)
    _place_logo(canvas, logo, W // 2, H // 2, 400, 40)
    out = io.BytesIO()
    canvas.save(out, "JPEG", quality=86)
    return out.getvalue()


def _fit_text(draw, text, font_path, size, max_w):
    while size > 18:
        f = ImageFont.truetype(font_path, size)
        if draw.textlength(text, font=f) <= max_w:
            return f, text
        size -= 2
    f = ImageFont.truetype(font_path, size)
    while text and draw.textlength(text + "…", font=f) > max_w:
        text = text[:-1]
    return f, text + "…"


def ecran_lecture(data, station, titre="", style="flou", cover=None):
    """Image de l'écran de lecture : pochette (sinon logo) à gauche, radio et morceau en cours à droite."""
    logo = _logo(data)
    pochette = None
    if cover:
        try:
            pochette = _logo(cover)
        except Exception:
            pochette = None
    canvas = backdrop(pochette or logo, style)
    _place_logo(canvas, pochette or logo, 330, H // 2, 380, 36 if not pochette else 20)
    d = ImageDraw.Draw(canvas)
    x, max_w = 580, W - 580 - 70
    pill = ImageFont.truetype(FONT_B, 22)
    px = x
    if pochette:  # petit logo de la radio à côté de « EN DIRECT »
        small = _rounded(_flat(logo, (255, 255, 255)).resize((56, 56), Image.LANCZOS), 12)
        canvas.paste(small, (x, 211), small)
        px = x + 72
    d.rounded_rectangle((px, 220, px + 150, 258), 19, fill=(230, 40, 60))
    d.text((px + 75, 239), "EN DIRECT", font=pill, fill="white", anchor="mm")
    f, t = _fit_text(d, station, FONT_B, 64, max_w)
    d.text((x, 290), t, font=f, fill="white")
    if titre:
        artiste, _, morceau = titre.partition(" - ")
        lignes = [morceau, artiste] if morceau else [titre]
        y = 390
        for i, l in enumerate(lignes):
            f, t = _fit_text(d, l.strip(), FONT_B if i == 0 else FONT, 40 if i == 0 else 32, max_w)
            d.text((x, y), t, font=f, fill=(255, 255, 255) if i == 0 else (215, 215, 220))
            y += 56
    out = io.BytesIO()
    canvas.save(out, "JPEG", quality=86)
    return out.getvalue()


def ecran_sans_logo(station, titre=""):
    """Écran de lecture quand le logo est introuvable : carte grise avec l'initiale."""
    im = Image.new("RGBA", (400, 400), (70, 70, 80, 255))
    d = ImageDraw.Draw(im)
    d.text((200, 200), (station.strip() or "?")[0].upper(), font=ImageFont.truetype(FONT_B, 220), fill="white", anchor="mm")
    out = io.BytesIO()
    im.save(out, "PNG")
    return ecran_lecture(out.getvalue(), station, titre)
