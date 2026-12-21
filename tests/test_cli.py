import json
import os
import subprocess
import sys

import pytest

from wordcaps.cli import _group, build_parser, main
from wordcaps.models import Source, Word, load_captions, load_source, save_captions
from wordcaps.style import load_style


def test_export_srt_to_stdout(tmp_path, capsys):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"words": [["Hello,", 0, 0.4], ["world.", 0.4, 0.9]]}))
    assert main(["export", str(p)]) == 0
    assert "HELLO WORLD" in capsys.readouterr().out


def test_export_infers_format_from_extension(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"cues": [{"words": [["hi", 0, 1]]}]}))
    out = tmp_path / "c.vtt"
    assert main(["export", str(p), "-o", str(out)]) == 0
    assert out.read_text().startswith("WEBVTT")


def test_set_parses_toml_values():
    from wordcaps.cli import _parse_set
    assert _parse_set(["max_words=5", "uppercase=false", "highlight=#FF0000",
                       'emphasis=["WOW"]']) == {
        "max_words": 5, "uppercase": False, "highlight": "#FF0000", "emphasis": ["WOW"]}


def test_errors_are_reported_without_traceback(capsys):
    assert main(["export", "/nope.json"]) == 2
    assert "not found" in capsys.readouterr().err


def test_styles_listing(capsys):
    assert main(["styles"]) == 0
    assert "reel" in capsys.readouterr().out
    assert main(["styles", "--show", "box"]) == 0
    assert 'highlight_mode = "box"' in capsys.readouterr().out


def test_every_command_has_help():
    parser = build_parser()
    sub = next(a for a in parser._actions if a.dest == "command")
    assert set(sub.choices) == {"burn", "transcribe", "restyle", "preview", "export", "verify",
                                "sheet", "styles", "models", "doctor", "edit", "trim"}


HEARD = [Word("Hi,", 0.2, 0.5), Word("everyone.", 0.6, 1.0), Word("Today", 1.1, 1.4),
         Word("we", 1.4, 1.5), Word("talk", 1.5, 1.8), Word("about", 1.8, 2.0),
         Word("Plasmo,", 2.0, 2.5), Word("again.", 2.5, 3.0)]


def _reel_file(path):
    style = load_style("reel")
    save_captions(path, _group(HEARD, style), "en", Source(HEARD, style.grouping()))
    return path


def test_restyle_gives_the_captions_the_new_style_would_have_made(tmp_path, capsys):
    src = _reel_file(tmp_path / "talk.json")
    assert main(["restyle", str(src), "--style", "landscape"]) == 0
    cues, _, lang = load_captions(tmp_path / "talk.landscape.json")
    assert cues == _group(HEARD, load_style("landscape"))
    assert cues[1].text == "Today we talk about Plasmo," and lang == "en"
    # and back again, with nothing lost on the way
    back = tmp_path / "back.json"
    assert main(["restyle", str(tmp_path / "talk.landscape.json"), "-o", str(back)]) == 0
    assert back.read_text(encoding="utf-8") == src.read_text(encoding="utf-8")


def test_restyle_keeps_fixed_typos(tmp_path):
    src = _reel_file(tmp_path / "talk.json")
    src.write_text(src.read_text(encoding="utf-8").replace("PLASMO", "PLASMA"), encoding="utf-8")
    assert main(["restyle", str(src), "--style", "landscape"]) == 0
    cues, _, _ = load_captions(tmp_path / "talk.landscape.json")
    assert cues[1].text == "Today we talk about Plasma,"


def test_restyle_without_original_text(tmp_path, capsys):
    src = tmp_path / "old.json"
    save_captions(src, _group(HEARD, load_style("reel")))
    assert main(["restyle", str(src), "--style", "landscape"]) == 0
    assert "does not hold the original text" in capsys.readouterr().err
    cues, _, _ = load_captions(tmp_path / "old.landscape.json")
    assert cues[0].text.startswith("HI EVERYONE TODAY")


def test_restyle_never_overwrites_its_input(tmp_path, capsys):
    src = _reel_file(tmp_path / "talk.json")
    assert main(["restyle", str(src), "-o", str(src)]) == 2
    assert "overwrite" in capsys.readouterr().err


def test_using_captions_with_another_style_points_to_restyle(tmp_path, capsys):
    src = _reel_file(tmp_path / "talk.json")
    assert main(["export", str(src)]) == 0
    assert "restyle" not in capsys.readouterr().err
    assert main(["export", str(src), "--style", "landscape"]) == 0
    captured = capsys.readouterr()
    assert "wordcaps restyle" in captured.err and "HI EVERYONE" in captured.out


def test_vocab_is_split_on_commas():
    args = build_parser().parse_args(["transcribe", "v.mp4", "--vocab", " Ada  Lovelace, ,Plasma"])
    assert args.vocab == ["Ada Lovelace", "Plasma"]


def test_export_to_a_pipe_is_utf8(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"words": [["\u65e5\u672c", 0, 1]]}))
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    res = subprocess.run([sys.executable, "-m", "wordcaps", "export", str(p)],
                         capture_output=True, env=env)
    assert res.returncode == 0, res.stderr
    assert "\u65e5\u672c" in res.stdout.decode("utf-8")


