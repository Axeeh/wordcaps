"""Group words into on-screen captions (cues)."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import replace

from .models import Cue, Source, Word, WordcapsError
from .style import Style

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
    sentence, after a comma once the cue has at least two words, or when
    another speaker takes over.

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
            or w.speaker != cur[-1].speaker
            or _SENTENCE_END.search(prev_raw)
            or (len(cur) >= 2 and _CLAUSE_END.search(prev_raw))
        ):
            groups.append(cur)
            cur, cur_chars = [], 0
        cur.append(replace(w, text=text))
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


def _split_pieces(typed: list[str], original: str, options: dict) -> list[str] | None:
    """The slices of ``original`` behind a word split by hand, or None if the
    typed pieces do not add up to it: ``TWO`` + ``THREE`` from ``Twothree,``
    gives ``Two`` + ``three,``. Only what the style hid comes back: a piece
    typed in a case of its own stays as typed."""
    bare = clean_text(original, uppercase=False, strip_punctuation=True)
    if len(typed) < 2 or "".join(typed).casefold() != bare.casefold():
        return None
    if sum(map(len, typed)) != len(bare):  # case folding changed the length
        return None
    head, _, tail = original.strip().partition(bare)
    out, at = [], 0
    for piece in typed:
        hidden = options.get("uppercase") and piece.isupper()
        out.append(bare[at:at + len(piece)] if hidden else piece)
        at += len(piece)
    if options.get("strip_punctuation"):
        out[0] = head + out[0]
        out[-1] += tail
    return out


def restore_words(cues: list[Cue], source: Source, reach: float = 2.0) -> list[Word]:
    """Undo the styling of ``cues``: the original words plus any manual edit.

    Grouping the source again gives the words exactly as they were written to
    the file, so whatever differs from that was edited by hand. An untouched
    word gets its original text and end back, an edited one keeps the edit, a
    deleted one stays deleted and an added one is taken as it is.

    If the words still read the same, they pair up in order. Otherwise each
    word is looked up by start time and text, then by text alone within
    ``reach`` seconds (retimed), then by start time alone (retyped).
    """
    opts = source.options
    clean = {k: bool(opts.get(k)) for k in ("uppercase", "strip_punctuation")}
    limits = {k: opts[k] for k in ("max_words", "max_chars", "max_pause") if k in opts}
    # originals[i] was written to the file as written[i]
    originals = [w for w in source.words if clean_text(w.text, **clean)]
    written = [w for c in group_words(source.words, **clean, **limits) for w in c.words]
    # a lone ellipsis, say: the style hid it, nobody deleted it
    out = [w for w in source.words if not clean_text(w.text, **clean)]

    def same(a: float, b: float) -> bool:
        return round(a, 4) == round(b, 4)

    words = [w for c in cues for w in c.words]
    match: dict[int, int] = {}  # index in words -> index in written
    if [w.text for w in words] == [o.text for o in written]:
        match = {n: n for n in range(len(words))}
    else:
        free = dict(enumerate(written))

        def claim(n: int, candidates: list[tuple[float, int]]) -> None:
            if candidates:
                match[n] = min(candidates)[1]
                del free[match[n]]

        by_start: dict[float, list[int]] = defaultdict(list)
        for i, o in free.items():
            by_start[round(o.start, 4)].append(i)
        same_start = [by_start.get(round(w.start, 4), []) for w in words]
        for n, w in enumerate(words):  # untouched
            claim(n, [(0, i) for i in same_start[n] if i in free and free[i].text == w.text])
        for n, w in enumerate(words):  # retimed
            if n not in match:
                claim(n, [(abs(o.start - w.start), i) for i, o in free.items()
                          if o.text == w.text and abs(o.start - w.start) <= reach])
        for n in range(len(words)):  # retyped
            if n not in match:
                claim(n, [(0, i) for i in same_start[n] if i in free])

    texts = [w.text for w in words]  # added words stay as typed
    for n, i in match.items():
        if texts[n] == written[i].text:
            texts[n] = originals[i].text
            continue
        last = n + 1
        while last < len(words) and last not in match and words[last].start < written[i].end:
            last += 1
        pieces = _split_pieces([w.text for w in words[n:last]], originals[i].text, clean)
        if pieces:
            texts[n:last] = pieces
        else:
            texts[n] = _unstyle(texts[n], originals[i].text, clean)

    for n, w in enumerate(words):
        end = w.end
        # grouping stretched this word up to the next one
        if n in match and same(end, written[match[n]].end) and originals[match[n]].end > w.start:
            end = originals[match[n]].end
        out.append(replace(w, text=texts[n], end=end))
    return sorted(out, key=lambda w: w.start)


def regroup(captions: list[Cue] | list[Word], source: Source | None, style: Style
            ) -> tuple[list[Cue], Source]:
    """Group captions again for ``style``, keeping the manual edits.

    Without a ``source`` the original capitals and punctuation are gone, so the
    words are used as they are.
    """
    if captions and isinstance(captions[0], Word):
        words = list(captions)
    elif source:
        words = restore_words(captions, source)
    else:
        words = [w for c in captions for w in c.words]
    # as precise as the file, so grouping the saved source again gives the same captions
    words = [replace(w, start=round(w.start, 4), end=round(w.end, 4)) for w in words]
    cues = group_words(words, **style.grouping())
    if not cues:
        raise WordcapsError(f"nothing left to show with style {style.name}: "
                            "the captions are only punctuation, which it removes")
    return cues, Source(words, style.grouping())
