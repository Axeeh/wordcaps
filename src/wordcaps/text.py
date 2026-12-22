"""Measure and draw text that may contain color emoji.

Pillow draws one font at a time and Montserrat has no emoji, so the text is cut
into plain and emoji runs. Emoji come from the system's color font. They are
drawn once at the size the font likes (bitmap fonts have only one) and scaled.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, features

from .fonts import find_emoji_font

_PICTO = ("[\U0001F000-\U0001F1E5\U0001F200-\U0001F3FA\U0001F400-\U0001FAFF"
          "\u2600-\u27BF\u2B00-\u2BFF\u231A\u231B\u23E9-\u23FA]")
_MODS = "[\uFE0F\u20E3\U0001F3FB-\U0001F3FF]*"
_EMOJI = re.compile(
    f"(?:[\U0001F1E6-\U0001F1FF]{{2}}|[0-9#*]\uFE0F?\u20E3"
    f"|{_PICTO}{_MODS}(?:\u200D{_PICTO}{_MODS})*)"
)
EMOJI_EM = 1.12     # side of an emoji, in font sizes
EMOJI_DROP = 0.17   # how far below the baseline it reaches
Runs = list[tuple[str, bool]]


def has_emoji(text: str) -> bool:
    return bool(_EMOJI.search(text))


def split_runs(text: str) -> Runs:
    """``[(text, is_emoji)]``, one emoji per run."""
    out, at = [], 0
    for m in _EMOJI.finditer(text):
        if m.start() > at:
            out.append((text[at:m.start()], False))
        out.append((m.group(), True))
        at = m.end()
    if at < len(text):
        out.append((text[at:], False))
    return out


@lru_cache(maxsize=256)
def _glyph(emoji: str, font_path: str, side: int) -> Image.Image | None:
    for size in (109, 160, 137, 96, 64):  # Noto has 109 only, Apple 160
        try:
            font = ImageFont.truetype(font_path, size)
        except OSError:
            continue
        if not features.check("raqm") and len(emoji) > 1 and "\u20E3" not in emoji:
            # without a shaping engine a sequence comes out as its separate parts
            emoji = emoji if "\U0001F1E6" <= emoji[0] <= "\U0001F1FF" else emoji[0]
        im = Image.new("RGBA", (size * 4, size * 3), (0, 0, 0, 0))
        ImageDraw.Draw(im).text((size, size), emoji, font=font, embedded_color=True,
                                fill=(255, 255, 255, 255))
        box = im.getbbox()
        if box is None:
            return None
        im = im.crop(box)
        scale = side / max(im.size)
        return im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))),
                         Image.LANCZOS)
    return None


def _runs(text: str, emoji_font: str) -> tuple[Runs, str | None]:
    if not has_emoji(text):
        return [(text, False)], None
    path = find_emoji_font(emoji_font)
    return (split_runs(text), path) if path else ([(text, False)], None)


def text_width(text: str, font: ImageFont.FreeTypeFont, emoji_font: str = "auto") -> float:
    runs, _ = _runs(text, emoji_font)
    return sum(font.size * EMOJI_EM if emoji else font.getlength(t) for t, emoji in runs)


def text_box(text: str, font: ImageFont.FreeTypeFont, stroke: int,
             emoji_font: str = "auto") -> tuple[float, float, float, float]:
    """Ink box around text centered on (0, baseline 0)."""
    runs, path = _runs(text, emoji_font)
    if path is None:
        return font.getbbox(text, anchor="ms", stroke_width=stroke)
    half = text_width(text, font, emoji_font) / 2
    top, bottom = -(EMOJI_EM - EMOJI_DROP) * font.size, EMOJI_DROP * font.size
    for t, emoji in runs:
        if not emoji:
            _, y0, _, y1 = font.getbbox(t, anchor="ms", stroke_width=stroke)
            top, bottom = min(top, y0), max(bottom, y1)
    return -half - stroke, top, half + stroke, bottom


def draw_text(image: Image.Image, xy: tuple[float, float], text: str,
              font: ImageFont.FreeTypeFont, *, fill: tuple, stroke: int = 0,
              stroke_fill: tuple | None = None, emoji_font: str = "auto",
              paint_emoji: bool = True) -> None:
    """Draw ``text`` centered on ``xy`` (x center, baseline)."""
    draw = ImageDraw.Draw(image)
    runs, path = _runs(text, emoji_font)
    if path is None:
        draw.text(xy, text, font=font, anchor="ms", fill=fill, stroke_width=stroke,
                  stroke_fill=stroke_fill)
        return
    x, y = xy[0] - text_width(text, font, emoji_font) / 2, xy[1]
    side = font.size * EMOJI_EM
    for t, emoji in runs:
        if not emoji:
            draw.text((x, y), t, font=font, anchor="ls", fill=fill, stroke_width=stroke,
                      stroke_fill=stroke_fill)
            x += font.getlength(t)
            continue
        glyph = _glyph(t, path, max(1, round(side))) if paint_emoji else None
        if glyph:
            left = round(x + (side - glyph.width) / 2)
            top = round(y + EMOJI_DROP * font.size - (side + glyph.height) / 2)
            # alpha_composite refuses negative positions: cut what falls outside
            cut = (max(0, -left), max(0, -top))
            if cut[0] < glyph.width and cut[1] < glyph.height and left < image.width \
                    and top < image.height:
                image.alpha_composite(glyph, (max(0, left), max(0, top)), cut)
        x += side


def emoji_ready(emoji_font: str = "auto") -> Path | None:
    path = find_emoji_font(emoji_font)
    return Path(path) if path else None