def test_restyle_refuses_to_write_an_empty_file(tmp_path, capsys):
    src = tmp_path / "dots.json"
    src.write_text(json.dumps({"words": [["...", 0, 0.3]]}))
    assert main(["restyle", str(src), "--style", "reel"]) == 2
    assert "nothing left to show" in capsys.readouterr().err
    assert not (tmp_path / "dots.reel.json").exists()


@pytest.mark.parametrize("source", [None, "x", {"words": None}, {"options": {}, "words": [1]},
                                    {"options": {"max_words": "a"}, "words": []}])
def test_a_broken_source_only_stops_restyle(tmp_path, capsys, source):
    src = tmp_path / "c.json"
    src.write_text(json.dumps({"cues": [{"words": [["Hello", 0, 1]]}], "source": source}))
    assert main(["export", str(src)]) == 0
    assert "Hello" in capsys.readouterr().out
    assert main(["restyle", str(src)]) == (0 if source is None else 2)


def test_restyle_chain_with_very_precise_times(tmp_path):
    src = tmp_path / "c.json"
    src.write_text(json.dumps({"words": [["Go.", 0, 0.10001], ["Home.", 0.4, 0.7]]}))
    reel, wide = tmp_path / "reel.json", tmp_path / "wide.json"
    assert main(["restyle", str(src), "-o", str(reel)]) == 0
    assert main(["restyle", str(reel), "--style", "landscape", "-o", str(wide)]) == 0
    assert load_source(wide).words == [Word("Go.", 0, 0.1), Word("Home.", 0.4, 0.7)]


def _captions(path, **extra):
    path.write_text(json.dumps({"cues": [{"words": [["HI", 0.5, 0.8], ["THERE", 0.8, 1.2]]}],
                                **extra}), encoding="utf-8")
    return path


def test_the_style_saved_in_the_captions_file_is_used(tmp_path, capsys):
    p = _captions(tmp_path / "c.json", style={"extends": "box", "highlight": "#112233"})
    assert main(["export", str(p), "-f", "ass"]) == 0
    assert "&H332211&" in capsys.readouterr().out
    # --set goes on top, --style replaces it
    assert main(["export", str(p), "-f", "ass", "--set", "highlight=#445566"]) == 0
    assert "&H665544&" in capsys.readouterr().out
    assert main(["export", str(p), "-f", "ass", "--style", "reel"]) == 0
    assert "&H00DDFF&" in capsys.readouterr().out


def test_restyle_remembers_the_style_and_keeps_title_emphasis_and_speaker(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({
        "title": {"text": "WAIT", "start": 0, "end": 2},
        "cues": [{"words": [["HI", 0, 0.4], ["YOU", 0.4, 0.8]], "emphasis": [1]},
                 {"words": [["HELLO", 0.8, 1.2]], "speaker": 2}]}))
    out = tmp_path / "o.json"
    assert main(["restyle", str(p), "--style", "landscape", "-o", str(out)]) == 0
    data = json.loads(out.read_text())
    assert data["style"] == {"extends": "landscape"}
    assert data["title"]["text"] == "WAIT"
    assert [c.get("speaker", 1) for c in data["cues"]] == [1, 2]
    assert data["cues"][0]["emphasis"] == [1]


def test_burn_with_a_title(make_video, tmp_path):
    video = make_video(duration=1.5, bursts=((0.5, 1.2),))
    p = _captions(tmp_path / "c.json")
    out = tmp_path / "o.mp4"
    assert main(["burn", str(video), "--captions", str(p), "--title", "WAIT *HERE*",
                 "--title-time", "0.4", "-o", str(out), "--preset", "ultrafast"]) == 0
    from wordcaps.video import grab_frame
    top = (0, 30, 180, 90)
    with_title = grab_frame(out, 0.1).crop(top)
    plain = grab_frame(video, 0.1).crop(top)
    assert max(abs(a - b) for a, b in zip(with_title.tobytes(), plain.tobytes(),
                                          strict=True)) > 100


def test_trim_moves_the_captions_along(make_video, tmp_path):
    from wordcaps.video import probe
    video = make_video(duration=4.0, bursts=((0.5, 1.2), (2.8, 3.5)))
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"cues": [{"words": [["HI", 0.5, 1.2]]},
                                      {"words": [["AGAIN", 2.8, 3.5]]}]}))
    out = tmp_path / "short.mp4"
    assert main(["trim", str(video), "--captions", str(p), "-o", str(out),
                 "--preset", "ultrafast"]) == 0
    assert probe(out).duration < 2.3
    # the independent check: the speech left in the new video is under the captions
    assert main(["verify", str(out), str(tmp_path / "short.json")]) == 0


def test_trim_never_overwrites_its_input(make_video, capsys):
    video = make_video(duration=1.0, bursts=((0.2, 0.8),))
    assert main(["trim", str(video), "-o", str(video)]) == 2
    assert "overwrite" in capsys.readouterr().err


def test_srt_does_not_need_the_saved_style(tmp_path, capsys):
    p = _captions(tmp_path / "c.json", style={"extends": "gone.toml"})
    assert main(["export", str(p)]) == 0
    assert "HI THERE" in capsys.readouterr().out
    assert main(["export", str(p), "-f", "ass"]) == 2
    assert "gone.toml" in capsys.readouterr().err
    p.write_text(json.dumps({"style": {"extends": "gone.toml"}, "words": [["Hi", 0, 1]]}))
    assert main(["export", str(p), "-f", "vtt"]) == 0
    assert "HI" in capsys.readouterr().out
