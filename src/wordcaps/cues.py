"""Group words into on-screen captions (cues)."""

from __future__ import annotations

import re
from collections import defaultdict

from .models import Cue, Source, Word

_SENTENCE_END = re.compile(r"[.!?…]+[\"'”»)]*$")
_CLAUSE_END = re.compile(r"[,;:–]+[\"'”»)]*$")
_PUNCT_EDGES = re.compile(r"^[\"'“”«»(\[¿¡]+|[\"'“”«»)\].,;:!?…]+$")


def clean_text(text: str, *, uppercase: bool, strip_punctuation: bool) -> str:
    text = text.strip()
    if strip_punctuation:
        # only at the edges: keeps "3-4", "l'acqua", "e-mail"
        prev = None
        while prev != text:
            prev, text = text, _PUNCT_EDGES.sub("", text)
    return text.upper() if uppercase else text


def group_words(
    words: list[Word],
    *,
    max_words: int = 3,
    max_chars: int = 22,
    max_pause: float = 0.35,
    gap_fill: float = 0.3,
    uppercase: bool = True,
    strip_punctuation: bool = True,
) -> list[Cue]:
    """Split a word stream into cues.

    A new cue starts when the current one would exceed ``max_words`` or
    ``max_chars``, after a pause longer than ``max_pause``, after the end of a
    sentence, or after a comma once the cue has at least two words.

    Inside a cue each word is stretched to the start of the next, so the
    karaoke highlight never blinks off between words; between cues, gaps
    shorter than ``gap_fill`` are closed for the same reason.
    """
    groups: list[list[Word]] = []
    cur: list[Word] = []
    cur_chars = 0
    prev_raw = ""
    for w in words:
        text = clean_text(w.text, uppercase=uppercase, strip_punctuation=strip_punctuation)
        if not text:
            continue
        if cur and (
            len(cur) >= max_words
            or cur_chars + 1 + len(text) > max_chars
            or w.start - cur[-1].end > max_pause
            or _SENTENCE_END.search(prev_raw)
            or (len(cur) >= 2 and _CLAUSE_END.search(prev_raw))
        ):
            groups.append(cur)
            cur, cur_chars = [], 0
        cur.append(Word(text, w.start, w.end))
        cur_chars += len(text) + (1 if cur_chars else 0)
        prev_raw = w.text.strip()
    if cur:
        groups.append(cur)

    for g in groups:
        for a, b in zip(g, g[1:], strict=False):
            a.end = max(a.start, b.start)
    for a, b in zip(groups, groups[1:], strict=False):
        gap = b[0].start - a[-1].end
        if 0 < gap <= gap_fill:
            a[-1].end = b[0].start
        elif gap < 0:
            a[-1].end = max(a[-1].start, b[0].start)
    return [Cue(g) for g in groups]


def _unstyle(text: str, original: str, options: dict) -> str:
    """Give a hand-typed caption word the case and punctuation it had in speech.

    Someone fixing ``PLASMO`` types ``PLASMA``, in the look of the captions
    around it. If Whisper heard ``Plasmo,`` the word meant is ``Plasma,``.
    Anything typed in a case of its own (``iPhone``) is kept as typed.
    """
    bare = clean_text(original, uppercase=False, strip_punctuation=True)
    if options.get("uppercase") and text.isupper():
        acronym = len(bare) > 1 and bare.isupper()
        if not acronym:
            text = text.lower()
            if bare[:1].isupper():
                text = text[:1].upper() + text[1:]
    # punctuation typed by hand wins over the one Whisper heard
    untouched = text == clean_text(text, uppercase=False, strip_punctuation=True)
    if options.get("strip_punctuation") and bare and untouched:
        head, _, tail = original.strip().partition(bare)
        text = head + text + tail
    return text


def restore_words(cues: list[Cue], source: Source, reach: float = 2.0) -> list[Word]:
    """Undo the styling of ``cues``: the original words plus any manual edit.

    An untouched word gets its original text and end back. An edited one keeps
    the edit, a deleted one stays deleted, an added one is taken as it is.
    Each word is looked up in the source by start time and text, then by text
    alone within ``reach`` seconds (retimed by hand), then by start time alone
    (retyped by hand).
    """
    clean = {k: bool(source.options.get(k)) for k in ("uppercase", "strip_punctuation")}
    shown = [(w, clean_text(w.text, **clean)) for w in source.words]
    # a lone ellipsis, say: the style hid it, nobody deleted it
    out = [w for w, text in shown if not text]
    shown = [(w, text) for w, text in shown if text]
    following = [w.start for w, _ in shown[1:]] + [None]

    words = [w for c in cues for w in c.words]
    match: dict[int, int] = {}  # index in words -> index in shown
    free = dict(enumerate(shown))

    def claim(n: int, candidates: list[tuple[float, int]]) -> None:
        if candidates:
            match[n] = min(candidates)[1]
            del free[match[n]]

    by_start: dict[float, list[int]] = defaultdict(list)
    for i, (src, _) in free.items():
        by_start[round(src.start, 4)].append(i)
    same_start = [by_start.get(round(w.start, 4), []) for w in words]
    for n, w in enumerate(words):  # untouched
        claim(n, [(0, i) for i in same_start[n] if i in free and free[i][1] == w.text])
    for n, w in enumerate(words):  # moved
        if n not in match:
            claim(n, [(abs(src.start - w.start), i) for i, (src, text) in free.items()
                      if text == w.text and abs(src.start - w.start) <= reach])
    for n in range(len(words)):  # retyped
        if n not in match:
            claim(n, [(0, i) for i in same_start[n] if i in free])

    for n, w in enumerate(words):
        if n not in match:
            out.append(Word(_unstyle(w.text, "", clean), w.start, w.end))
            continue
        src, text = shown[match[n]]
        # grouping stretches a word up to the next one: that is not an edit
        end = src.end if w.end == following[match[n]] and src.end > w.start else w.end
        out.append(Word(src.text if w.text == text else _unstyle(w.text, src.text, clean),
                        w.start, end))
    return sorted(out, key=lambda w: w.start)
