import wave
from fractions import Fraction

import numpy as np
import pytest

from wordcaps.audio import analyze, extract_wav
from wordcaps.models import Title, Word, WordcapsError
from wordcaps.trim import (
    Plan,
    cut_wav,
    plan_cuts,
    retime_title,
    retime_words,
    trim_video,
)
from wordcaps.video import probe

FPS = Fraction(30)


def test_plan_keeps_speech_with_some_air():
    plan = plan_cuts([(1.0, 2.0), (4.0, 5.0)], FPS, 180, lead=0.1, tail=0.2)
    assert plan.spans == [(27, 66), (117, 156)]
    assert plan.duration == pytest.approx(2.6)
    assert plan.removed == pytest.approx(3.4)


def test_short_pauses_and_edges_are_left_alone():
    plan = plan_cuts([(0.3, 2.0), (2.4, 5.8)], FPS, 180, min_silence=0.5)
    assert plan.spans == [(0, 180)]


def test_no_speech_is_an_error():
    with pytest.raises(WordcapsError, match="no speech"):
        plan_cuts([], FPS, 180)


def test_quiet_captioned_words_are_not_cut():
    # the first word fades out below the threshold, the second is all whispered
    words = [Word("fading", 1.2, 2.6), Word("whisper", 3.8, 4.2)]
    plan = plan_cuts([(1.0, 1.6), (6.0, 7.0)], FPS, 240,
                     protect=[(w.start, w.end) for w in words])
    assert len(plan.spans) == 3
    assert [w.duration for w in retime_words(words, plan)] == pytest.approx([1.4, 0.4], abs=0.001)


def test_map_time():
    plan = Plan([(30, 60), (90, 120)], FPS, 150)
    assert plan.map_time(0.5) == 0
    assert plan.map_time(1.5) == pytest.approx(0.5)
    assert plan.map_time(2.5) == pytest.approx(1.0)  # inside the cut
    assert plan.map_time(3.5) == pytest.approx(1.5)
    assert plan.map_time(9) == pytest.approx(2.0)


def test_title_keeps_its_length_within_the_video():
    plan = Plan([(30, 60), (90, 120)], FPS, 150)
    assert retime_title(Title("A", 0, 1.5), plan) == Title("A", 0, 1.5)
    assert retime_title(Title("A", 0, 3), plan).end == 2.0
    assert retime_title(None, plan) is None


def test_cut_wav_has_the_exact_length(tmp_path):
    rate = 48000
    with wave.open(str(tmp_path / "in.wav"), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.full((rate * 3, 2), 9000, dtype=np.int16).tobytes())
    # 29.97 fps, and a last stretch that goes past the end of the audio
    plan = Plan([(1, 20), (33, 47), (70, 100)], Fraction(30000, 1001), 100)
    cut_wav(tmp_path / "in.wav", tmp_path / "out.wav", plan)
    with wave.open(str(tmp_path / "out.wav")) as r:
        assert r.getnframes() == round(63 * 1001 / 30000 * rate)
        data = np.frombuffer(r.readframes(-1), dtype=np.int16).reshape(-1, 2)
    joint = round(19 * 1001 / 30000 * rate)
    assert abs(data[joint, 0]) < 100 and data[joint // 2, 0] == 9000  # faded, no click


def test_picture_and_sound_stay_together(make_video, tmp_path):
    video = make_video(duration=6.0, bursts=((0.6, 1.2), (2.4, 3.0), (4.4, 5.0)))
    out = tmp_path / "out.mp4"
    plan = trim_video(video, out, preset="ultrafast")
    info = probe(out)
    assert info.frame_count == plan.kept_frames
    blocks = analyze(extract_wav(out, tmp_path / "o.wav")).blocks
    assert len(blocks) == 3
    for (start, _), original in zip(blocks, (0.6, 2.4, 4.4), strict=True):
        assert start == pytest.approx(plan.map_time(original), abs=0.08)


def test_video_without_audio(make_video, tmp_path):
    import subprocess
    silent = tmp_path / "silent.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(make_video(duration=1.0)), "-an",
                    "-c:v", "copy", str(silent)], check=True)
    with pytest.raises(WordcapsError, match="no audio"):
        trim_video(silent, tmp_path / "o.mp4")


def test_cut_wav_in_chunks_gives_the_same_sound(tmp_path, monkeypatch):
    import wordcaps.trim as trim
    noise = np.random.default_rng(1).integers(-9000, 9000, (48000 * 2, 2), dtype=np.int16)
    with wave.open(str(tmp_path / "in.wav"), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(noise.tobytes())
    plan = Plan([(0, 20), (30, 60)], FPS, 60)
    cut_wav(tmp_path / "in.wav", tmp_path / "whole.wav", plan)
    monkeypatch.setattr(trim, "CHUNK", 700)
    cut_wav(tmp_path / "in.wav", tmp_path / "chunks.wav", plan)
    assert (tmp_path / "whole.wav").read_bytes() == (tmp_path / "chunks.wav").read_bytes()


@pytest.mark.parametrize("kind", ["mp4", "mkv"])
def test_picture_that_starts_after_the_sound(tmp_path, make_video, kind):
    import subprocess
    sound = make_video(width=160, height=90, duration=6.0, bursts=((2.3, 2.8), (5.1, 5.7)))
    late = tmp_path / f"late.{kind}"
    subprocess.run(["ffmpeg", "-v", "error", "-itsoffset", "2", "-f", "lavfi", "-i",
                    "testsrc2=s=160x90:r=30:d=4", "-i", str(sound), "-map", "0:v", "-map", "1:a",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "copy", str(late)],
                   check=True)
    assert probe(late).duration == pytest.approx(6.0, abs=0.1)
    out = tmp_path / "o.mp4"
    trim_video(late, out, preset="ultrafast")
    assert len(analyze(extract_wav(out, tmp_path / "o.wav")).blocks) == 2


@pytest.mark.parametrize("picture", [3, 3.7])  # the second ends just before the speech
def test_speech_after_the_picture_ends(tmp_path, make_video, picture):
    import subprocess
    sound = make_video(width=160, height=90, duration=6.0, bursts=((0.5, 1.1), (5.3, 5.8)))
    short = tmp_path / "short.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-itsoffset", "2", "-f", "lavfi", "-i",
                    f"testsrc2=s=160x90:r=30:d={picture}", "-i", str(sound),
                    "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "copy", str(short)],
                   check=True)
    out = tmp_path / "o.mp4"
    plan = trim_video(short, out, preset="ultrafast")
    assert probe(out).frame_count == plan.kept_frames
    blocks = analyze(extract_wav(out, tmp_path / "o.wav")).blocks
    assert [e - s for s, e in blocks] == pytest.approx([0.6, 0.5], abs=0.06)
