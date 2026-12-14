import pytest

from wordcaps.cues import clean_text, group_words, restore_words
from wordcaps.models import Cue, Source, Word


def w(text, s, e):
    return Word(text, s, e)


def test_clean_text_keeps_inner_punctuation():
    assert clean_text("l'acqua,", uppercase=True, strip_punctuation=True) == "L'ACQUA"
    assert clean_text("3-4", uppercase=True, strip_punctuation=True) == "3-4"
    assert clean_text("«Ciao!»", uppercase=False, strip_punctuation=True) == "Ciao"
    assert clean_text("Hi,", uppercase=False, strip_punctuation=False) == "Hi,"
    assert clean_text("...", uppercase=True, strip_punctuation=True) == ""


def test_max_words():
    words = [w(str(i), i * 0.3, i * 0.3 + 0.25) for i in range(7)]
    cues = group_words(words, max_words=3, max_chars=99)
    assert [len(c.words) for c in cues] == [3, 3, 1]


def test_max_chars():
    words = [w("aaaaaa", 0, 0.2), w("bbbbbb", 0.2, 0.4), w("cccccc", 0.4, 0.6)]
    cues = group_words(words, max_words=9, max_chars=13)
    assert [c.text for c in cues] == ["AAAAAA BBBBBB", "CCCCCC"]


def test_pause_starts_new_cue():
    cues = group_words([w("a", 0, 0.2), w("b", 1.0, 1.2)], max_pause=0.35)
    assert len(cues) == 2


def test_sentence_end_starts_new_cue():
    cues = group_words([w("Ciao.", 0, 0.2), w("Oggi", 0.2, 0.4)])
    assert [c.text for c in cues] == ["CIAO", "OGGI"]


def test_comma_breaks_only_after_two_words():
    cues = group_words([w("Hi,", 0, 0.2), w("everyone,", 0.2, 0.5), w("today", 0.5, 0.7)])
    assert [c.text for c in cues] == ["HI EVERYONE", "TODAY"]


def test_words_become_contiguous_inside_cue():
    cues = group_words([w("a", 0, 0.2), w("b", 0.3, 0.5)])
    assert cues[0].words[0].end == 0.3


def test_small_gaps_between_cues_are_filled():
    words = [w("a", 0, 0.2), w("b", 0.2, 0.4), w("c", 0.4, 0.6), w("d", 0.75, 0.9)]
    cues = group_words(words, max_words=3, gap_fill=0.3)
    assert cues[0].end == cues[1].start == 0.75


def test_empty_words_are_skipped():
    cues = group_words([w("...", 0, 0.1), w("ok", 0.1, 0.3)])
    assert [c.text for c in cues] == ["OK"]


REEL = {"uppercase": True, "strip_punctuation": True}


def reel(*words):
    return group_words(list(words), **REEL), Source(list(words), REEL)


def test_restore_undoes_the_styling():
    words = [w("Hi,", 0, 0.2), w("...", 0.2, 0.25), w("we're", 0.3, 0.5), w("NASA.", 0.5, 0.9),
             w("Bye!", 1.0, 1.3)]
    cues, source = reel(*words)
    assert "..." not in " ".join(c.text for c in cues)
    assert restore_words(cues, source) == words


@pytest.mark.parametrize("heard, typed, expected", [
    ("Plasmo,", "PLASMA", "Plasma,"),
    ("world", "WORD", "word"),
    ("NASSA.", "NASA", "NASA."),
    ("iphone", "iPhone", "iPhone"),
    ("wow.", "WOW!", "wow!"),
])
def test_restore_gives_retyped_words_their_case_back(heard, typed, expected):
    cues, source = reel(w(heard, 0, 0.4))
    cues[0].words[0].text = typed
    assert restore_words(cues, source) == [w(expected, 0, 0.4)]


def test_restore_gives_a_split_word_its_case_and_punctuation_back():
    cues, source = reel(w("(Twothree),", 0, 0.8), w("end", 0.8, 1.0))
    cues[0].words[:1] = [w("TWO", 0, 0.4), w("THREE", 0.4, 0.8)]
    assert [x.text for x in restore_words(cues, source)] == ["(Two", "three),", "end"]


def test_restore_keeps_split_pieces_typed_in_their_own_case():
    plain = {"uppercase": False, "strip_punctuation": False}
    source = Source([w("Twothree,", 0, 0.8)], plain)
    cues = [Cue([w("two", 0, 0.4), w("three", 0.4, 0.8)])]
    assert [x.text for x in restore_words(cues, source)] == ["two", "three"]


def test_restore_follows_swapped_words():
    cues, source = reel(w("Go.", 0, 0.3), w("home", 1.0, 1.3))
    cues[0].words[0].text, cues[1].words[0].text = "HOME", "GO"
    assert [x.text for x in restore_words(cues, source)] == ["home", "Go."]


def test_restore_keeps_added_words_as_typed():
    cues, source = reel(w("Hi", 0, 0.2))
    cues[0].words.append(w("NASA", 0.2, 0.4))
    assert restore_words(cues, source) == [w("Hi", 0, 0.2), w("NASA", 0.2, 0.4)]


def test_restore_keeps_an_end_moved_up_to_the_next_caption():
    cues, source = reel(w("Go.", 0, 0.3), w("Home.", 1.0, 1.2))
    cues[0].words[0].end = 1.0
    assert restore_words(cues, source) == [w("Go.", 0, 1.0), w("Home.", 1.0, 1.2)]


def test_restore_keeps_the_order_of_lookalikes_after_a_shift():
    # both are shown as MASSE, and the first one lands where the second was
    cues, source = reel(w("Ma\u00dfe", 0, 0.3), w("Masse.", 0.5, 0.8))
    for word in (word for c in cues for word in c.words):
        word.start, word.end = word.start + 0.5, word.end + 0.5
    assert [x.text for x in restore_words(cues, source)] == ["Ma\u00dfe", "Masse."]


def test_restore_respects_deleted_split_and_retimed_words():
    cues, source = reel(w("One", 0, 0.2), w("twothree", 0.2, 0.8), w("Four.", 0.8, 1.0))
    cues = [Cue([w("TWO", 0.2, 0.5), w("THREE", 0.5, 0.8)]), Cue([w("FOUR", 0.9, 1.4)])]
    assert restore_words(cues, source) == [
        w("two", 0.2, 0.5), w("three", 0.5, 0.8), w("Four.", 0.9, 1.4)]


def test_restore_survives_shifting_every_caption():
    words = [w(t, i * 0.5, i * 0.5 + 0.5) for i, t in enumerate(["The", "quick,", "brown", "Fox."])]
    cues, source = reel(*words)
    for word in (word for c in cues for word in c.words):
        word.start, word.end = word.start + 0.5, word.end + 0.5
    assert [x.text for x in restore_words(cues, source)] == ["The", "quick,", "brown", "Fox."]
