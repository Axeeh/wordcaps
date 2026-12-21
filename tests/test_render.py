import numpy as np
import pytest
from PIL import Image

from wordcaps.fonts import find_emoji_font
from wordcaps.models import Cue, Title, Word
from wordcaps.render import OverlayRenderer, break_lines, parse_title
from wordcaps.style import load_style
from wordcaps.text import split_runs

W, H = 540, 960


def cues():
    return [Cue([Word("HELLO", 1.0, 1.4), Word("THERE", 1.4, 2.0)]),
            Cue([Word("WOW", 2.0, 2.5)])]


def pixels(img):
    return np.asarray(img)


def test_break_lines():
    assert break_lines([10, 10, 10], 2, 100) == [[0, 1, 2]]
    # ties go to the shorter top line (pyramid shape)
    assert break_lines([40, 40, 40], 2, 90) == [[0], [1, 2]]
    assert break_lines([60, 10, 70], 2, 90) == [[0, 1], [2]]
    assert break_lines([50, 50, 50, 50], 2, 60) == [[0], [1], [2], [3]]
    assert break_lines([10, 10, 10], 2, 5, forced=[0, 2]) == [[0, 1], [2]]


def test_transparent_outside_cues():
    r = OverlayRenderer(cues(), load_style("reel"), W, H, 30)
    assert pixels(r.frame_image(0.5))[..., 3].max() == 0
    assert r.frame_bytes(0.5) == bytes(W * H * 4)
    assert pixels(r.frame_image(3.0))[..., 3].max() == 0


def test_active_word_uses_highlight_color():
    style = load_style("reel", {"fade_in": 0, "shadow": False})
    r = OverlayRenderer(cues(), style, W, H, 30)
    px = pixels(r.frame_image(1.2)).reshape(-1, 4)
    rgb = {tuple(p[:3]) for p in px if p[3] == 255}
    assert style.highlight in rgb and style.color in rgb


def test_caption_sits_around_baseline():
    style = load_style("reel", {"fade_in": 0})
    r = OverlayRenderer(cues(), style, W, H, 30)
    rows = np.flatnonzero(pixels(r.frame_image(1.2))[..., 3].max(axis=1))
    baseline = style.baseline * H
    assert rows.min() > baseline - 2 * r.size
    assert rows.max() < baseline + r.size


def test_fade_in():
    style = load_style("reel", {"fade_in": 0.2})
    r = OverlayRenderer(cues(), style, W, H, 30)
    early = pixels(r.frame_image(1.05))[..., 3].max()
    late = pixels(r.frame_image(1.3))[..., 3].max()
    assert 0 < early < late == 255


def test_identical_states_reuse_cached_frame():
    style = load_style("reel", {"fade_in": 0})
    r = OverlayRenderer(cues(), style, W, H, 30)
    assert r.frame_bytes(1.1) is r.frame_bytes(1.2)
    assert r.frame_bytes(1.2) is not r.frame_bytes(1.5)  # highlight moved


@pytest.mark.parametrize("preset", ["box", "pop", "ocean", "minimal", "landscape"])
def test_every_preset_renders(preset):
    style = load_style(preset, {"emphasis": ["WOW"]})
    r = OverlayRenderer(cues(), style, W, H, 30)
    for t in (1.1, 1.5, 2.1, 2.4):
        assert pixels(r.frame_image(t))[..., 3].max() > 0


def test_emphasis_word_grows_then_settles():
    style = load_style("reel", {"emphasis": ["wow"], "fade_in": 0})
    r = OverlayRenderer(cues(), style, W, H, 30)
    scale_at = [r._state(t)[2][0].scale for t in (2.0, 2.2, 2.45)]
    assert scale_at[0] == 100 and max(scale_at) > 125 >= scale_at[-1] - 1
    assert r._state(2.3)[2][0].boxed


def test_long_cue_wraps_inside_max_width():
    texts = ["A", "VERY", "LONG", "CAPTION", "LINE"]
    words = [Word(t, i * 0.3, i * 0.3 + 0.3) for i, t in enumerate(texts)]
    style = load_style("reel", {"fade_in": 0, "max_width": 0.6})
    r = OverlayRenderer([Cue(words)], style, W, H, 30)
    assert len(r.layouts[0]) >= 2
    cols = np.flatnonzero(pixels(r.frame_image(0.1))[..., 3].max(axis=0))
    assert cols.min() > 0 and cols.max() < W - 1


def test_fill_moves_through_the_word_and_stays():
    style = load_style("karaoke", {"enter": "none"})
    r = OverlayRenderer(cues(), style, W, H, 30)
    assert [w.fill for w in r._state(1.3)[2]] == [76, 0]
    assert [w.fill for w in r._state(1.95)[2]] == [100, 92]

    def orange(t):
        return int((pixels(r.frame_image(t))[..., :3] == style.highlight).all(axis=-1).sum())
    assert 0 < orange(1.1) < orange(1.3) < orange(1.9)


