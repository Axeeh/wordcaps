import os
import shutil
import wave
from pathlib import Path

import pytest

from wordcaps.transcribe import dtw_preset, merge_tokens, segment_tokens


@pytest.fixture
def silence(tmp_path):
    path = tmp_path / "x.wav"
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(16000)
        f.writeframes(bytes(3200))
    return path


def test_merge_tokens_joins_subwords_and_drops_tags():
    toks = [(0.0, 0.2, " Ciao"), (0.2, 0.5, " fighi"), (0.5, 0.8, "ssima"),
            (0.8, 0.9, "!"), (0.9, 1.0, " [BLANK_AUDIO]"), (1.0, 1.2, " ok")]
    words = merge_tokens(toks)
    assert [(w.text, w.start, w.end) for w in words] == [
        ("Ciao", 0.0, 0.2), ("fighissima!", 0.2, 0.9), ("ok", 1.0, 1.2)]


def test_faster_whisper_load_failure_is_actionable(monkeypatch):
    import sys
    import types

    from wordcaps.models import WordcapsError
    from wordcaps.transcribe import FasterWhisper

    def fail(*args, **kwargs):
        raise OSError("403 Forbidden")

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=fail))
    with pytest.raises(WordcapsError, match="could not load model 'base'"):
        FasterWhisper("base")


def test_faster_whisper_joins_hyphenated_pieces(monkeypatch, silence):
    import sys
    import types

    from wordcaps.transcribe import FasterWhisper

    W = types.SimpleNamespace
    pieces = [(" how", 0.0, 0.2), (" word", 0.2, 0.4), ("-by", 0.4, 0.6),
              ("-word", 0.6, 0.8), (" captions", 0.8, 1.2)]

    class Model:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, *args, **kwargs):
            seg = W(words=[W(word=t, start=s, end=e) for t, s, e in pieces])
            return [seg], None

    monkeypatch.setitem(sys.modules, "faster_whisper", W(WhisperModel=Model))
    words = FasterWhisper("base").transcribe(silence, "en")
    assert [(w.text, w.start, w.end) for w in words] == [
        ("how", 0.0, 0.2), ("word-by-word", 0.2, 0.8), ("captions", 0.8, 1.2)]


@pytest.mark.parametrize("vocab, hotwords", [((), None), (["Ada", "Plasma"], "Ada, Plasma")])
def test_faster_whisper_gets_the_vocabulary(monkeypatch, silence, vocab, hotwords):
    import sys
    import types

    from wordcaps.transcribe import get_backend

    seen = {}

    class Model:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, audio, **kwargs):
            seen.update(kwargs, audio=audio)
            return [], None

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=Model))
    get_backend("faster-whisper", vocab=vocab).transcribe(silence, "en")
    assert seen["hotwords"] == hotwords
    # decoded samples: opening files is where new PyAV releases break it
    assert seen["audio"].dtype == "float32" and len(seen["audio"]) == 1600


def test_faster_whisper_resamples_other_rates(monkeypatch, tmp_path):
    import sys
    import types

    from wordcaps.transcribe import FasterWhisper

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    path = tmp_path / "48k.wav"
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(48000)
        f.writeframes(bytes(96000))  # one second
    seen = []

    class Model:
        def __init__(self, *args, **kwargs):
            pass

        def transcribe(self, audio, **kwargs):
            seen.append(len(audio))
            return [], None

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=Model))
    FasterWhisper("base").transcribe(path, "en")
    assert seen == [16000]


@pytest.mark.parametrize("help_text, carried", [("--prompt", False),
                                                ("--prompt --carry-initial-prompt", True)])
def test_whisper_cpp_gets_the_vocabulary(monkeypatch, tmp_path, help_text, carried):
    from wordcaps.transcribe import WhisperCpp

    model = tmp_path / "m.bin"
    model.touch()
    monkeypatch.setattr(WhisperCpp, "_help", lambda self: help_text)
    assert WhisperCpp(str(model), binary="w").prompt == []
    prompt = WhisperCpp(str(model), binary="w", vocab=["Ada", "Plasma"]).prompt
    assert prompt[:2] == ["--prompt", "Ada, Plasma"]
    assert ("--carry-initial-prompt" in prompt) == carried


def _segment(text, start, end, *dtw):
    return {"text": text, "offsets": {"from": start, "to": end},
            "tokens": [{"t_dtw": t} for t in dtw]}


