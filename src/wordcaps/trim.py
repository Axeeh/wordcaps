"""Cut the silences out of a video, keeping sound, picture and captions together.

Where to cut comes from the same speech blocks used for timing. Cuts fall on
whole frames and the audio is cut on exactly the same instants, so nothing
drifts however many cuts there are.
"""

from __future__ import annotations

import math
import tempfile
import wave
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path

import numpy as np

from .audio import analyze, extract_wav, run_ffmpeg
from .models import Cue, Title, Word, WordcapsError
from .video import probe

FADE = 0.008       # seconds, on each side of a cut, so the sound does not click
MAX_CUTS = 900     # the list of cuts must fit on a Windows command line
AUDIO_RATE = 48000
CHUNK = 1 << 20     # audio samples held in memory at a time

Span = tuple[int, int]  # frames, end excluded


@dataclass
class Plan:
    """The stretches of a video to keep, in frames."""

    spans: list[Span]
    fps: Fraction
    frame_count: int

    def __post_init__(self) -> None:
        self._starts = [float(a / self.fps) for a, _ in self.spans]
        self._offsets = []
        total = 0
        for a, b in self.spans:
            self._offsets.append(float(total / self.fps))
            total += b - a
        self.kept_frames = total

    @property
    def duration(self) -> float:
        return float(self.kept_frames / self.fps)

    @property
    def removed(self) -> float:
        return float((self.frame_count - self.kept_frames) / self.fps)

    def map_time(self, t: float) -> float:
        """Where an instant of the original ends up. Inside a cut: at the cut."""
        i = bisect_right(self._starts, t) - 1
        if i < 0:
            return 0.0
        a, b = self.spans[i]
        return self._offsets[i] + min(t - self._starts[i], float((b - a) / self.fps))


def plan_cuts(
    blocks: list[tuple[float, float]],
    fps: Fraction,
    frame_count: int,
    *,
    min_silence: float = 0.5,
    lead: float = 0.10,
    tail: float = 0.18,
    protect: list[tuple[float, float]] | None = None,
) -> Plan:
    """Keep the speech plus a little air before (``lead``) and after (``tail``).

    A silence is cut only when it lasts at least ``min_silence`` seconds and
    something is left to cut once the air is kept. ``protect`` lists stretches to
    keep even though they may sound silent: the words that have a caption, whose
    quiet endings can fall below the threshold.
    """
    voiced = sorted([*blocks, *(protect or [])])
    if not voiced:
        raise WordcapsError("no speech found. Try --threshold auto or a lower value like -40.")
    merged: list[list[float]] = []
    for s, e in voiced:
        if merged and s - merged[-1][1] < max(min_silence, lead + tail):
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    end = float(frame_count / fps)
    if merged[0][0] < min_silence:
        merged[0][0] = 0.0
    if end - merged[-1][1] < min_silence:
        merged[-1][1] = end
    spans: list[Span] = []
    for s, e in merged:
        a = max(0, math.floor((s - lead) * fps))
        b = min(frame_count, math.ceil((e + tail) * fps))
        if spans and a <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(b, spans[-1][1]))
        elif b > a:
            spans.append((a, b))
    if not spans:
        raise WordcapsError("the speech found lies outside the video")
    return Plan(spans, fps, frame_count)


def retime_words(words: list[Word], plan: Plan) -> list[Word]:
    return [replace(w, start=round(plan.map_time(w.start), 4), end=round(plan.map_time(w.end), 4))
            for w in words]


def retime_cues(cues: list[Cue], plan: Plan) -> list[Cue]:
    return [Cue(retime_words(c.words, plan), c.lines) for c in cues]


def retime_title(title: Title | None, plan: Plan) -> Title | None:
    """A title keeps its length: it is read at the same speed after the cuts."""
    if title is None:
        return None
    start = plan.map_time(title.start)
    end = min(plan.duration, start + title.end - title.start)
    return Title(title.text, round(start, 4), round(end, 4)) if end > start else None


