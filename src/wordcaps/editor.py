"""``wordcaps edit``: a small local web server around the renderer.

The page holds the captions being edited and sends the whole document after each
change. The server checks it, draws the captions with the same code that burns
them in, and writes files only on save and export. It listens on this computer
only and refuses requests made by other websites.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import tempfile
import threading
import uuid
import webbrowser
from collections import OrderedDict
from contextlib import suppress
from dataclasses import asdict
from functools import cached_property
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from PIL import Image

from .audio import AAC, Analysis, analyze, extract_wav, run_ffmpeg
from .cues import regroup
from .models import (
    Document,
    WordcapsError,
    document_to_dict,
    load_document,
    load_source,
    parse_document,
    parse_source,
    save_captions,
)
from .render import OverlayRenderer
from .style import (
    ENTER_MODES,
    HIGHLIGHT_MODES,
    Style,
    load_style,
    preset_names,
    style_from_captions,
)
from .verify import check_coverage
from .video import burn, probe

PREVIEW_WIDTH = 640
MAX_BODY = 64 * 1024 * 1024
MAX_DRAFTS = 12  # browser tabs whose captions are kept ready to draw
PAGES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}
VIDEO_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4",
               ".webm": "video/webm", ".mkv": "video/x-matroska"}


class Conflict(WordcapsError):
    """The page works on a version of the captions that is not the current one."""


class _Cancelled(Exception):
    pass


def _unused_name(target: Path, suffix: str) -> Path:
    """A temporary file next to ``target`` that cannot be anybody else's."""
    return target.with_name(f".wordcaps-{uuid.uuid4().hex}{suffix}")


def style_to_json(style: Style) -> dict:
    def plain(v):
        if isinstance(v, tuple):
            return "#{:02X}{:02X}{:02X}".format(*v)
        return [plain(x) for x in v] if isinstance(v, list) else v
    return {k: plain(v) for k, v in asdict(style).items()}


