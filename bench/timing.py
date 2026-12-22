"""Measure how far each speech-to-text engine is from the true word times.

    python bench/timing.py CLIPS [--engine NAME ...] [--model base] [--json out.json]

CLIPS holds pairs of ``name.wav`` and ``name.words.json`` (a list of
``{"text", "start"}``, seconds). ``make_clips.ps1`` generates them; clips timed
by hand work too. Words go through the same steps as ``wordcaps burn``:
segments, transcription, then ``refine_words``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np

from wordcaps.align import refine_words
from wordcaps.models import Word, WordcapsError
from wordcaps.transcribe import get_backend, transcribe_media

ENGINES = ("whisper.cpp", "faster-whisper")


def normalize(text: str) -> str:
    return re.sub(r"[^\w]", "", text.lower())


def match_words(reference: list[Word], heard: list[Word]) -> list[tuple[Word, Word]]:
    """Pair the words both lists agree on, in order. Misheard words are left out."""
    a = [normalize(w.text) for w in reference]
    b = [normalize(w.text) for w in heard]
    blocks = SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks()
    return [(reference[m.a + i], heard[m.b + i]) for m in blocks for i in range(m.size)]


def summarize(errors: list[float], total: int) -> dict:
    """``errors`` are signed start errors in seconds, positive when late."""
    if not errors:
        return {"words": total, "matched": 0}
    e = np.array(errors)
    size = np.abs(e)
    return {
        "words": total,
        "matched": len(e),
        "median_ms": round(float(np.median(size)) * 1000),
        "p90_ms": round(float(np.percentile(size, 90)) * 1000),
        "bias_ms": round(float(np.median(e)) * 1000),
        "over_200ms_pct": round(float((size > 0.2).mean()) * 100, 1),
        "over_400ms_pct": round(float((size > 0.4).mean()) * 100, 1),
    }


def load_reference(wav: Path) -> list[Word]:
    data = json.loads(wav.with_suffix(".words.json").read_text(encoding="utf-8"))
    return [Word(w["text"], w["start"], w.get("end", w["start"])) for w in data]


def measure(engine: str, model: str, clips: list[Path], language: str, jobs: int) -> dict:
    backend = get_backend(engine, model)

    def one(wav: Path):
        reference = load_reference(wav)
        raw, analysis = transcribe_media(wav, backend, language=language)
        refined, _ = refine_words(raw, analysis.blocks)
        errors = {
            stage: [h.start - r.start for r, h in match_words(reference, words)]
            for stage, words in (("raw", raw), ("refined", refined))
        }
        return wav.stem, len(reference), errors

    started = time.perf_counter()
    with ThreadPoolExecutor(jobs) as pool:
        results = list(pool.map(one, clips))
    total = sum(n for _, n, _ in results)
    return {
        "seconds": round(time.perf_counter() - started, 1),
        **{
            stage: summarize([x for _, _, e in results for x in e[stage]], total)
            for stage in ("raw", "refined")
        },
        "clips": {name: summarize(e["refined"], n) for name, n, e in results},
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("clips", type=Path)
    p.add_argument("--engine", action="append", help=f"repeatable, default: {', '.join(ENGINES)}")
    p.add_argument("--model", default="base")
    p.add_argument("--language", default="en")
    p.add_argument("--jobs", type=int, default=2, help="clips measured at the same time")
    p.add_argument("--json", type=Path, help="also write every number, clip by clip")
    args = p.parse_args(argv)

    clips = sorted(w for w in args.clips.glob("*.wav") if w.with_suffix(".words.json").is_file())
    if not clips:
        p.error(f"no .wav with a .words.json next to it in {args.clips}")

    report = {}
    head = f"{'engine':<16}{'stage':<9}{'matched':>10}{'median':>9}{'p90':>9}{'bias':>9}"
    print(f"{head}{'>200ms':>9}{'>400ms':>9}")
    for engine in args.engine or ENGINES:
        try:
            result = report[engine] = measure(
                engine, args.model, clips, args.language, args.jobs)
        except WordcapsError as e:
            print(f"{engine:<16}skipped: {str(e).splitlines()[0]}")
            continue
        for stage in ("raw", "refined"):
            s = result[stage]
            if not s["matched"]:
                print(f"{engine:<16}{stage:<9}no word recognized")
                continue
            print(f"{engine:<16}{stage:<9}{s['matched']:>5}/{s['words']:<4}"
                  f"{s['median_ms']:>6} ms{s['p90_ms']:>6} ms{s['bias_ms']:>+6} ms"
                  f"{s['over_200ms_pct']:>8}%{s['over_400ms_pct']:>8}%")
    if args.json:
        args.json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0 if report else 1


if __name__ == "__main__":
    sys.exit(main())
