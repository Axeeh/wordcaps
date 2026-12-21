"""Command line interface."""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from . import __version__, whisper_models
from .align import refine_words
from .audio import analyze, extract_wav
from .cues import group_words, regroup
from .export import to_ass, to_srt, to_vtt
from .fonts import BUNDLED, find_emoji_font, font_file
from .models import (
    Cue,
    Document,
    Source,
    Title,
    Word,
    WordcapsError,
    load_document,
    load_source,
    save_captions,
)
from .render import OverlayRenderer
from .style import Style, load_style, preset_names, style_from_captions
from .text import has_emoji
from .verify import check_coverage


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


# ---------------------------------------------------------------- helpers


def _parse_set(items: list[str] | None) -> dict:
    out = {}
    for item in items or []:
        if "=" not in item:
            raise WordcapsError(f"--set expects key=value, got {item!r}")
        k, v = item.split("=", 1)
        try:
            out[k.strip()] = tomllib.loads(f"v = {v}")["v"]
        except tomllib.TOMLDecodeError:
            out[k.strip()] = v
    return out


def _style(args, doc: Document | None = None) -> Style:
    """``--style`` wins, then the style saved in the captions file, then reel."""
    overrides = _parse_set(args.set)
    if doc and doc.style and args.style is None:
        return style_from_captions(doc.style, overrides)
    return load_style(args.style or "reel", overrides)


def _style_spec(args) -> dict | None:
    """What a captions file remembers of the style, None for the default one."""
    spec = {"extends": args.style or "reel", **_parse_set(args.set)}
    return None if spec == {"extends": "reel"} else spec


