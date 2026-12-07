"""Render the 'info card' used as the embed preview image (og:image).

Backdrop (fanart / episode still / video frame) on the right, poster on the left,
then title, facts, rating and plot. Sized to the video's aspect ratio so Discord's
player doesn't letterbox it.
"""
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from . import metadata

FONT_SETS = [
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
]
CJK_SET = ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc")
CJK_RE = re.compile(r"[぀-ヿ㐀-鿿가-힯＀-￯]")


def _font(size: int, bold: bool = False, text: str = "") -> ImageFont.FreeTypeFont:
    paths = [CJK_SET] if CJK_RE.search(text or "") else []
    for pair in paths + FONT_SETS:
        try:
            return ImageFont.truetype(pair[1 if bold else 0], size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def _hex(c: str, alpha: int = 255) -> tuple[int, int, int, int]:
    c = c.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16), alpha


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, width: int, max_lines: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if draw.textlength(trial, font=font) <= width:
            cur = trial
            continue
        if cur:
            lines.append(cur)
        cur = w
        if len(lines) == max_lines:
            break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    used = sum(len(l.split()) for l in lines)
    if used < len(words) and lines:
        last = lines[-1]
        while last and draw.textlength(last + "…", font=font) > width:
            last = last.rsplit(" ", 1)[0] if " " in last else last[:-1]
        lines[-1] = last.rstrip(",.;:") + "…"
    return lines


def _cover(im: Image.Image, w: int, h: int) -> Image.Image:
    return ImageOps.fit(im.convert("RGB"), (w, h), Image.LANCZOS, centering=(0.5, 0.35))


def render(m: dict, out: Path, frame: Path | None, vw: int, vh: int, theme: str) -> tuple[int, int] | None:
    ar = (vw / vh) if vw and vh else 16 / 9
    if ar < 1.2:  # portrait/square video: keep the real frame as the preview
        return None
    ar = min(ar, 2.4)
    W = 1280
    H = int(round(W / ar / 2)) * 2

    bg_src = next((p for p in (out / "meta_backdrop.jpg", out / "meta_still.jpg", frame) if p and p.is_file()), None)
    if m["type"] == "episode" and (out / "meta_still.jpg").is_file():
        bg_src = out / "meta_still.jpg"
    canvas = Image.new("RGB", (W, H), (12, 13, 18))
    if bg_src:
        bg = _cover(Image.open(bg_src), W, H).filter(ImageFilter.GaussianBlur(1.2))
        canvas.paste(bg)
    # dark gradient: solid on the left where text sits, fading to show the backdrop on the right
    grad = Image.linear_gradient("L").rotate(90, expand=True).resize((W, H))
    grad = grad.point(lambda v: int(250 - v * 0.62))
    shade = Image.new("RGB", (W, H), (10, 11, 15))
    canvas = Image.composite(shade, canvas, grad)
    bottom = Image.linear_gradient("L").resize((W, H)).point(lambda v: int(max(0, v - 120) * 1.1))
    canvas = Image.composite(shade, canvas, bottom)

    draw = ImageDraw.Draw(canvas)
    pad = int(H * 0.08)
    x = pad
    poster = out / "meta_poster.jpg"
    if poster.is_file():
        ph = H - 2 * pad
        pw = int(ph * 2 / 3)
        im = ImageOps.fit(Image.open(poster).convert("RGB"), (pw, ph), Image.LANCZOS)
        radius = max(6, int(ph * 0.025))
        mask = Image.new("L", (pw, ph), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, pw - 1, ph - 1), radius, fill=255)
        shadow = Image.new("L", (W, H), 0)
        ImageDraw.Draw(shadow).rounded_rectangle((x + 6, pad + 10, x + pw + 6, pad + ph + 10), radius, fill=170)
        shadow = shadow.filter(ImageFilter.GaussianBlur(14))
        canvas = Image.composite(Image.new("RGB", (W, H), (0, 0, 0)), canvas, shadow)
        canvas.paste(im, (x, pad), mask)
        draw = ImageDraw.Draw(canvas)
        x += pw + int(pad * 0.9)
    tw = W - x - pad

    is_ep = m["type"] == "episode"
    eyebrow = (m.get("show") or "") if is_ep else "MOVIE"
    title = m.get("title") or (m.get("show") if is_ep else "") or ""
    facts = [metadata.episode_tag(m) if is_ep else None,
             str(m["year"]) if m.get("year") else None,
             metadata.fmt_runtime(m.get("runtime")),
             m.get("certification"),
             ", ".join((m.get("genres") or [])[:3]) or None]
    facts_line = "  ·  ".join(f for f in facts if f)
    plot = m.get("plot") or m.get("show_plot") or ""

    accent = _hex(theme)
    ops: list = []

    class _Rec:  # lay text out first, then centre the whole block vertically
        @staticmethod
        def text(xy, txt, font, fill):
            ops.append((xy, txt, font, fill))

    rec = _Rec()
    y = pad + int(H * 0.01)
    if eyebrow:
        f = _font(int(H * 0.042), True, eyebrow)
        for line in _wrap(draw, eyebrow, f, tw, 1):
            rec.text((x, y), line, font=f, fill=accent)
            y += int(H * 0.06)

    size = int(H * 0.088)
    f = _font(size, True, title)
    lines = _wrap(draw, title, f, tw, 2)
    if len(lines) == 2 and draw.textlength(lines[1], font=f) > tw * 0.98:
        size = int(size * 0.82)
        f = _font(size, True, title)
        lines = _wrap(draw, title, f, tw, 2)
    for line in lines:
        rec.text((x, y), line, font=f, fill=(255, 255, 255))
        y += int(size * 1.15)
    y += int(H * 0.012)

    if facts_line:
        f = _font(int(H * 0.038), False, facts_line)
        for line in _wrap(draw, facts_line, f, tw, 1):
            rec.text((x, y), line, font=f, fill=(196, 199, 210))
            y += int(H * 0.06)

    if m.get("rating") is not None:
        big = _font(int(H * 0.06), True)
        small = _font(int(H * 0.036))
        star = "★"
        rec.text((x, y), star, font=big, fill=(245, 197, 24))
        sx = x + draw.textlength(star + " ", font=big)
        val = f"{m['rating']:.1f}"
        rec.text((sx, y), val, font=big, fill=(255, 255, 255))
        sx += draw.textlength(val, font=big) + int(H * 0.012)
        label = "/10" + (f"  {m['rating_source']}" if m.get("rating_source") else "")
        if m.get("rating_scope") == "series":
            label += " (series)"
        rec.text((sx, y + int(H * 0.02)), label, font=small, fill=(170, 174, 188))
        y += int(H * 0.09)
    y += int(H * 0.01)

    if plot:
        size = int(H * 0.034)
        f = _font(size, False, plot)
        line_h = int(size * 1.42)
        max_lines = max(0, min(6, (H - pad - y) // line_h))
        for line in _wrap(draw, plot, f, tw, max_lines):
            rec.text((x, y), line, font=f, fill=(214, 216, 224))
            y += line_h

    shift = max(0, (H - pad - y) // 2)
    for (ox, oy), txt, font, fill in ops:
        draw.text((ox, oy + shift), txt, font=font, fill=fill)

    canvas.save(out / "card.jpg", "JPEG", quality=88, optimize=True)
    return W, H