class Session:
    """One video, its captions and at most one export at a time.

    Each open tab has its own draft. Saving needs the version of the file the tab
    started from, so two tabs cannot silently undo each other's work.
    """

    def __init__(self, video: str | Path, captions: str | Path, output: str | Path | None = None,
                 *, style: dict | None = None, threshold: float | None = -32.0):
        self.video, self.captions = Path(video), Path(captions)
        self.output = Path(output) if output else self.video.with_name(
            f"{self.video.stem}.captioned.mp4")
        if self.output.resolve() == self.video.resolve():
            raise WordcapsError("output would overwrite the input")
        self.info = probe(self.video)
        self.threshold = threshold
        self._tmp = tempfile.TemporaryDirectory(prefix="wordcaps-")
        self._lock = threading.RLock()
        self._proxy_lock = threading.Lock()
        self.rev = 0
        self.export_state: dict = {"state": "idle", "progress": 0}
        self._cancel = threading.Event()
        self._export_thread: threading.Thread | None = None

        self._drafts: OrderedDict[str, tuple[int, OverlayRenderer]] = OrderedDict()
        self.base = self._file_version()
        doc = load_document(self.captions)
        doc.source = load_source(self.captions)
        on_disk = document_to_dict(doc)
        if style is not None:
            doc.style = style
        if not doc.cues:  # loose words: make captions of them
            doc.cues, doc.source = regroup(doc.words, None, style_from_captions(doc.style))
        self.data = document_to_dict(doc)
        self.unsaved = self.data != on_disk
        self._parse(self.data)

    def close(self) -> None:
        self._cancel.set()
        if self._export_thread:
            self._export_thread.join(timeout=10)
        with suppress(OSError):
            self._tmp.cleanup()

    # ------------------------------------------------------------ document

    def _parse(self, data) -> tuple[Document, Style]:
        if not isinstance(data, dict):
            raise WordcapsError("the captions must be a JSON object")
        doc = parse_document(data)
        doc.source = parse_source(data)
        if doc.words:
            raise WordcapsError("group the loose words before editing")
        return doc, style_from_captions(doc.style)

    def _renderer(self, doc: Document, style: Style) -> OverlayRenderer:
        i = self.info
        return OverlayRenderer(doc.cues, style, i.width, i.height, float(i.fps), doc.title)

    def _file_version(self) -> str:
        try:
            return hashlib.sha256(self.captions.read_bytes()).hexdigest()
        except OSError:
            return ""

    def update(self, data, tab: str = "") -> dict:
        doc, style = self._parse(data)
        renderer = self._renderer(doc, style)
        with self._lock:
            self.rev += 1
            rev = self.rev
            self._drafts[tab] = (rev, renderer)
            self._drafts.move_to_end(tab)
            while len(self._drafts) > MAX_DRAFTS:
                self._drafts.popitem(last=False)
        uncovered = check_coverage(self.analysis.blocks, doc.cues).uncovered \
            if self.analysis else []
        return {"rev": rev, "style": style_to_json(style), "uncovered": uncovered}

    def restyle(self, data, style_spec) -> dict:
        """Group the captions again for another style, keeping manual fixes."""
        doc, _ = self._parse(data)
        if not isinstance(style_spec, dict):
            raise WordcapsError("the style must be an object")
        style = style_from_captions(style_spec)
        doc.cues, doc.source = regroup(doc.cues, doc.source, style)
        doc.style = style_spec
        return {"doc": document_to_dict(doc)}

    def save(self, data, base: str | None = None) -> dict:
        """``base`` is the version of the file the changes were made on, None to
        overwrite whatever is there."""
        with self._lock:
            return self._save(data, base)

    def _save(self, data, base: str | None) -> dict:
        doc, _ = self._parse(data)
        if not doc.cues:
            raise WordcapsError("there are no captions left to save. Undo, or add a word.")
        if base is not None and base != self._file_version():
            raise Conflict(f"{self.captions.name} was changed in another tab or program after "
                           "you opened it. Save again to replace it with what you see here, or "
                           "reload the page to get the other version.")
        part = _unused_name(self.captions, ".json")
        try:
            save_captions(part, doc.cues, doc.language, doc.source, title=doc.title,
                          style=doc.style)
            part.replace(self.captions)
        except OSError as e:
            with suppress(OSError):
                part.unlink()
            raise WordcapsError(f"cannot write {self.captions}: {e.strerror or e}") from e
        self.data, self.base, self.unsaved = data, self._file_version(), False
        return {"path": str(self.captions), "base": self.base}

    # ------------------------------------------------------------ pictures

    @cached_property
    def analysis(self) -> Analysis | None:
        if not self.info.has_audio:
            return None
        wav = extract_wav(self.video, Path(self._tmp.name) / "audio.wav", align=True)
        return analyze(wav, threshold=self.threshold)

    def strips(self, rev: int, which: str) -> list[dict]:
        with self._lock:
            r = next((r for n, r in self._drafts.values() if n == rev), None)
        if r is None:
            raise Conflict("the captions changed in the meantime")
        try:
            index = None if which == "title" else int(which)
        except ValueError as e:
            raise WordcapsError(f"no caption {which!r}") from e
        if index is not None and not 0 <= index < len(r.cues):
            raise WordcapsError(f"no caption {which}")
        scale = min(1.0, PREVIEW_WIDTH / r.W)
        out = []
        for t, layer, top in r.strips(index):
            height = layer.height
            if scale < 1:
                layer = layer.resize((round(r.W * scale), max(1, round(height * scale))),
                                     Image.BILINEAR)
            buf = io.BytesIO()
            layer.save(buf, "PNG", compress_level=1)
            out.append({"t": t, "top": top / r.H, "height": height / r.H,
                        "png": base64.b64encode(buf.getvalue()).decode()})
        return out

    def proxy(self) -> Path:
        """A copy any browser can play, for HEVC, ProRes and the like."""
        out = Path(self._tmp.name) / "proxy.mp4"
        with self._proxy_lock:
            if not out.is_file():
                part = out.with_name("proxy.part.mp4")
                run_ffmpeg(["-i", str(self.video), "-map", "0:v:0", "-map", "0:a:0?",
                            "-vf", "scale=-2:'2*trunc(min(960,ih)/2)'", "-c:v", "libx264",
                            "-preset", "ultrafast", "-crf", "26", "-pix_fmt", "yuv420p",
                            *AAC, "-movflags", "+faststart", str(part)],
                           "cannot make a preview copy")
                part.replace(out)
        return out

    def state(self) -> dict:
        i, a = self.info, self.analysis
        with self._lock:
            version = self._file_version()
            if version and version != self.base:  # changed by another program: take that one
                doc = load_document(self.captions)
                doc.source = load_source(self.captions)
                if not doc.cues:
                    doc.cues, doc.source = regroup(doc.words, None,
                                                   style_from_captions(doc.style))
                self.data, self.base, self.unsaved = document_to_dict(doc), version, False
            data, base, unsaved = self.data, self.base, self.unsaved
        return {
            "doc": data,
            "base": base,
            "unsaved": unsaved,
            "video": {"name": self.video.name, "width": i.width, "height": i.height,
                      "fps": float(i.fps), "duration": i.duration},
            "captions": self.captions.name,
            "output": self.output.name,
            "presets": [style_to_json(load_style(n)) for n in preset_names()],
            "highlight_modes": HIGHLIGHT_MODES,
            "enter_modes": ENTER_MODES,
            "envelope": None if a is None else {
                "hop": a.hop, "threshold": a.threshold,
                "db": [round(float(v), 1) for v in a.db]},
        }

    # ------------------------------------------------------------ export

    def start_export(self, data, base: str | None = None) -> dict:
        doc, style = self._parse(data)
        with self._lock:
            if self.export_state["state"] == "running":
                raise WordcapsError("an export is already running")
            saved = self._save(data, base)
            self._cancel.clear()
            self.export_state = {"state": "running", "progress": 0}
            renderer = self._renderer(doc, style)
            self._export_thread = threading.Thread(target=self._export, args=(renderer,),
                                                   daemon=True)
            self._export_thread.start()
        return saved

    def cancel_export(self) -> dict:
        with self._lock:
            self._cancel.set()
            return self.export_state

    def _export(self, renderer: OverlayRenderer) -> None:
        # the previous export stays in place until the new one is complete
        part = _unused_name(self.output, self.output.suffix or ".mp4")

        def progress(done: float) -> None:
            if self._cancel.is_set():
                raise _Cancelled
            self.export_state = {"state": "running", "progress": round(done, 3)}

        try:
            burn(self.video, part, renderer, self.info, progress=progress)
            with self._lock:  # a cancel that got here first still counts
                if self._cancel.is_set():
                    raise _Cancelled
                part.replace(self.output)
                self.export_state = {"state": "done", "progress": 1, "path": str(self.output)}
        except _Cancelled:
            self.export_state = {"state": "cancelled", "progress": 0}
        except Exception as e:  # a thread has nobody else to tell
            self.export_state = {"state": "error", "progress": 0, "error": str(e)}
        finally:
            with suppress(OSError):
                part.unlink()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: EditorServer

    def log_message(self, format, *args) -> None:
        pass

    # ------------------------------------------------------------ replies

    def _headers(self, status: int, kind: str, length: int, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _json(self, data, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode()
        self._headers(status, "application/json; charset=utf-8", len(body))
        self.wfile.write(body)

    def _file(self, path: Path, kind: str) -> None:
        """With byte ranges: browsers need them to seek in a video."""
        size = path.stat().st_size
        first, last, status, extra = 0, size - 1, 200, {"Accept-Ranges": "bytes"}
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
        if m and any(m.groups()):
            a, b = m.groups()
            if a:
                first, last = int(a), min(int(b) if b else last, last)
            else:
                first = max(0, size - int(b))
            if first > last:
                self._headers(416, kind, 0, {"Content-Range": f"bytes */{size}"})
                return
            status, extra["Content-Range"] = 206, f"bytes {first}-{last}/{size}"
        self._headers(status, kind, last - first + 1, extra)
        with path.open("rb") as f:
            f.seek(first)
            left = last - first + 1
            while left > 0 and (chunk := f.read(min(left, 1 << 18))):
                self.wfile.write(chunk)
                left -= len(chunk)

    # ------------------------------------------------------------ requests

    def _allowed(self) -> bool:
        """Only our own page: the Host check stops DNS rebinding, and the custom
        header cannot be sent across sites without a permission we never give."""
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin")
        return (self.headers.get("Host") in hosts
                and (origin is None or origin in {f"http://{h}" for h in hosts})
                and (self.command == "GET" or self.headers.get("X-Wordcaps") == "1"))

    def _serve(self) -> None:
        if not self._allowed():
            # closing with a body still unread can reset the connection before the
            # answer arrives, so take a reasonable one and drop it
            self.close_connection = True
            length = self.headers.get("Content-Length", "")
            if length.isdecimal() and len(length) < 8 and int(length) <= 1 << 20:
                self.rfile.read(int(length))
            self._json({"error": "forbidden"}, 403)
            return
        url = urlsplit(self.path)
        try:
            if self.command == "GET":
                self._get(url.path, {k: v[0] for k, v in parse_qs(url.query).items()})
            else:
                self._post(url.path, self._body())
        except Conflict as e:
            self._json({"error": str(e)}, 409)
        except WordcapsError as e:
            self._json({"error": str(e)}, 400)
        except ConnectionError:  # the browser moved on, as it does while seeking
            self.close_connection = True

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            self.close_connection = True
            raise WordcapsError("the request is too large")
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError as e:
            raise WordcapsError("the request is not valid JSON") from e
        if not isinstance(data, dict):
            raise WordcapsError("the request must be a JSON object")
        return data

    def _get(self, path: str, query: dict) -> None:
        session = self.server.session
        if path in PAGES:
            name, kind = PAGES[path]
            body = resources.files("wordcaps").joinpath("web", name).read_bytes()
            self._headers(200, kind, len(body))
            self.wfile.write(body)
        elif path == "/video":
            self._file(session.video, VIDEO_TYPES.get(session.video.suffix.lower(), "video/mp4"))
        elif path == "/proxy":
            self._file(session.proxy(), "video/mp4")
        elif path == "/api/state":
            self._json(session.state())
        elif path == "/api/strips":
            rev = query.get("rev", "")
            self._json(session.strips(int(rev) if rev.isdecimal() else -1, query.get("cue", "")))
        elif path == "/api/export":
            self._json(session.export_state)
        else:
            self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def _post(self, path: str, body: dict) -> None:
        session = self.server.session
        doc = body.get("doc")
        if path == "/api/doc":
            self._json(session.update(doc, str(body.get("tab", ""))))
        elif path == "/api/restyle":
            self._json(session.restyle(doc, body.get("style")))
        elif path == "/api/save":
            self._json(session.save(doc, body.get("base")))
        elif path == "/api/export":
            self._json(session.start_export(doc, body.get("base")))
        elif path == "/api/cancel":
            self._json(session.cancel_export())
        else:
            self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)


class EditorServer(ThreadingHTTPServer):
    daemon_threads = True
    # on Windows this flag would let two editors share one port
    allow_reuse_address = False

    def __init__(self, session: Session, port: int = 0):
        self.session = session
        try:
            super().__init__(("127.0.0.1", port), _Handler)
        except (OSError, OverflowError) as e:
            raise WordcapsError(f"cannot use port {port}: {e}. Leave --port out to pick a "
                                "free one.") from e

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/"


def serve(session: Session, port: int = 0, *, open_browser: bool = True, log=print) -> None:
    try:
        with EditorServer(session, port) as server:
            log(f"editor open at {server.url} (press Ctrl+C here to close it)")
            if open_browser:
                webbrowser.open(server.url)
            with suppress(KeyboardInterrupt):
                server.serve_forever()
    finally:
        session.close()
