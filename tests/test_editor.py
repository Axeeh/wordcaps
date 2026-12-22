import http.client
import json
import threading
import time

import pytest

from wordcaps.editor import Conflict, EditorServer, Session
from wordcaps.models import WordcapsError, load_document, load_source

DOC = {"wordcaps": 1, "cues": [{"words": [["HI", 0.5, 0.8], ["THERE", 0.8, 1.2]]},
                               {"words": [["BYE", 1.8, 2.6]]}]}


@pytest.fixture
def session(make_video, tmp_path):
    captions = tmp_path / "c.json"
    captions.write_text(json.dumps(DOC))
    s = Session(make_video(), captions)
    yield s
    s.close()


@pytest.fixture
def ask(session):
    with EditorServer(session) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def _ask(method, path, body=None, headers=None):
            c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=20)
            sent = {"X-Wordcaps": "1"} if headers is None else headers
            c.request(method, path, None if body is None else json.dumps(body), sent)
            r = c.getresponse()
            data = r.read()
            c.close()
            return r, data

        yield _ask
        server.shutdown()


def test_page_and_state(ask):
    r, body = ask("GET", "/")
    assert r.status == 200 and b"<!doctype html>" in body
    assert "default-src 'self'" in r.headers["Content-Security-Policy"]
    for path in ("/app.js", "/app.css"):
        assert ask("GET", path)[0].status == 200
    state = json.loads(ask("GET", "/api/state")[1])
    assert state["doc"]["cues"] == DOC["cues"]
    assert state["video"]["width"] == 180 and state["envelope"]["db"]
    assert "karaoke" in [p["name"] for p in state["presets"]]
    assert ask("GET", "/../models.py")[0].status == 404


def test_other_sites_are_refused(ask):
    assert ask("GET", "/api/state", headers={"Host": "evil.example"})[0].status == 403
    assert ask("POST", "/api/save", {"doc": DOC}, headers={})[0].status == 403
    assert ask("POST", "/api/save", {"doc": DOC},
               headers={"X-Wordcaps": "1", "Origin": "https://evil.example"})[0].status == 403
    assert ask("POST", "/api/save",
               headers={"Content-Length": "9" * 5000})[0].status == 403


def test_video_ranges(ask, session):
    data = session.video.read_bytes()
    r, body = ask("GET", "/video", headers={"Range": "bytes=10-19"})
    assert r.status == 206 and body == data[10:20]
    assert r.headers["Content-Range"] == f"bytes 10-19/{len(data)}"
    assert ask("GET", "/video", headers={"Range": "bytes=-5"})[1] == data[-5:]
    assert ask("GET", "/video", headers={"Range": f"bytes={len(data)}-"})[0].status == 416
    assert ask("GET", "/video")[1] == data


def test_bad_documents_get_a_message(ask):
    for doc in (None, [], {"cues": 3}, {"cues": [{"words": [["A", 2, 1]]}]},
                {"cues": [], "style": {"extends": "nope"}},
                {"cues": [], "style": {"size": "big"}}):
        r, body = ask("POST", "/api/doc", {"doc": doc})
        assert r.status == 400 and json.loads(body)["error"]


def test_strips_are_what_gets_burned_in(session):
    rev = session.update({**DOC, "title": {"text": "WAIT", "start": 0, "end": 1}})["rev"]
    strips = session.strips(rev, "0")
    assert strips[0]["t"] == pytest.approx(0.5)
    assert len(strips) >= 3 and 0 < strips[0]["top"] < 1
    assert session.strips(rev, "title")
    with pytest.raises(Conflict):
        session.strips(rev - 1, "0")
    for which in ("9", "-1", "x"):
        with pytest.raises(WordcapsError):
            session.strips(rev, which)


def test_uncovered_speech_is_reported(session):
    assert session.update(DOC)["uncovered"] == []
    assert session.update({"cues": DOC["cues"][:1]})["uncovered"]


