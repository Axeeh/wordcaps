"""Core data types and the editable captions file format."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

FORMAT_VERSION = 1


class WordcapsError(RuntimeError):
    """An error meant to be shown to the user as-is, without a traceback."""


@dataclass
class Word:
    text: str
    start: float
    end: float
    emphasis: bool = False  # this word only, unlike the style's list
    speaker: int = 1

    @property
    def duration(self) -> float:
        return self.end - self.start


@dataclass
class Cue:
    """A caption shown on screen as one unit, highlighted word by word.

    ``lines`` optionally forces the line breaks: it lists the index of the
    first word of each line, e.g. ``[0, 2]`` puts words 0-1 on the first line
    and the rest on the second. ``None`` lets the renderer decide.
    """

    words: list[Word]
    lines: list[int] | None = None

    @property
    def start(self) -> float:
        return self.words[0].start

    @property
    def end(self) -> float:
        return self.words[-1].end

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)

    @property
    def speaker(self) -> int:
        return self.words[0].speaker


@dataclass
class Title:
    """A big line of text on screen for a while, such as the hook of a Short.

    Words between asterisks are drawn in the highlight color: ``STOP *DOING* THIS``.
    """

    text: str
    start: float = 0.0
    end: float = 3.0


@dataclass
class Source:
    """The words as they were heard, kept next to the styled captions.

    Captions are stored the way they appear on screen (upper case, no
    punctuation, three words at a time...), which loses the original text.
    ``words`` keeps it, and ``options`` records the style options the captions
    were made with, so they can be regrouped for another style.
    """

    words: list[Word]
    options: dict = field(default_factory=dict)


@dataclass
class Document:
    """Everything a captions file can hold.

    ``words`` are loose words still to be grouped, for files without cues.
    ``style`` has the shape of a TOML style file, usually ``{"extends": "reel"}``
    plus the options that differ.
    """

    cues: list[Cue] = field(default_factory=list)
    words: list[Word] = field(default_factory=list)
    language: str | None = None
    source: Source | None = None
    title: Title | None = None
    style: dict | None = None


def cues_to_dict(cues: list[Cue], language: str | None = None) -> dict:
    out: dict = {"wordcaps": FORMAT_VERSION}
    if language:
        out["language"] = language
    items = []
    for c in cues:
        item: dict = {"words": [_word_to_list(w) for w in c.words]}
        if c.lines is not None:
            item["lines"] = c.lines
        emphasis = [i for i, w in enumerate(c.words) if w.emphasis]
        if emphasis:
            item["emphasis"] = emphasis
        if c.speaker != 1:
            item["speaker"] = c.speaker
        items.append(item)
    out["cues"] = items
    return out


def document_to_dict(doc: Document) -> dict:
    """The JSON of a captions file, as :func:`parse_document` reads it."""
    out = cues_to_dict(doc.cues, doc.language)
    if doc.title:
        out["title"] = {"text": doc.title.text, "start": doc.title.start, "end": doc.title.end}
    if doc.style:
        out["style"] = doc.style
    if doc.source:
        out["source"] = {"options": doc.source.options,
                         "words": [_word_to_list(w) for w in doc.source.words]}
    return out


def _word_to_list(w: Word) -> list:
    return [w.text, round(w.start, 4), round(w.end, 4)]


def save_captions(
    path: str | Path,
    cues: list[Cue],
    language: str | None = None,
    source: Source | None = None,
    *,
    title: Title | None = None,
    style: dict | None = None,
) -> None:
    """Write captions as JSON, one word per ``[text, start, end]`` triple.

    The layout keeps one cue per line so the file stays easy to fix by hand.
    ``source`` goes last, out of the way: only ``wordcaps restyle`` reads it.
    """
    data = cues_to_dict(cues, language)
    lines = ["{", f'  "wordcaps": {data["wordcaps"]},']
    if "language" in data:
        lines.append(f'  "language": {json.dumps(data["language"])},')
    if title:
        item = {"text": title.text, "start": round(title.start, 4), "end": round(title.end, 4)}
        lines.append(f'  "title": {json.dumps(item, ensure_ascii=False)},')
    if style:
        lines.append(f'  "style": {json.dumps(style, ensure_ascii=False)},')
    lines.append('  "cues": [')
    for i, item in enumerate(data["cues"]):
        sep = "," if i < len(data["cues"]) - 1 else ""
        lines.append("    " + json.dumps(item, ensure_ascii=False) + sep)
    if source is None:
        lines += ["  ]", "}"]
    else:
        lines += ["  ],", '  "source": {']
        lines.append(f'    "options": {json.dumps(source.options, ensure_ascii=False)},')
        lines.append('    "words": [')
        rows = [source.words[i:i + 8] for i in range(0, len(source.words), 8)]
        for i, row in enumerate(rows):
            text = json.dumps([_word_to_list(w) for w in row], ensure_ascii=False)[1:-1]
            lines.append("      " + text + ("," if i < len(rows) - 1 else ""))
        lines += ["    ]", "  }", "}"]
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def _parse_word(raw, where: str) -> Word:
    if isinstance(raw, dict):
        raw = [raw.get("text"), raw.get("start"), raw.get("end")]
    if not (isinstance(raw, list | tuple) and len(raw) == 3):
        raise WordcapsError(f"{where}: a word must be [text, start, end], got {raw!r}")
    text, start, end = raw
    try:
        w = Word(str(text), float(start), float(end))
    except (TypeError, ValueError) as e:
        raise WordcapsError(f"{where}: bad word {raw!r}") from e
    if not (math.isfinite(w.start) and math.isfinite(w.end)):
        raise WordcapsError(f"{where}: bad word {raw!r}")
    if w.end < w.start:
        raise WordcapsError(f"{where}: word {w.text!r} ends before it starts")
    return w


def _read_json(path: str | Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise WordcapsError(f"{path}: not a captions file")
        return data
    except FileNotFoundError as e:
        raise WordcapsError(f"captions file not found: {path}") from e
    except json.JSONDecodeError as e:
        raise WordcapsError(f"{path}: invalid JSON ({e})") from e


def load_source(path: str | Path) -> Source | None:
    """The original words of a captions file, or None for files without them
    (written by hand or by wordcaps 0.1)."""
    return parse_source(_read_json(path), path)


def parse_source(data: dict, path: str | Path = "captions") -> Source | None:
    raw = data.get("source")
    if raw is None:
        return None
    options = raw.get("options") if isinstance(raw, dict) else None
    words = raw.get("words") if isinstance(raw, dict) else None
    if not isinstance(options, dict) or not isinstance(words, list):
        raise WordcapsError(f"{path}: source must hold options and words. Remove it to go on "
                            "without the original text")
    for key in ("max_words", "max_chars", "max_pause"):
        if key in options and not isinstance(options[key], int | float):
            raise WordcapsError(f"{path}: source option {key} must be a number")
    return Source([_parse_word(w, f"{path}: source") for w in words], options)


def _parse_cue(item, where: str) -> Cue | None:
    if not isinstance(item, dict) or not isinstance(item.get("words", []), list):
        raise WordcapsError(f"{where} must be an object with a list of words")
    words = [_parse_word(w, where) for w in item.get("words", [])]
    if not words:
        return None
    lines = item.get("lines")
    if lines is not None and (
        not isinstance(lines, list) or not lines or any(type(i) is not int for i in lines)
        or lines[0] != 0 or sorted(set(lines)) != lines or lines[-1] >= len(words)
    ):
        raise WordcapsError(
            f"{where} has invalid lines {lines!r} "
            "(first-word indexes, starting at 0, increasing)"
        )
    emphasis = item.get("emphasis", [])
    if not isinstance(emphasis, list) or any(
        type(i) is not int or not 0 <= i < len(words) for i in emphasis
    ):
        raise WordcapsError(f"{where} has invalid emphasis {emphasis!r} (a list of word indexes, "
                            "from 0)")
    speaker = item.get("speaker", 1)
    if type(speaker) is not int or speaker < 1:
        raise WordcapsError(f"{where} has invalid speaker {speaker!r} (a number from 1)")
    for i, w in enumerate(words):
        w.emphasis, w.speaker = i in emphasis, speaker
    return Cue(words, lines)


def _parse_title(raw, where: str) -> Title | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("text"), str):
        raise WordcapsError(
            f'{where}: title must look like {{"text": "...", "start": 0, "end": 3}}')
    try:
        title = Title(raw["text"], float(raw.get("start", 0)), float(raw.get("end", 3)))
    except (TypeError, ValueError) as e:
        raise WordcapsError(f"{where}: title start and end must be numbers") from e
    if not 0 <= title.start < title.end < math.inf:
        raise WordcapsError(f"{where}: the title must end after it starts")
    return title if title.text.strip() else None


def parse_document(data: dict, path: str | Path = "captions") -> Document:
    """Check the parsed JSON of a captions file. ``path`` is only for messages."""
    for key in ("cues", "words"):
        if not isinstance(data.get(key, []), list):
            raise WordcapsError(f"{path}: {key} must be a list")
    cues = [_parse_cue(item, f"{path}: cue {i}") for i, item in enumerate(data.get("cues", []))]
    style = data.get("style")
    if style is not None and not isinstance(style, dict):
        raise WordcapsError(f"{path}: style must be an object, such as {{\"extends\": \"box\"}}")
    return Document(
        [c for c in cues if c],
        [_parse_word(w, f"{path}: words") for w in data.get("words", [])],
        data.get("language"),
        None,
        _parse_title(data.get("title"), str(path)),
        style,
    )


def load_document(path: str | Path) -> Document:
    """Read a captions file, without its ``source`` (see :func:`load_source`)."""
    doc = parse_document(_read_json(path), path)
    if not doc.cues and not doc.words:
        raise WordcapsError(f"{path}: no cues or words found")
    return doc


def load_captions(path: str | Path) -> tuple[list[Cue], list[Word], str | None]:
    """Read a captions file.

    Returns ``(cues, loose_words, language)``. A file may hold ready-made
    ``cues`` or a flat ``words`` list that still has to be grouped.
    """
    doc = load_document(path)
    return doc.cues, doc.words, doc.language
