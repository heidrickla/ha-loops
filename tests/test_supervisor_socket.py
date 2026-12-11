"""The Supervisor API over the Unix socket every add-on gets (SUPERVISOR_SOCKET): no token on the wire,
the same answers and the same errors as over HTTP."""

from __future__ import annotations

import json
import socketserver
import sys
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import ClassVar

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "loops"))
import checks


class Handler(BaseHTTPRequestHandler):
    seen: ClassVar[list] = []

    def log_message(self, *args):
        pass

    def address_string(self):
        return "unix"

    def _answer(self, status: int, doc) -> None:
        body = json.dumps(doc).encode() if not isinstance(doc, bytes) else doc
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        Handler.seen.append(("GET", self.path, self.headers.get("Authorization"), None))
        if self.path == "/core/logs?lines=5":
            self._answer(200, b"line one\nline two\n")
        elif self.path == "/missing":
            self._answer(404, {"result": "error"})
        else:
            self._answer(200, {"result": "ok", "data": {"path": self.path}})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        Handler.seen.append(("POST", self.path, self.headers.get("Authorization"), json.loads(body)))
        self._answer(200 if self.path.endswith("/ok") else 400, {})


class UnixServer(socketserver.ThreadingUnixStreamServer):
    def get_request(self):
        request, _ = super().get_request()
        return request, ("unix", 0)


@pytest.fixture
def sock(tmp_path):
    Handler.seen.clear()
    path = str(tmp_path / "supervisor.sock")
    server = UnixServer(path, Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield path
    server.shutdown()
    server.server_close()


def test_a_read_over_the_socket_unwraps_data_and_sends_no_token(sock):
    api = checks.Api("", socket_path=sock)
    assert api.get("/core/info") == {"path": "/core/info"}
    assert Handler.seen == [("GET", "/core/info", None, None)]


def test_raw_text_and_an_error_status_behave_as_over_http(sock):
    api = checks.Api("", socket_path=sock)
    assert api.get("/core/logs?lines=5", raw=True) == "line one\nline two\n"
    with pytest.raises(urllib.error.HTTPError) as err:
        api.get("/missing")
    assert err.value.code == 404


def test_a_core_post_returns_the_status_and_carries_the_body(sock):
    api = checks.Api("", socket_path=sock)
    assert api.post_core("/services/x/ok", {"a": 1}) == 200
    assert api.post_core("/services/x/bad", {"a": 2}) == 400
    assert Handler.seen[0] == ("POST", "/core/api/services/x/ok", None, {"a": 1})


def test_the_socket_comes_from_the_environment_unless_a_base_is_given(sock, monkeypatch):
    monkeypatch.setenv("SUPERVISOR_SOCKET", sock)
    assert checks.Api("tok").get("/core/info") == {"path": "/core/info"}
    assert checks.Api("tok").socket_path == sock
    assert checks.Api("tok", base="http://127.0.0.1:1").socket_path is None
    monkeypatch.delenv("SUPERVISOR_SOCKET")
    assert checks.Api("tok").socket_path is None


def test_a_missing_socket_is_an_oserror_for_the_caller_to_report(tmp_path):
    with pytest.raises(OSError):
        checks.Api("", socket_path=str(tmp_path / "none.sock")).get("/core/info")
