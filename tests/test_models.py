import json

import pytest

from wordcaps.models import (
    Cue,
    Document,
    Source,
    Title,
    Word,
    WordcapsError,
    document_to_dict,
    load_captions,
    load_document,
    load_source,
    save_captions,
)


def test_roundtrip(tmp_path):
    cues = [Cue([Word("CIAO", 0.2, 0.55), Word("RAGAZZI", 0.55, 0.99)]),
            Cue([Word("NUOTO", 3.36, 3.76), Word("CONTROCORRENTE", 3.76, 4.5)], lines=[0, 1])]
    path = tmp_path / "c.json"
    save_captions(path, cues, "it")
    loaded, loose, lang = load_captions(path)
    assert lang == "it" and loose == []
    assert [c.text for c in loaded] == ["CIAO RAGAZZI", "NUOTO CONTROCORRENTE"]
    assert loaded[1].lines == [0, 1]
    # one cue per line keeps diffs and hand edits readable
    assert len(path.read_text().splitlines()) == 8


def test_accepts_word_objects_and_loose_words(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"words": [{"text": "hi", "start": 0, "end": 0.3}]}))
    cues, loose, _ = load_captions(path)
    assert cues == [] and loose[0].text == "hi"


@pytest.mark.parametrize("payload, message", [
    ({"cues": [{"words": [["a", 1, 0.5]]}]}, "ends before"),
    ({"cues": [{"words": [["a", 0, 1]], "lines": [1]}]}, "invalid lines"),
    ({"cues": [{"words": [["a", 0]]}]}, "must be"),
    ({}, "no cues"),
])
def test_rejects_bad_files(tmp_path, payload, message):
    path = tmp_path / "c.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(WordcapsError, match=message):
        load_captions(path)


def test_missing_file():
    with pytest.raises(WordcapsError, match="not found"):
        load_captions("/nope/c.json")


def test_source_roundtrip(tmp_path):
    path = tmp_path / "c.json"
    words = [Word(f"w{i},", i, i + 0.5) for i in range(20)]
    source = Source(words, {"uppercase": True, "max_words": 3})
    save_captions(path, [Cue([Word("W0", 0, 0.5)])], "en", source)
    assert load_source(path) == source
    cues, loose, lang = load_captions(path)
    assert len(cues) == 1 and loose == [] and lang == "en"


def test_files_without_source(tmp_path):
    path = tmp_path / "c.json"
    save_captions(path, [Cue([Word("W0", 0, 0.5)])])
    assert load_source(path) is None


def test_document_round_trip(tmp_path):
    doc = Document(
        [Cue([Word("A", 0, 1), Word("B", 1, 2, emphasis=True)]), Cue([Word("C", 2, 3, speaker=3)])],
        language="en", source=Source([Word("a", 0, 1)], {"max_words": 3}),
        title=Title("WAIT \U0001F525", 0.5, 2), style={"extends": "box"})
    p = tmp_path / "c.json"
    save_captions(p, doc.cues, doc.language, doc.source, title=doc.title, style=doc.style)
    back = load_document(p)
    back.source = load_source(p)
    assert back == doc
    assert json.loads(p.read_text(encoding="utf-8")) == {
        **document_to_dict(doc)}


@pytest.mark.parametrize("bad", [
    {"title": "x"}, {"title": {"text": "x", "start": 3, "end": 1}}, {"style": "box"},
    {"cues": [{"words": [["A", 0, 1]], "emphasis": [1]}]},
    {"cues": [{"words": [["A", 0, 1]], "speaker": 0}]},
    {"cues": [{"words": [["A", 0, float("nan")]]}]},
])
def test_bad_extras_are_explained(tmp_path, bad):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"cues": [{"words": [["A", 0, 1]]}], **bad}))
    with pytest.raises(WordcapsError, match="c.json"):
        load_document(p)