def cut_wav(src: str | Path, dest: str | Path, plan: Plan) -> None:
    """Copy the kept stretches of a 16-bit WAV, one at a time to spare memory."""
    with wave.open(str(src)) as r, wave.open(str(dest), "wb") as w:
        w.setparams(r.getparams())
        rate, channels = r.getframerate(), r.getnchannels()
        done = 0
        for n, (a, b) in enumerate(plan.spans):
            first, last = round(a / plan.fps * rate), round(b / plan.fps * rate)
            r.setpos(min(first, r.getnframes()))
            # exact total length, even when the audio stops before the picture
            done += b - a
            size = round(done / plan.fps * rate) - w.tell()
            fade = max(1, min(round(FADE * rate), size // 2))
            for at in range(0, size, CHUNK):
                m = min(CHUNK, size - at)
                data = np.frombuffer(r.readframes(min(m, max(0, last - first - at))),
                                     dtype=np.int16).reshape(-1, channels)
                out = np.zeros((m, channels), dtype=np.float32)
                out[:len(data)] = data
                place = np.arange(at, at + m, dtype=np.float32)[:, None]
                if n > 0 and at < fade:
                    out *= np.minimum(place / fade, 1)
                if n < len(plan.spans) - 1 and at + m > size - fade:
                    out *= np.minimum((size - 1 - place) / fade, 1)
                w.writeframes(np.round(out).astype(np.int16).tobytes())


def trim_video(
    src: str | Path,
    dst: str | Path,
    *,
    threshold: float | None = -32.0,
    min_silence: float = 0.5,
    lead: float = 0.10,
    tail: float = 0.18,
    words: list[Word] | None = None,
    crf: int = 18,
    preset: str = "medium",
    progress: Callable[[str], None] | None = None,
) -> Plan:
    """Write ``src`` without its silences and return what was kept."""
    info = probe(src)
    if not info.has_audio:
        raise WordcapsError(f"{src} has no audio, so there is no silence to find")
    fps = info.fps
    with tempfile.TemporaryDirectory() as tmp:
        full = extract_wav(src, Path(tmp) / "full.wav", sample_rate=AUDIO_RATE, channels=2,
                           align=True)
        blocks = analyze(extract_wav(full, Path(tmp) / "mono.wav"), threshold=threshold).blocks
        # speech that goes on after the picture ends is kept, over the last image
        frames, extra = info.frame_count, 0
        over = blocks[-1][1] - float(frames / fps) if blocks else 0
        if over > 0:
            # a sliver is only the sound track being a little longer: no need for air
            extra = math.ceil((blocks[-1][1] + (tail if over > 0.1 else 0)) * fps) - frames
        plan = plan_cuts(blocks, fps, frames + extra, min_silence=min_silence, lead=lead,
                         tail=tail, protect=[(w.start, w.end) for w in words or []])
        if len(plan.spans) > MAX_CUTS:
            raise WordcapsError(f"{len(plan.spans)} cuts are too many for one go. Raise "
                                "--min-silence, or split the video.")
        if progress:
            progress(f"{max(0, len(plan.spans) - 1)} cuts between phrases, "
                     f"{plan.removed:.1f}s of silence removed: "
                     f"{info.duration:.1f}s -> {plan.duration:.1f}s")
        sound = Path(tmp) / "cut.wav"
        cut_wav(full, sound, plan)
        rate = f"{fps.numerator}/{fps.denominator}"
        keep = "+".join(f"between(n,{a},{b - 1})" for a, b in plan.spans)
        run_ffmpeg([
            "-i", str(src), "-i", str(sound),
            "-filter_complex",
            f"[0:v:0]fps={rate}:start_time=0,"
            f"tpad=stop_mode=clone:stop={extra},select='{keep}',setpts=N/({rate})/TB[v]",
            "-map", "[v]", "-map", "1:a", "-r", rate,
            "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dst),
        ], f"cannot cut {src}")
    return plan
