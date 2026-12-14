import os
import shutil
import wave
from pathlib import Path

import pytest

from wordcaps.transcribe import merge_tokens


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