def _threshold(value: str) -> float | None:
    if value == "auto":
        return None
    try:
        return float(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError("threshold is a dBFS number or 'auto'") from e


def _group(words: list[Word], style: Style) -> list[Cue]:
    return group_words(words, **style.grouping())


def _open_captions(args) -> tuple[Document, Style]:
    """The captions file of the command, grouped, with the style to draw it in."""
    doc = load_document(args.captions)
    style = _style(args, doc)
    doc.cues = doc.cues or _group(doc.words, style)
    _hint_restyle(args.captions, style)
    return doc, style


def _hint_emoji(doc: Document, style: Style) -> None:
    texts = [c.text for c in doc.cues] + ([doc.title.text] if doc.title else [])
    if any(map(has_emoji, texts)) and not find_emoji_font(style.emoji_font):
        log("note: no color emoji font found, so emoji may show as empty boxes. Install one "
            "(Debian/Ubuntu: apt install fonts-noto-color-emoji) or set emoji_font to a file.")


def _hint_restyle(path: str, style: Style) -> None:
    """Captions keep the words and line lengths of the style they were made for."""
    try:
        source = load_source(path)
    except WordcapsError:  # only restyle needs it, so only restyle complains
        return
    if source and source.options != style.grouping():
        log(f"note: {path} was made for a style with other capitals, punctuation or caption "
            "lengths, and is used as it is. To adapt it, run `wordcaps restyle` on it with "
            "the same --style and --set options.")


def _vocab(value: str) -> list[str]:
    return [w for w in (" ".join(part.split()) for part in value.split(",")) if w]


def _transcribe(args, style: Style) -> tuple[list[Cue], str | None, Source]:
    from .transcribe import get_backend, transcribe_media

    backend = get_backend(args.backend, args.model, vocab=args.vocab)
    log(f"speech-to-text: {backend.name}, model {args.model}")
    lang = None if args.lang == "auto" else args.lang
    words, analysis = transcribe_media(args.input, backend, language=lang,
                                       threshold=args.threshold, progress=log)
    if not words:
        raise WordcapsError("no speech found. Try --threshold auto or a lower value like -40.")
    words, adjustments = refine_words(words, analysis.blocks)
    for a in adjustments:
        if "check" in a.note or args.verbose:
            log(f"  {a.word!r}: {a.before[0]:.2f}-{a.before[1]:.2f} -> "
                f"{a.after[0]:.2f}-{a.after[1]:.2f} ({a.note})")
    cues = _group(words, style)
    log(f"{len(words)} words in {len(cues)} captions")
    return cues, lang, Source(words, style.grouping())


def _coverage(video: str, cues: list[Cue], threshold: float | None) -> bool:
    with tempfile.TemporaryDirectory() as tmp:
        wav = extract_wav(video, Path(tmp) / "a.wav", align=True)
        analysis = analyze(wav, threshold=threshold)
    rep = check_coverage(analysis.blocks, cues)
    if rep.ok:
        log(f"verify: ok, all {len(rep.blocks)} speech blocks have captions")
    else:
        log(f"verify: {rep.uncovered_seconds:.2f}s of speech without captions:")
        for s, e in rep.uncovered:
            log(f"  {s:7.2f}s - {e:7.2f}s")
    for c in rep.silent_cues:
        log(f"  note: caption over silence at {c.start:.2f}s: {c.text!r}")
    return rep.ok


def _title(args) -> Title | None:
    if not (args.title and args.title.strip()):
        return None
    return Title(args.title.replace("\\n", "\n"), 0.0, args.title_time)


def _seconds(value: str) -> float:
    try:
        n = float(value)
    except ValueError:
        n = -1
    if not 0 <= n < float("inf"):
        raise argparse.ArgumentTypeError(f"{value!r} is not a number of seconds")
    return n


# ---------------------------------------------------------------- commands


def cmd_burn(args) -> int:
    from .video import burn, export_overlay, probe

    info = probe(args.input)
    src = Path(args.input)
    if args.overlay_only:
        out = Path(args.output or src.with_name(f"{src.stem}.captions.mov"))
    else:
        out = Path(args.output or src.with_name(f"{src.stem}.captioned.mp4"))
    if out.resolve() == src.resolve():
        raise WordcapsError("output would overwrite the input")

    title = _title(args)
    if args.captions:
        doc, style = _open_captions(args)
        title = title or doc.title
    else:
        style = _style(args)
        cues, lang, source = _transcribe(args, style)
        doc = Document(cues, language=lang)
        cap = out.with_name(f"{out.stem}.json")
        save_captions(cap, cues, lang, source, title=title, style=_style_spec(args))
        log(f"captions saved to {cap} (edit it and pass --captions to re-render)")

    cues, doc.title = doc.cues, title
    _hint_emoji(doc, style)
    log(f"{info.width}x{info.height} @ {float(info.fps):.3f} fps, {info.duration:.1f}s, "
        f"style {style.name}")
    renderer = OverlayRenderer(cues, style, info.width, info.height, float(info.fps), title)
    if args.overlay_only:
        export_overlay(out, renderer, info)
    else:
        burn(src, out, renderer, info, crf=args.crf, preset=args.preset)
    log(f"wrote {out}")
    if args.verify and info.has_audio and not args.overlay_only:
        return 0 if _coverage(str(out), cues, args.threshold) else 1
    return 0


def cmd_transcribe(args) -> int:
    style = _style(args)
    cues, lang, source = _transcribe(args, style)
    src = Path(args.input)
    out = Path(args.output or src.with_name(f"{src.stem}.json"))
    save_captions(out, cues, lang, source, style=_style_spec(args))
    log(f"wrote {out}")
    return 0


def cmd_restyle(args) -> int:
    style = _style(args)
    src = Path(args.captions)
    out = Path(args.output or src.with_name(f"{src.stem}.{Path(args.style or 'reel').stem}.json"))
    if out.resolve() == src.resolve():
        raise WordcapsError("output would overwrite the input")
    doc = load_document(src)
    source = load_source(src) if doc.cues else None
    if doc.cues and not source:
        log(f"note: {src} does not hold the original text (made by hand or by wordcaps "
            "0.1), so capitals and punctuation stay as they are")
    cues, source = regroup(doc.cues or doc.words, source, style)
    save_captions(out, cues, doc.language, source, title=doc.title, style=_style_spec(args))
    log(f"{len(source.words)} words in {len(cues)} captions")
    log(f"wrote {out}")
    return 0


def cmd_preview(args) -> int:
    from .video import preview, probe

    info = probe(args.input)
    doc, style = _open_captions(args)
    _hint_emoji(doc, style)
    cues = doc.cues
    t = args.at
    if t is None:
        c = cues[0]
        t = c.words[min(1, len(c.words) - 1)].start + 0.2
    renderer = OverlayRenderer(cues, style, info.width, info.height, float(info.fps), doc.title)
    out = args.output or "preview.png"
    preview(args.input, renderer, t).save(out)
    log(f"wrote {out} (t = {t:.2f}s)")
    return 0


def cmd_export(args) -> int:
    fmt = args.format or (Path(args.output).suffix.lstrip(".") if args.output else "srt")
    if fmt in ("srt", "vtt") and args.style is None and not args.set:
        # plain text: a saved style that cannot be found from here does not matter
        doc = load_document(args.captions)
        if not doc.cues:
            try:
                style = _style(args, doc)
            except WordcapsError as e:
                log(f"note: {e}. Captions grouped as in the default style.")
                style = load_style()
            doc.cues = _group(doc.words, style)
    else:
        doc, style = _open_captions(args)
    cues = doc.cues
    if fmt == "srt":
        text = to_srt(cues)
    elif fmt == "vtt":
        text = to_vtt(cues)
    elif fmt == "ass":
        w, h = (int(x) for x in args.size.lower().split("x"))
        text = to_ass(cues, style, w, h, doc.title)
    else:
        raise WordcapsError(f"unknown format {fmt!r} (srt, vtt, ass)")
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        log(f"wrote {args.output}")
    else:
        sys.stdout.write(text)
    return 0


def cmd_verify(args) -> int:
    doc = load_document(args.captions)
    cues = doc.cues or _group(doc.words, load_style("reel"))
    return 0 if _coverage(args.video, cues, args.threshold) else 1


def cmd_trim(args) -> int:
    from .trim import retime_cues, retime_title, retime_words, trim_video

    src = Path(args.input)
    out = Path(args.output or src.with_name(f"{src.stem}.trimmed.mp4"))
    if out.resolve() == src.resolve():
        raise WordcapsError("output would overwrite the input")
    cap = out.with_suffix(".json")
    doc, source = None, None
    if args.captions:
        if cap.resolve() == Path(args.captions).resolve():
            raise WordcapsError("output would overwrite the captions file, use another -o")
        doc, source = load_document(args.captions), load_source(args.captions)
    words = [w for c in doc.cues for w in c.words] + doc.words if doc else []
    plan = trim_video(src, out, threshold=args.threshold, min_silence=args.min_silence,
                      lead=args.pad_before, tail=args.pad_after, words=words, crf=args.crf,
                      preset=args.preset, progress=log)
    log(f"wrote {out}")
    if doc:
        cues = retime_cues(doc.cues, plan)
        if not cues:
            cues = _group(retime_words(doc.words, plan), style_from_captions(doc.style))
        if source:
            source = Source(retime_words(source.words, plan), source.options)
        save_captions(cap, cues, doc.language, source, title=retime_title(doc.title, plan),
                      style=doc.style)
        log(f"wrote {cap}, the same captions on the new times")
    return 0


def cmd_edit(args) -> int:
    from .editor import Session, serve

    src = Path(args.input)
    if not src.is_file():
        raise WordcapsError(f"video not found: {src}")
    fresh = src.with_name(f"{src.stem}.captioned.json")
    found = [p for p in (fresh, src.with_name(f"{src.stem}.json")) if p.is_file()]
    captions = Path(args.captions) if args.captions else found[0] if found else None
    spec = _style_spec(args) or ({"extends": "reel"} if args.style else None)
    if captions is None:
        cues, lang, source = _transcribe(args, _style(args))
        captions = fresh
        save_captions(captions, cues, lang, source, style=spec)
        log(f"captions saved to {captions}")
    else:
        log(f"opening {captions}")
        doc = load_document(captions)
        if args.set and args.style is None and doc.style:
            spec = {**doc.style, **_parse_set(args.set)}
        _hint_emoji(doc, _style(args, doc))
    serve(Session(src, captions, args.output, style=spec, threshold=args.threshold),
          args.port, open_browser=args.browser, log=log)
    return 0


def cmd_sheet(args) -> int:
    from .video import contact_sheet

    out = args.output or f"{Path(args.video).stem}.sheet.jpg"
    contact_sheet(args.video, args.count, args.cols).save(out, quality=90)
    log(f"wrote {out}")
    return 0


def cmd_styles(args) -> int:
    if args.show:
        sys.stdout.write(load_style(args.show).to_toml())
        return 0
    for name in preset_names():
        print(f"  {name:<10} {load_style(name).description}")
    print("\nShow all options of one: wordcaps styles --show reel")
    return 0


def cmd_models(args) -> int:
    if args.action == "download":
        path = whisper_models.download(args.name, force=args.force)
        log(f"ready: {path}")
        return 0
    have = {p.name for p in whisper_models.installed()}
    print(f"models folder: {whisper_models.models_dir()}")
    for name, size in whisper_models.KNOWN.items():
        mark = "installed" if f"ggml-{name}.bin" in have else ""
        print(f"  {name:<16} {size:>7}  {mark}")
    return 0


def cmd_doctor(args) -> int:
    ok = True

    def row(label: str, good: bool, detail: str) -> None:
        nonlocal ok
        print(f"  [{'ok' if good else '--'}] {label:<16} {detail}")

    for tool in ("ffmpeg", "ffprobe"):
        path = shutil.which(tool)
        ok &= bool(path)
        row(tool, bool(path), path or "missing (required)")
    if shutil.which("ffmpeg"):
        enc = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                             capture_output=True, encoding="utf-8", errors="replace").stdout
        for codec, use in (("libx264", "burn"), ("prores_ks", "--overlay-only")):
            row(codec, codec in enc, f"needed for {use}")
    cpp = shutil.which("whisper-cli") or shutil.which("whisper-cpp")
    row("whisper.cpp", bool(cpp), cpp or "not installed (brew install whisper-cpp)")
    models = whisper_models.installed()
    row("ggml models", bool(models),
        ", ".join(p.stem[5:] for p in models) or "none (wordcaps models download base)")
    fw = importlib.util.find_spec("faster_whisper") is not None
    row("faster-whisper", fw,
        "installed" if fw else "optional: pip install 'wordcaps[faster-whisper]'")
    for name in BUNDLED:
        row("font", bool(font_file(name)), name)
    emoji = find_emoji_font()
    row("emoji font", bool(emoji), emoji or "optional: apt install fonts-noto-color-emoji")
    if not (cpp and models) and not fw:
        print("\nNo speech-to-text backend ready: you can still burn an existing captions file.")
    return 0 if ok else 1


