import importlib.util
from pathlib import Path

import pytest

from wordcaps.models import Word

spec = importlib.util.spec_from_file_location(
    "bench_timing", Path(__file__).parents[1] / "bench" / "timing.py")
timing = importlib.util.module_from_spec(spec)
spec.loader.exec_module(timing)


def test_misheard_words_do_not_shift_the_others():
    reference = [Word("Turn", 0, 0), Word("it", 1, 1), Word("off", 2, 2)]
    heard = [Word("turn", 0.1, 0.5), Word("eat", 1.1, 1.5), Word("off.", 2.1, 2.5)]
    pairs = timing.match_words(reference, heard)
    assert [(r.text, h.start) for r, h in pairs] == [("Turn", 0.1), ("off", 2.1)]


def test_summary_counts_early_and_late_words_as_errors():
    s = timing.summarize([-0.5, 0.0, 0.1, 0.3], total=5)
    assert (s["matched"], s["words"], s["median_ms"]) == (4, 5, 200)
    assert (s["over_200ms_pct"], s["over_400ms_pct"]) == (50.0, 25.0)


def test_summary_without_matches():
    assert timing.summarize([], total=3) == {"words": 3, "matched": 0}


def test_no_clips_is_a_usage_error(tmp_path):
    with pytest.raises(SystemExit):
        timing.main([str(tmp_path)])
