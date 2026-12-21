"""Speech-to-text backends that return word-level timestamps.

* ``whisper.cpp`` (default): runs the ``whisper-cli`` binary, fast on Apple
  Silicon, no Python ML stack needed.
* ``faster-whisper``: pure pip install (``pip install wordcaps[faster-whisper]``),
  handy on Linux and Windows.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Protocol

from . import whisper_models
from .align import plan_segments
from .audio import SAMPLE_RATE, Analysis, analyze, extract_wav, read_wav
from .models import Word, WordcapsError

WHISPER_CPP_BINARIES = ("whisper-cli", "whisper-cpp")


class Backend(Protocol):
    name: str

    def transcribe(self, wav: Path, language: str | None) -> list[Word]: ...


def merge_tokens(tokens: list[tuple[float, float, str]]) -> list[Word]:
    """Join sub-word tokens into words.

    whisper.cpp emits one token per segment with ``-ml 1``; a token that does
    not start with a space continues the previous word ("fighi" + "ssima").
    Bracketed non-speech tags such as ``[BLANK_AUDIO]`` are dropped.
    """
    out: list[Word] = []
    for start, end, text in tokens:
        bare = text.strip()
        if not bare or (bare.startswith("[") and bare.endswith("]")):
            continue
        if text.startswith(" ") or not out:
            out.append(Word(bare, start, end))
        else:
            out[-1].end = end
            out[-1].text += bare
    return out


class WhisperCpp:
    name = "whisper.cpp"

    def __init__(self, model: str = "base", *, binary: str | None = None,
                 gpu: bool = True, threads: int | None = None, vocab: Sequence[str] = ()):
        self.model = whisper_models.resolve(model)
        self.binary = binary or next(
            (b for b in map(shutil.which, WHISPER_CPP_BINARIES) if b), None
        )
        if not self.binary:
            raise WordcapsError(
                "whisper.cpp not found (whisper-cli). Install it "
                "(macOS: brew install whisper-cpp) or use --backend faster-whisper."
            )
        self.gpu, self.threads = gpu, threads
        self.prompt = ["--prompt", ", ".join(vocab)] if vocab else []
        if vocab and "--carry-initial-prompt" in self._help():
            # older builds only show the prompt to the first 30 seconds of a segment
            self.prompt.append("--carry-initial-prompt")

    def _help(self) -> str:
        res = subprocess.run([self.binary, "--help"], capture_output=True,
                             encoding="utf-8", errors="replace")
        return res.stdout + res.stderr

    def _run(self, wav: Path, language: str | None, base: Path) -> subprocess.CompletedProcess:
        cmd = [self.binary, "-m", str(self.model), "-f", str(wav),
               "-l", language or "auto", "-ml", "1", "-oj", "-of", str(base)]
        if not self.gpu:
            cmd.append("-ng")
        if self.threads:
            cmd += ["-t", str(self.threads)]
        cmd += self.prompt
        return subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace")

    def transcribe(self, wav: Path, language: str | None) -> list[Word]:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "out"
            res = self._run(wav, language, base)
            if res.returncode != 0 and self.gpu:
                # no usable GPU (VMs, sandboxes, old drivers): stay on the CPU from now on
                self.gpu = False
                res = self._run(wav, language, base)
            if res.returncode != 0:
                raise WordcapsError(f"whisper.cpp failed:\n{res.stderr.strip()[-2000:]}")
            data = json.loads(base.with_suffix(".json").read_text(encoding="utf-8"))
        tokens = [
            (s["offsets"]["from"] / 1000.0, s["offsets"]["to"] / 1000.0, s["text"])
            for s in data.get("transcription", [])
        ]
        return merge_tokens(tokens)


class FasterWhisper:
    name = "faster-whisper"

    def __init__(self, model: str = "base", *, device: str = "auto", compute_type: str = "int8",
                 vocab: Sequence[str] = ()):
        self.hotwords = ", ".join(vocab) or None
        try:
            from faster_whisper import WhisperModel
        except ImportError as e:
            raise WordcapsError(
                "faster-whisper is not installed: pip install 'wordcaps[faster-whisper]'"
            ) from e
        try:
            self._model = WhisperModel(model, device=device, compute_type=compute_type)
        except Exception as e:
            # download or load failures (offline, proxy, unknown model name) surface
            # from huggingface_hub/ctranslate2 as arbitrary exceptions
            raise WordcapsError(
                f"faster-whisper could not load model '{model}': {e}\n"
                "check the model name and your connection (the first run downloads it)"
            ) from e

    def transcribe(self, wav: Path, language: str | None) -> list[Word]:
        # samples, not the path: faster-whisper opens files with PyAV, whose new
        # releases keep breaking it, and the audio is decoded already
        samples, rate = read_wav(wav)
        if rate != SAMPLE_RATE:
            with tempfile.TemporaryDirectory() as tmp:
                samples, _ = read_wav(extract_wav(wav, Path(tmp) / "a.wav"))
        segments, _ = self._model.transcribe(samples.astype("float32"), language=language,
                                             word_timestamps=True, hotwords=self.hotwords)
        # same convention as whisper.cpp: no leading space means the piece
        # continues the previous word ("word" + "-by" + "-word")
        return merge_tokens([
            (float(w.start), float(w.end), w.word)
            for seg in segments for w in (seg.words or [])
        ])


def get_backend(name: str = "auto", model: str = "base", *,
                vocab: Sequence[str] = ()) -> Backend:
    """``vocab`` lists names and terms the speech is likely to contain."""
    if name in ("whisper.cpp", "whispercpp", "cpp"):
        return WhisperCpp(model, vocab=vocab)
    if name in ("faster-whisper", "faster"):
        return FasterWhisper(model, vocab=vocab)
    if name != "auto":
        raise WordcapsError(f"unknown backend '{name}' (use whisper.cpp or faster-whisper)")
    errors = []
    for cls in (WhisperCpp, FasterWhisper):
        try:
            return cls(model, vocab=vocab)
        except WordcapsError as e:
            errors.append(f"  {cls.name}: {e}")
    raise WordcapsError("no speech-to-text backend available:\n" + "\n".join(errors))


def transcribe_media(
    src: str | Path,
    backend: Backend,
    *,
    language: str | None = None,
    threshold: float | None = -32.0,
    progress: Callable[[str], None] | None = None,
) -> tuple[list[Word], Analysis]:
    """Transcribe a media file segment by segment, cutting away dead air.

    Returns words on the timeline of ``src`` plus the loudness analysis, which
    the caller needs for :func:`wordcaps.align.refine_words`.
    """
    with tempfile.TemporaryDirectory() as tmp:
        full = extract_wav(src, Path(tmp) / "full.wav", align=True)
        analysis = analyze(full, threshold=threshold)
        segments = plan_segments(analysis.blocks)
        words: list[Word] = []
        for i, (s, e) in enumerate(segments, 1):
            if progress:
                progress(f"transcribing segment {i}/{len(segments)} ({s:.1f}s-{e:.1f}s)")
            seg = extract_wav(full, Path(tmp) / f"seg{i}.wav", start=s, duration=e - s)
            for w in backend.transcribe(seg, language):
                words.append(Word(w.text, round(w.start + s, 4), round(w.end + s, 4)))
    return words, analysis
