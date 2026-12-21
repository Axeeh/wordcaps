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
    silent_words,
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
    blocks = [(1.0, 2.0), (6.0, 7.0)]
    words = [Word("loud", 1.2, 1.8), Word("whisper", 3.8, 4.2)]
    assert silent_words(words, blocks) == [(3.8, 4.2)]
    plan = plan_cuts(blocks, FPS, 240, protect=silent_words(words, blocks))
    assert len(plan.spans) == 3
    assert retime_words(words, plan)[1].duration == pytest.approx(0.4, abs=0.001)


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
