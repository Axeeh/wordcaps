"""Render the caption layer as transparent RGBA frames with Pillow.

The captions are drawn here instead of with ffmpeg's ``drawtext`` or
``subtitles`` filters on purpose: many ffmpeg builds (Homebrew's included)
ship without them, and per-word karaoke animation is awkward to express in
ASS anyway. Frames only change when the visible state changes, so rendered
frames are cached and reused.
"""

from __future__ import annotations

import math
import threading
from bisect import bisect_right
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageFilter

from .fonts import load_font
from .models import Cue, Title, Word
from .style import Style
from .text import draw_text, text_box, text_width

POP_TIME = 0.10        # seconds for the spoken word to grow in "pop"/"box" modes
EMPHASIS_TIME = 0.32   # seconds for an emphasis word to pop in
RISE = 0.6             # how far below its place a "rise" caption starts, in font sizes
FILL_STEP = 4          # percent: fewer distinct frames, and still smooth
TITLE_FADE = 0.2       # seconds for the title to leave
TITLE_LINES = 4        # a longer title is drawn smaller
BOX_PAD_X, BOX_PAD_Y = 0.30, 0.22  # box padding around the outlined word, in font sizes


def ease_out(p: float, power: float = 3) -> float:
    return 1 - (1 - p) ** power


def ease_out_back(p: float, s: float = 2.4) -> float:
    p -= 1.0
    return 1 + (s + 1) * p**3 + s * p**2


def break_lines(
    widths: list[float], space: float, max_width: float, forced: list[int] | None = None
) -> list[list[int]]:
    """Split word indexes into lines.

    One line if it fits; otherwise the most balanced two-line split that fits
    (ties go to the shorter top line); otherwise greedy filling. ``forced``
    gives the first word of each line.
    """
    n = len(widths)
    if forced:
        bounds = [*forced, n]
        return [list(range(a, b)) for a, b in zip(bounds, bounds[1:], strict=False)]

    def span(a: int, b: int) -> float:
        return sum(widths[a:b]) + space * (b - a - 1)

    if n <= 1 or span(0, n) <= max_width:
        return [list(range(n))]
    best, cost = None, None
    for k in range(1, n):
        w1, w2 = span(0, k), span(k, n)
        if max(w1, w2) <= max_width and (cost is None or abs(w1 - w2) < cost):
            best, cost = k, abs(w1 - w2)
    if best is not None:
        return [list(range(best)), list(range(best, n))]
    lines, cur = [], [0]
    for i in range(1, n):
        if span(cur[0], i + 1) > max_width:
            lines.append(cur)
            cur = [i]
        else:
            cur.append(i)
    lines.append(cur)
    return lines


# FreeType fonts are shared through a cache and must not be used by two threads at
# once, which happens when the editor exports and previews together
_FONT_LOCK = threading.RLock()

Piece = tuple[str, bool]  # text, highlighted


def parse_title(text: str) -> list[list[list[Piece]]]:
    """Lines of words of pieces. ``*`` turns the highlight on and off, and can
    do it inside a word: ``*STOP*,`` keeps its comma white."""
    marks = text.count("*")
    marks -= marks % 2  # an odd one at the end is just an asterisk
    lines, on = [], False
    for raw in text.splitlines():
        words, word, piece = [], [], ""
        for ch in [*raw, " "]:
            if ch == "*" and marks:
                marks -= 1
                if piece:
                    word.append((piece, on))
                piece, on = "", not on
            elif ch.isspace():
                if piece:
                    word.append((piece, on))
                if word:
                    words.append(word)
                word, piece = [], ""
            else:
                piece += ch
        if words:
            lines.append(words)
    return lines


@dataclass(frozen=True)
class _WordState:
    active: bool
    boxed: bool
    scale: int  # percent
    fill: int = 0  # percent of the word already in the highlight color