# ---------------------------------------------------------------- parser


def _add_style_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--style",
                   help="preset name or .toml file (default: the one saved in the captions "
                        "file, or reel). See: wordcaps styles")
    p.add_argument("--set", action="append", metavar="KEY=VALUE",
                   help="override one style option, e.g. --set highlight=#00E5FF (repeatable)")


def _add_stt_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--lang", default="auto",
                   help="spoken language code, e.g. en, it (default: auto)")
    p.add_argument("--backend", default="auto", help="whisper.cpp, faster-whisper or auto")
    p.add_argument("--model", default="base", help="model name or .bin path (default: base)")
    p.add_argument("--vocab", type=_vocab, default=[], metavar="WORDS",
                   help="names and terms to spell right, comma separated, "
                        'e.g. "Anthropic, Kubernetes"')
    p.add_argument("-v", "--verbose", action="store_true", help="log every timing correction")


def _add_threshold(p: argparse.ArgumentParser) -> None:
    p.add_argument("--threshold", type=_threshold, default=-32.0,
                   help="speech level in dBFS, or 'auto' (default: -32)")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="wordcaps",
        description="Word-by-word karaoke captions for any video, made locally with Whisper.",
    )
    ap.add_argument("--version", action="version", version=f"wordcaps {__version__}")
    sub = ap.add_subparsers(dest="command", required=True, metavar="command")

    p = sub.add_parser("burn", help="transcribe and burn captions into a video")
    p.add_argument("input")
    p.add_argument("-o", "--output")
    p.add_argument("--captions", help="use this captions file instead of transcribing")
    p.add_argument("--overlay-only", action="store_true",
                   help="write only the captions with alpha (ProRes 4444 .mov) for editors")
    p.add_argument("--crf", type=int, default=18, help="x264 quality, lower is better (18)")
    p.add_argument("--preset", default="medium", help="x264 speed preset (medium)")
    p.add_argument("--title", metavar="TEXT",
                   help="big text over the opening, *asterisks* highlight words")
    p.add_argument("--title-time", type=_seconds, default=3.0, metavar="SECONDS",
                   help="how long the title stays (3)")
    p.add_argument("--no-verify", dest="verify", action="store_false",
                   help="skip the speech coverage check")
    _add_style_args(p)
    _add_stt_args(p)
    _add_threshold(p)
    p.set_defaults(func=cmd_burn)

    p = sub.add_parser("edit", help="fix words, timing and look in the browser, then export")
    p.add_argument("input")
    p.add_argument("--captions", help="captions file to edit (default: the one next to the "
                                      "video, or a new transcription)")
    p.add_argument("-o", "--output", help="exported video (default: INPUT.captioned.mp4)")
    p.add_argument("--port", type=int, default=0, help="local port (default: a free one)")
    p.add_argument("--no-browser", dest="browser", action="store_false",
                   help="print the address without opening it")
    _add_style_args(p)
    _add_stt_args(p)
    _add_threshold(p)
    p.set_defaults(func=cmd_edit)

    p = sub.add_parser("trim", help="cut the silences out of a video")
    p.add_argument("input")
    p.add_argument("-o", "--output", help="default: INPUT.trimmed.mp4")
    p.add_argument("--captions", help="captions file to move onto the new times")
    p.add_argument("--min-silence", type=_seconds, default=0.5, metavar="SECONDS",
                   help="leave shorter pauses alone (0.5)")
    p.add_argument("--pad-before", type=_seconds, default=0.10, metavar="SECONDS",
                   help="silence kept before each phrase (0.10)")
    p.add_argument("--pad-after", type=_seconds, default=0.18, metavar="SECONDS",
                   help="silence kept after each phrase (0.18)")
    p.add_argument("--crf", type=int, default=18, help="x264 quality, lower is better (18)")
    p.add_argument("--preset", default="medium", help="x264 speed preset (medium)")
    _add_threshold(p)
    p.set_defaults(func=cmd_trim)

    p = sub.add_parser("transcribe", help="write an editable captions file")
    p.add_argument("input")
    p.add_argument("-o", "--output")
    _add_style_args(p)
    _add_stt_args(p)
    _add_threshold(p)
    p.set_defaults(func=cmd_transcribe)

    p = sub.add_parser("restyle", help="regroup a captions file for another style")
    p.add_argument("captions")
    p.add_argument("-o", "--output", help="default: CAPTIONS.STYLE.json")
    _add_style_args(p)
    p.set_defaults(func=cmd_restyle)

    p = sub.add_parser("preview", help="render one frame to check a style")
    p.add_argument("input")
    p.add_argument("captions")
    p.add_argument("--at", type=float, help="time in seconds (default: during the first caption)")
    p.add_argument("-o", "--output")
    _add_style_args(p)
    p.set_defaults(func=cmd_preview)

    p = sub.add_parser("export", help="convert captions to SRT, VTT or ASS")
    p.add_argument("captions")
    p.add_argument("-o", "--output")
    p.add_argument("-f", "--format", choices=("srt", "vtt", "ass"))
    p.add_argument("--size", default="1080x1920", help="video size for ASS (1080x1920)")
    _add_style_args(p)
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("verify", help="check that all speech in a video has captions")
    p.add_argument("video")
    p.add_argument("captions")
    _add_threshold(p)
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("sheet", help="contact sheet of a video, to review it at a glance")
    p.add_argument("video")
    p.add_argument("-o", "--output")
    p.add_argument("--count", type=int, default=24)
    p.add_argument("--cols", type=int, default=6)
    p.set_defaults(func=cmd_sheet)

    p = sub.add_parser("styles", help="list the built-in styles")
    p.add_argument("--show", metavar="NAME", help="print every option of a style as TOML")
    p.set_defaults(func=cmd_styles)

    p = sub.add_parser("models", help="list or download whisper.cpp models")
    p.add_argument("action", choices=("list", "download"), nargs="?", default="list")
    p.add_argument("name", nargs="?", default="base")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_models)

    p = sub.add_parser("doctor", help="check that ffmpeg, whisper and fonts are ready")
    p.set_defaults(func=cmd_doctor)
    return ap


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        # Windows defaults to a legacy code page, which breaks `export > file.srt`
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except WordcapsError as e:
        log(f"wordcaps: {e}")
        return 2
    except KeyboardInterrupt:
        log("interrupted")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