def test_rise_comes_from_below():
    r = OverlayRenderer(cues(), load_style("reel", {"enter": "rise", "fade_in": 0.2}), W, H, 30)
    bottom = [np.flatnonzero(pixels(r.frame_image(t))[..., 3].max(axis=1)).max()
              for t in (1.02, 1.1, 1.5)]
    assert bottom[0] > bottom[1] > bottom[2]


def test_glow_spreads_around_the_spoken_word():
    def ink(glow):
        style = load_style("neon", {"glow": glow, "shadow": False, "enter": "none"})
        r = OverlayRenderer(cues(), style, W, H, 30)
        return int((pixels(r.frame_image(1.2))[..., 3] > 0).sum())
    assert ink(0.4) > ink(0) * 1.3


def test_speakers_have_their_own_highlight():
    style = load_style("reel", {"enter": "none", "shadow": False})
    words = [Word("HELLO", 1.0, 2.0, speaker=2)]
    px = pixels(OverlayRenderer([Cue(words)], style, W, H, 30).frame_image(1.2))
    colors = {tuple(p[:3]) for p in px.reshape(-1, 4) if p[3] == 255}
    assert style.speaker_colors[0] in colors and style.highlight not in colors
    assert style.highlight_for(5) == style.speaker_colors[0]  # they take turns


def test_one_word_can_be_emphasized():
    two = [Cue([Word("WOW", 1.0, 1.4, emphasis=True), Word("WOW", 1.4, 2.0)])]
    r = OverlayRenderer(two, load_style("reel"), W, H, 30)
    assert [w.boxed for w in r._state(1.8)[2]] == [True, False]


def test_parse_title():
    assert parse_title("STOP *DOING* THIS") == [
        [[("STOP", False)], [("DOING", True)], [("THIS", False)]]]
    assert parse_title("*A B*, 5*3") == [
        [[("A", True)], [("B", True), (",", False)], [("5*3", False)]]]
    assert parse_title("one\n\ntwo") == [[[("one", False)]], [[("two", False)]]]
    assert parse_title("  ") == []


def test_title_is_there_from_the_first_frame_and_fits():
    title = Title("A VERY LONG TITLE WITH AN UNREASONABLYLONGWORDINSIDEOFIT *RIGHT* HERE", 0, 1)
    r = OverlayRenderer(cues(), load_style("reel"), W, H, 30, title)
    first = pixels(r.frame_image(0))[..., 3]
    assert first.max() == 255
    cols = np.flatnonzero(first.max(axis=0))
    assert cols.min() > 0 and cols.max() < W - 1
    assert pixels(r.frame_image(0.97))[..., 3].max() < 255  # leaving
    assert r._key(1.5)[1] is None


def test_strips_match_the_frames():
    r = OverlayRenderer(cues(), load_style("box"), W, H, 30)
    for t, layer, top in r.strips(0):
        frame = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        frame.paste(layer, (0, top))
        assert frame.tobytes() == r.frame_image(t).tobytes()


@pytest.mark.skipif(not find_emoji_font(), reason="no color emoji font")
def test_emoji_are_drawn_in_color():
    style = load_style("minimal", {"enter": "none", "shadow": False})
    r = OverlayRenderer([Cue([Word("\U0001F525", 1.0, 2.0)])], style, W, H, 30)
    px = pixels(r.frame_image(1.5))
    solid = px[px[..., 3] == 255][:, :3].astype(int)
    assert len(solid) and (solid.max(axis=1) - solid.min(axis=1)).max() > 80


def test_split_runs():
    assert split_runs("HOT \U0001F525!") == [("HOT ", False), ("\U0001F525", True), ("!", False)]
    family = "\U0001F469\u200D\U0001F373"
    assert split_runs(family + "\U0001F1EE\U0001F1F9") == [
        (family, True), ("\U0001F1EE\U0001F1F9", True)]
    assert split_runs("5 * 3 #1") == [("5 * 3 #1", False)]


def test_boxed_text_is_not_blotted_by_an_outline_of_its_color():
    def dark(**style):
        st = load_style("reel", {"emphasis": ["WOW"], "enter": "none", "shadow": False, **style})
        px = pixels(OverlayRenderer(cues(), st, W, H, 30).frame_image(2.45))
        return int((px[..., :3].max(axis=-1)[px[..., 3] == 255] < 40).sum())
    # black on black must not cover more than the same word with a white fill inside it
    assert dark() < dark(box_text_color="#FFFFFF") * 1.3


def test_strips_do_not_miss_a_very_short_caption():
    r = OverlayRenderer([Cue([Word("A", 0.016, 0.031)])], load_style("reel"), W, H, 60)
    assert r._state(1 / 60) is not None and list(r.strips(0))