def test_dtw_marks_where_a_token_ends():
    tokens = segment_tokens([
        _segment("", 0, 200, -1), _segment(" Then", 2720, 2920, 314),
        _segment(" take", 3640, 3700, 362), _segment(".", 3700, 3950, 390, -1)])
    assert tokens == [(0.0, 3.14, " Then"), (3.14, 3.62, " take"), (3.62, 3.9, ".")]


def test_tokens_with_the_same_dtw_share_the_time_by_length():
    tokens = segment_tokens([
        _segment(" is", 0, 0, 100), _segment(" a", 0, 0, 200), _segment(" cat", 0, 0, 200)])
    assert tokens == [(0.0, 1.0, " is"), (1.0, 1.25, " a"), (1.25, 2.0, " cat")]


def test_without_dtw_the_offsets_are_used():
    tokens = segment_tokens([_segment(" Hi", 200, 460, -1), _segment(" you", 500, 900)])
    assert tokens == [(0.2, 0.46, " Hi"), (0.5, 0.9, " you")]


def test_dtw_going_backwards_never_gives_negative_words():
    tokens = segment_tokens([_segment(" a", 0, 0, 100), _segment(" b", 0, 0, 80)])
    assert tokens == [(0.0, 1.0, " a"), (1.0, 1.0, " b")]


@pytest.mark.parametrize("file, preset", [
    ("ggml-base.bin", "base"), ("ggml-small.en.bin", "small.en"),
    ("ggml-large-v3.bin", "large.v3"), ("ggml-large-v3-turbo.bin", "large.v3.turbo"),
    ("ggml-base.en-q5_1.bin", "base.en"), ("ggml-large-v3-turbo-q8_0.bin", "large.v3.turbo"),
    ("my-finetune.bin", None)])
def test_dtw_preset_from_the_model_file(file, preset):
    assert dtw_preset(Path(file)) == preset


@pytest.mark.parametrize("name, help_text, options", [
    ("ggml-base.bin", "--dtw --no-flash-attn", ["-dtw", "base", "-nfa"]),
    ("ggml-base.bin", "--dtw", ["-dtw", "base"]),
    ("ggml-base.bin", "", []),
    ("custom.bin", "--dtw --no-flash-attn", [])])
def test_whisper_cpp_turns_dtw_on_when_it_can(monkeypatch, tmp_path, name, help_text, options):
    from wordcaps.transcribe import WhisperCpp

    model = tmp_path / name
    model.touch()
    monkeypatch.setattr(WhisperCpp, "_help", lambda self: help_text)
    assert WhisperCpp(str(model), binary="w").dtw == options


def test_whisper_cpp_retries_without_dtw(monkeypatch, tmp_path, silence):
    import json
    from types import SimpleNamespace

    from wordcaps.transcribe import WhisperCpp

    model = tmp_path / "ggml-base.bin"
    model.touch()
    tried = []

    def run(self, wav, language, base):
        tried.append((self.gpu, bool(self.dtw)))
        if self.dtw:
            return SimpleNamespace(returncode=3, stderr="bad preset")
        base.with_suffix(".json").write_text(
            json.dumps({"transcription": [_segment(" Hi", 200, 460, -1)]}), encoding="utf-8")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(WhisperCpp, "_help", lambda self: "--dtw --no-flash-attn")
    monkeypatch.setattr(WhisperCpp, "_run", run)
    words = WhisperCpp(str(model), binary="w").transcribe(silence, "en")
    assert tried == [(True, True), (False, True), (False, False)]
    assert [(w.text, w.start) for w in words] == [("Hi", 0.2)]


@pytest.mark.whisper
@pytest.mark.skipif(not os.environ.get("WORDCAPS_TEST_MODEL") or not shutil.which("say"),
                    reason="set WORDCAPS_TEST_MODEL to a ggml model (macOS only: uses `say`)")
def test_real_transcription(tmp_path):
    import subprocess

    from wordcaps.align import refine_words
    from wordcaps.transcribe import WhisperCpp, transcribe_media

    wav = tmp_path / "v.aiff"
    subprocess.run(["say", "-o", str(wav), "[[slnc 1500]] The quick brown fox."], check=True)
    backend = WhisperCpp(os.environ["WORDCAPS_TEST_MODEL"])
    words, analysis = transcribe_media(Path(wav), backend, language="en")
    words, _ = refine_words(words, analysis.blocks)
    assert "fox" in " ".join(w.text.lower() for w in words)
    # leading silence must not drag the first word early
    assert words[0].start >= analysis.blocks[0][0] - 0.1