class OverlayRenderer:
    def __init__(self, cues: list[Cue], style: Style, width: int, height: int, fps: float,
                 title: Title | None = None):
        self.cues = sorted(cues, key=lambda c: c.start)
        self.style, self.W, self.H, self.fps = style, width, height, fps
        self.title = title
        self.size = max(8, round(style.size * width))
        self.font = load_font(style.font, self.size, style.font_index)
        self.pitch = style.line_spacing * self.size
        self.starts = [c.start for c in self.cues]
        self.emphasis = {e.casefold() for e in style.emphasis}
        with _FONT_LOCK:
            self.space = self.font.getlength(" ")
            self.layouts = [self._layout(c) for c in self.cues]
            self.title_size, self.title_lines = self._title_layout()
        self._title_image: tuple[Image.Image, int] | None = None
        self._cache: OrderedDict[tuple, bytes] = OrderedDict()
        self._empty = bytes(width * height * 4)

    # ---------------------------------------------------------------- layout

    def _is_emphasis(self, word: Word) -> bool:
        return word.emphasis or word.text.casefold() in self.emphasis

    def _slot(self, word: Word) -> float:
        """Horizontal room a word needs at its largest, so nothing jumps."""
        st = self.style
        w = text_width(word.text, self.font, st.emoji_font)
        grow = 1.0
        if st.highlight_mode in ("box", "pop"):
            grow = max(grow, st.pop_scale)
        if self._is_emphasis(word):
            grow = max(grow, st.emphasis_scale)
        boxed = st.highlight_mode == "box" or self._is_emphasis(word)
        # the box may spill into the word gap, so reserve only half of its padding
        pad = (BOX_PAD_X + st.stroke) * self.size * grow if boxed else 0
        return w * grow + pad

    def _layout(self, cue: Cue) -> list[list[tuple[int, float]]]:
        """Lines of (word index, center x)."""
        slots = [self._slot(w) for w in cue.words]
        lines = break_lines(slots, self.space, self.style.max_width * self.W, cue.lines)
        out = []
        for idxs in lines:
            total = sum(slots[i] for i in idxs) + self.space * (len(idxs) - 1)
            x = (self.W - total) / 2
            row = []
            for i in idxs:
                row.append((i, x + slots[i] / 2))
                x += slots[i] + self.space
            out.append(row)
        return out

    def _title_layout(self) -> tuple[int, list[list[tuple[str, bool, float, bool]]]]:
        """Font size and lines of (text, highlighted, center x, starts a word)."""
        if self.title is None:
            return 0, []
        st = self.style
        text = self.title.text.upper() if st.uppercase else self.title.text
        paragraphs = parse_title(text)
        size = max(8, round(st.title_size * self.W))
        room = 0.88 * self.W
        while True:
            font = load_font(st.font, size, st.font_index)
            space = font.getlength(" ")
            lines, widest = [], 0.0
            for words in paragraphs:
                widths = [sum(text_width(t, font, st.emoji_font) for t, _ in w) for w in words]
                widest = max(widest, *widths)
                for idxs in break_lines(widths, space, room):
                    total = sum(widths[i] for i in idxs) + space * (len(idxs) - 1)
                    x, row = (self.W - total) / 2, []
                    for i in idxs:
                        for k, (piece, on) in enumerate(words[i]):
                            w = text_width(piece, font, st.emoji_font)
                            row.append((piece, on, x + w / 2, k == 0))
                            x += w
                        x += space
                    lines.append(row)
            if size <= 8 or (widest <= room and len(lines) <= max(TITLE_LINES, len(paragraphs))):
                return size, lines
            size = max(8, int(size * 0.92))

    # ---------------------------------------------------------------- state

    def cue_index(self, t: float) -> int | None:
        i = bisect_right(self.starts, t) - 1
        if i >= 0 and t < self.cues[i].end:
            return i
        return None

    def _state(self, t: float) -> tuple | None:
        i = self.cue_index(t)
        if i is None:
            return None
        st, cue = self.style, self.cues[i]
        alpha, drop = 255, 0
        if st.enter != "none" and st.fade_in > 0 and t < cue.start + st.fade_in:
            p = (t - cue.start) / st.fade_in
            alpha = max(0, min(255, round(255 * p)))
            if st.enter == "rise":
                drop = round(RISE * self.size * (1 - ease_out(p)))
        words = []
        for w in cue.words:
            active = w.start <= t < w.end
            boxed = active and st.highlight_mode == "box"
            scale, fill = 1.0, 0
            if active and st.highlight_mode in ("box", "pop"):
                scale = 1 + (st.pop_scale - 1) * ease_out(min(1.0, (t - w.start) / POP_TIME))
            if st.highlight_mode == "fill" and t >= w.start:
                p = min(1.0, (t - w.start) / w.duration) if active else 1.0
                fill = round(p * 100 / FILL_STEP) * FILL_STEP
            if self._is_emphasis(w) and t >= w.start:
                boxed = True
                p = min(1.0, (t - w.start) / EMPHASIS_TIME)
                scale = max(scale, 1 + (st.emphasis_scale - 1) * ease_out_back(p))
            words.append(_WordState(active, boxed, round(scale * 100), fill))
        return (i, alpha, tuple(words), drop)

    def _title_state(self, t: float) -> int | None:
        """Opacity of the title. One that opens the video is there from the first
        frame, because that frame is also the cover."""
        ti = self.title
        if ti is None or not self.title_lines or not ti.start <= t < ti.end:
            return None
        alpha = 1.0
        if ti.start > 0 and self.style.fade_in > 0:
            alpha = min(alpha, (t - ti.start) / self.style.fade_in)
        fade = min(TITLE_FADE, (ti.end - ti.start) / 2)
        alpha = min(alpha, (ti.end - t) / fade)
        return round(255 * max(0.0, alpha))

    # ---------------------------------------------------------------- drawing

    def _cue_layer(self, key: tuple) -> tuple[Image.Image, int]:
        """The strip of the frame that holds a caption, and its top edge."""
        i, alpha, states, drop = key
        st, cue = self.style, self.cues[i]
        highlight = st.highlight_for(cue.speaker)
        n = len(self.layouts[i])
        base_y = st.baseline * self.H + drop
        # the strip does not depend on ``drop``, so an entering caption keeps its size
        rest = st.baseline * self.H
        room = st.glow * self.size + (RISE * self.size if st.enter == "rise" else 0)
        top = int(rest - (n - 1) * self.pitch - self.size * 2.2 - st.glow * self.size)
        bottom = int(rest + self.size * 1.2 + room)
        top, bottom = max(0, top), min(self.H, bottom)
        region = (self.W, max(1, bottom - top))

        def blank() -> Image.Image:
            return Image.new("RGBA", region, (0, 0, 0, 0))

        text, shadow = blank(), blank()
        glow = blank() if st.glow > 0 else None
        dt, ds = ImageDraw.Draw(text), ImageDraw.Draw(shadow)
        sh_fill = (0, 0, 0, round(255 * st.shadow_opacity))
        stroke_fill = (*st.stroke_color, 255)
        hl_fill = (*highlight, 255)

        for row_n, row in enumerate(self.layouts[i]):
            y = base_y - (n - 1 - row_n) * self.pitch - top
            for wi, cx in row:
                ws = states[wi]
                size = round(self.size * ws.scale / 100)
                font = load_font(st.font, size, st.font_index)
                stroke = round(st.stroke * size)
                word = cue.words[wi].text
                if ws.boxed:
                    fill = (*st.box_text_color, 255)
                elif ws.active and st.highlight_mode != "fill":
                    fill = hl_fill
                else:
                    fill = (*st.color, 255)
                off = st.shadow_offset * size
                if ws.boxed:
                    x0, y0, x1, y1 = text_box(word, font, stroke, st.emoji_font)
                    pad_x, pad_y = BOX_PAD_X * size, BOX_PAD_Y * size
                    box = [cx + x0 - pad_x, y + y0 - pad_y, cx + x1 + pad_x, y + y1 + pad_y]
                    radius = round(0.22 * size)
                    if st.shadow:
                        ds.rounded_rectangle([box[0], box[1] + off, box[2], box[3] + off],
                                             radius=radius, fill=sh_fill)
                    dt.rounded_rectangle(box, radius=radius, fill=hl_fill,
                                         outline=stroke_fill if stroke else None,
                                         width=max(2, stroke // 2))
                if st.shadow:
                    draw_text(shadow, (cx, y + off), word, font, fill=sh_fill, stroke=stroke,
                              stroke_fill=sh_fill, emoji_font=st.emoji_font, paint_emoji=False)
                if glow and ws.active and not ws.boxed:
                    draw_text(glow, (cx, y), word, font, fill=hl_fill,
                              stroke=max(1, round(0.04 * size)), stroke_fill=hl_fill,
                              emoji_font=st.emoji_font, paint_emoji=False)
                # an outline in the color of the text would only blot it on the box
                blot = ws.boxed and st.box_text_color == st.stroke_color
                draw_text(text, (cx, y), word, font, fill=fill, stroke=0 if blot else stroke,
                          stroke_fill=stroke_fill, emoji_font=st.emoji_font)
                if ws.fill and not ws.boxed:
                    filled = blank()
                    draw_text(filled, (cx, y), word, font, fill=hl_fill, stroke=stroke,
                              stroke_fill=stroke_fill, emoji_font=st.emoji_font)
                    x0, _, x1, _ = text_box(word, font, stroke, st.emoji_font)
                    left = max(0, int(cx + x0))
                    edge = min(self.W, round(cx + x0 + (x1 - x0) * ws.fill / 100))
                    if edge > left:
                        text.paste(filled.crop((left, 0, edge, region[1])), (left, 0),
                                   filled.crop((left, 0, edge, region[1])))

        if glow:
            glow = glow.filter(ImageFilter.GaussianBlur(st.glow * self.size * 0.5))
            glow.alpha_composite(text)
            text = glow
        return _faded(self._over_shadow(text, shadow, self.size), alpha), top

    def _over_shadow(self, text: Image.Image, shadow: Image.Image, size: int) -> Image.Image:
        st = self.style
        if not st.shadow:
            return text
        if st.shadow_blur > 0:
            shadow = shadow.filter(ImageFilter.GaussianBlur(st.shadow_blur * size))
        shadow.alpha_composite(text)
        return shadow

    def _title_layer(self, alpha: int) -> tuple[Image.Image, int]:
        if self._title_image is None:
            st, size = self.style, self.title_size
            font = load_font(st.font, size, st.font_index)
            pitch, stroke = 1.12 * size, round(st.stroke * size)
            first = st.title_baseline * self.H
            top = max(0, int(first - 1.5 * size))
            bottom = min(self.H, int(first + (len(self.title_lines) - 1) * pitch + size))
            region = (self.W, max(1, bottom - top))
            text = Image.new("RGBA", region, (0, 0, 0, 0))
            shadow = Image.new("RGBA", region, (0, 0, 0, 0))
            sh_fill = (0, 0, 0, round(255 * st.shadow_opacity))
            for n, row in enumerate(self.title_lines):
                y = first + n * pitch - top
                for piece, on, cx, _ in row:
                    draw_text(shadow, (cx, y + st.shadow_offset * size), piece, font,
                              fill=sh_fill, stroke=stroke, stroke_fill=sh_fill,
                              emoji_font=st.emoji_font, paint_emoji=False)
                    draw_text(text, (cx, y), piece, font, stroke=stroke,
                              fill=(*(st.title_highlight if on else st.title_color), 255),
                              stroke_fill=(*st.stroke_color, 255), emoji_font=st.emoji_font)
            self._title_image = (self._over_shadow(text, shadow, size), top)
        layer, top = self._title_image
        return _faded(layer, alpha), top

    def _key(self, t: float) -> tuple | None:
        cue, title = self._state(t), self._title_state(t)
        return None if cue is None and title is None else (cue, title)

    def _draw(self, key: tuple) -> Image.Image:
        cue, title = key
        frame = Image.new("RGBA", (self.W, self.H), (0, 0, 0, 0))
        with _FONT_LOCK:
            if title is not None:
                layer, top = self._title_layer(title)
                frame.paste(layer, (0, top))
            if cue is not None:
                layer, top = self._cue_layer(cue)
                if title is None:
                    frame.paste(layer, (0, top))
                else:
                    frame.alpha_composite(layer, (0, top))
        return frame

    def frame_image(self, t: float) -> Image.Image:
        key = self._key(t)
        if key is None:
            return Image.new("RGBA", (self.W, self.H), (0, 0, 0, 0))
        return self._draw(key)

    def frame_bytes(self, t: float) -> bytes:
        key = self._key(t)
        if key is None:
            return self._empty
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        data = self._draw(key).tobytes()
        self._cache[key] = data
        if len(self._cache) > 24:
            self._cache.popitem(last=False)
        return data

    def frames(self, count: int) -> Iterator[bytes]:
        for n in range(count):
            yield self.frame_bytes(n / self.fps)

    def strips(self, cue: int | None, max_fps: float = 30
               ) -> Iterator[tuple[float, Image.Image, int]]:
        """The distinct pictures of one caption, or of the title when ``cue`` is None,
        as ``(time it appears, strip, top)``. The editor plays them over the video."""
        shown = self.title if cue is None else self.cues[cue]
        if shown is None:
            return
        # a blink of a caption could fall between two frames of a slower preview
        fps = self.fps if shown.end - shown.start < 0.25 else min(self.fps, max_fps)
        previous = None
        for n in range(math.ceil(shown.start * fps - 1e-6), math.ceil(shown.end * fps - 1e-6)):
            t = max(n / fps, shown.start)
            state = self._title_state(t) if cue is None else self._state(t)
            if state is None or state == previous or (cue is not None and state[0] != cue):
                continue
            previous = state
            with _FONT_LOCK:
                layer, top = self._title_layer(state) if cue is None else self._cue_layer(state)
            yield t, layer, top


def _faded(layer: Image.Image, alpha: int) -> Image.Image:
    if alpha >= 255:
        return layer
    layer = layer.copy()
    layer.putalpha(layer.getchannel("A").point(lambda v: v * alpha // 255))
    return layer