def test_restyle_and_save(session):
    style = {"extends": "landscape", "max_words": 2}
    doc = session.restyle(DOC, style)["doc"]
    assert doc["style"] == style and doc["source"]["options"]["max_words"] == 2
    session.save(doc)
    saved = load_document(session.captions)
    assert saved.style == style and load_source(session.captions).options["max_words"] == 2
    with pytest.raises(WordcapsError, match="no captions left"):
        session.save({"cues": []})
    assert load_document(session.captions).cues  # the file is still there


def _wait(session):
    for _ in range(300):
        if session.export_state["state"] != "running":
            return session.export_state
        time.sleep(0.05)
    raise AssertionError("the export never ended")


def test_export(session):
    session.start_export(DOC)
    assert _wait(session)["state"] == "done", session.export_state
    assert session.output.is_file()
    assert not list(session.output.parent.glob(".wordcaps-*"))


def test_cancelled_export_keeps_the_previous_file(session, monkeypatch):
    import wordcaps.editor as editor
    session.output.write_bytes(b"previous")

    def slow_burn(src, part, *args, progress, **kwargs):
        part.write_bytes(b"half")
        while True:
            progress(0.5)
            time.sleep(0.01)

    monkeypatch.setattr(editor, "burn", slow_burn)
    session.start_export(DOC)
    with pytest.raises(WordcapsError, match="already running"):
        session.start_export(DOC)
    session.cancel_export()
    assert _wait(session)["state"] == "cancelled"
    assert session.output.read_bytes() == b"previous"
    session._export_thread.join()
    assert not list(session.output.parent.glob(".wordcaps-*"))


def test_loose_words_are_grouped(make_video, tmp_path):
    p = tmp_path / "w.json"
    p.write_text(json.dumps({"words": [["Hi", 0.5, 0.8], ["there.", 0.8, 1.2]]}))
    s = Session(make_video(), p)
    assert s.data["cues"][0]["words"][1][0] == "THERE"
    s.close()


def test_proxy_is_playable(session):
    from wordcaps.video import probe
    assert probe(session.proxy()).height == 320


def test_export_never_touches_the_input(make_video, tmp_path):
    # the input has the very name a naive temporary file would get
    video = make_video().rename(tmp_path / "clip.part.mp4")
    before = video.read_bytes()
    captions = tmp_path / "c.json"
    captions.write_text(json.dumps(DOC))
    s = Session(video, captions, tmp_path / "clip.mp4")
    s.start_export(DOC)
    assert _wait(s)["state"] == "done"
    s.close()
    assert video.read_bytes() == before and (tmp_path / "clip.mp4").is_file()


def test_cancel_after_the_last_frame_keeps_the_previous_file(session, monkeypatch):
    import wordcaps.editor as editor
    session.output.write_bytes(b"previous")

    def burn_then_cancel(src, part, *args, **kwargs):
        part.write_bytes(b"new")
        session.cancel_export()

    monkeypatch.setattr(editor, "burn", burn_then_cancel)
    session.start_export(DOC)
    assert _wait(session)["state"] == "cancelled"
    assert session.output.read_bytes() == b"previous"


def test_two_tabs_do_not_undo_each_other(session):
    base = session.state()["base"]
    other = {"cues": [{"words": [["CHANGED", 0.5, 1.2]]}]}
    a, b = session.update(DOC, "a")["rev"], session.update(other, "b")["rev"]
    assert len(session.strips(a, "1")) and len(session.strips(b, "0"))  # each its own draft
    assert session.state()["doc"]["cues"] == DOC["cues"]  # a draft is not the file
    saved = session.save(other, base)
    with pytest.raises(Conflict, match="another tab"):
        session.save(DOC, base)
    assert load_document(session.captions).cues[0].text == "CHANGED"
    assert session.state()["base"] == saved["base"]
    session.save(DOC, saved["base"])
    session.captions.write_text(json.dumps(other))  # an editor of another kind
    assert session.state()["doc"]["cues"] == other["cues"]


def test_export_without_an_extension(make_video, tmp_path):
    captions = tmp_path / "c.json"
    captions.write_text(json.dumps(DOC))
    s = Session(make_video(), captions, tmp_path / "export")
    s.start_export(DOC)
    assert _wait(s)["state"] == "done", s.export_state
    s.close()
    assert (tmp_path / "export").is_file()
