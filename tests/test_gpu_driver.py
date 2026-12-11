"""The gpu_driver check against a fake gpumonitor and a fake Console service intake."""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "loops"))
import checks
import gpu_driver as gd
from test_loops import NOW, options

META = "nvidia-driver-580-server"
OLD = "580.196.07-0ubuntu0.24.04.1"
NEW = "580.211.01-0ubuntu0.24.04.1"


def doc(loaded="580.196.07", **pkgs):
    held = [{"package": n, "installed": i, "candidate": c} for n, (i, c) in pkgs.items()]
    return {"host": "example-gpu", "read_at": "2026-12-05T21:00:00Z", "loaded": loaded, "held": held}


CURRENT = {META: (OLD, OLD), "libnvidia-compute-580-server": (OLD, OLD), "nvidia-cuda-toolkit": ("12.0", "12.4")}


class Fake(BaseHTTPRequestHandler):
    driver: object = None  # a dict, or an int status
    ask_status = 200
    asks: ClassVar[list] = []

    def log_message(self, *a):
        pass

    def reply(self, status, body):
        out = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        d = Fake.driver
        self.reply(d if isinstance(d, int) else 200, {"error": "x"} if isinstance(d, int) else d)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Fake.asks.append((self.path, self.headers.get("Authorization"), body))
        self.reply(Fake.ask_status, {"id": 1, "op": body["op"]})


@pytest.fixture
def host():
    Fake.driver, Fake.ask_status, Fake.asks = doc(**CURRENT), 200, []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield {"gpu_driver_url": f"{base}/v1/driver", "console_url": base, "console_token": "t0k"}
    server.shutdown()
    server.server_close()


def test_a_current_driver_is_no_finding(host):
    found, state = gd.check(host, None)
    assert found == [] and state == {"posted": []} and Fake.asks == []


def test_an_update_files_one_upgrade_card_for_the_driver_packages_only(host):
    Fake.driver = doc(**{**CURRENT, META: (OLD, NEW), "libnvidia-compute-580-server": (OLD, NEW)})
    [f], state = gd.check(host, None)
    assert f["severity"] == "warn" and f["title"] == "NVIDIA driver update on example-gpu: 580.196.07 to 580.211.01"
    [(path, auth, body)] = Fake.asks
    assert path == "/api/oracle/ask" and auth == "Bearer t0k"
    assert body["template"] == "gpu-driver-upgrade" and body["key"] == f"driver-watch:example-gpu:update:{NEW.lower()}"
    assert body["params"] == {"host": "example-gpu", "packages": [META, "libnvidia-compute-580-server"], "installed": "580.196.07", "candidate": "580.211.01", "loaded": "580.196.07"}
    assert len(body["op"]) == 32 and body["op"] == gd.op_id(body["key"]) and int(body["op"], 16) >= 0
    assert state == {"posted": [body["key"]]}


def test_a_mismatch_alone_files_a_reload_card(host):
    Fake.driver = doc(loaded="580.126.20", **CURRENT)
    [f], _ = gd.check(host, None)
    assert f["title"].startswith("NVIDIA module on example-gpu is 580.126.20")
    [(_, _, body)] = Fake.asks
    assert body["template"] == "gpu-driver-reload" and body["key"] == "driver-watch:example-gpu:reload:580.126.20-580.196.07"
    assert body["params"] == {"host": "example-gpu", "loaded": "580.126.20", "installed": "580.196.07"}


def test_an_update_with_a_mismatch_is_one_upgrade_post(host):
    Fake.driver = doc(loaded="580.126.20", **{**CURRENT, META: (OLD, NEW)})
    found, _ = gd.check(host, None)
    assert len(found) == 1 and [a[2]["template"] for a in Fake.asks] == ["gpu-driver-upgrade"]


def test_a_none_candidate_is_not_an_update(host):
    Fake.driver = doc(**{**CURRENT, META: (OLD, "(none)")})
    assert gd.check(host, None)[0] == [] and Fake.asks == []


def test_the_key_package_is_the_meta_package_else_the_highest_candidate():
    only_libs = doc(**{"libnvidia-compute-580-server": (OLD, NEW), "libnvidia-gl-580-server": (OLD, "580.300.01-1")})
    [f] = gd.findings_from(only_libs)
    assert f["params"]["candidate"] == "580.300.01"


def test_a_repeat_night_posts_nothing(host):
    Fake.driver = doc(**{**CURRENT, META: (OLD, NEW)})
    _, state = gd.check(host, None)
    found, again = gd.check(host, state)
    assert len(found) == 1, "still reported"
    assert len(Fake.asks) == 1 and again == state


def test_a_failed_read_is_a_warning_and_keeps_the_posted_keys(host):
    for bad in (503, {"unexpected": True}):
        Fake.driver = bad
        [f], state = gd.check(host, {"posted": ["k"]})
        assert f["severity"] == "warn" and f["title"].startswith("GPU driver read failed") and state == {"posted": ["k"]}
    assert gd.check({**host, "gpu_driver_url": "http://127.0.0.1:9/v1/driver"}, None)[0][0]["title"].startswith("GPU driver read failed")


def test_a_failed_post_is_a_warning_and_is_retried_the_next_night(host):
    Fake.driver = doc(**{**CURRENT, META: (OLD, NEW)})
    Fake.ask_status = 500
    found, state = gd.check(host, None)
    assert [f["title"].split(":")[0] for f in found] == ["NVIDIA driver update on example-gpu", "GPU driver card not filed"]
    assert all(f["severity"] == "warn" for f in found) and state == {"posted": []}
    Fake.ask_status = 200
    found, state = gd.check(host, state)
    assert len(found) == 1 and len(state["posted"]) == 1 and len(Fake.asks) == 2
    assert Fake.asks[0][2]["op"] == Fake.asks[1][2]["op"], "the retry is the same ask"


def test_unset_options(host):
    Fake.driver = doc(**{**CURRENT, META: (OLD, NEW)})
    assert gd.check({}, {"posted": ["k"]}) == ([], {}) and gd.check({"gpu_driver_url": ""}, None) == ([], {})
    for missing in ("console_url", "console_token"):
        found, state = gd.check({k: v for k, v in host.items() if k != missing}, None)
        assert len(found) == 1 and state == {"posted": []} and Fake.asks == []


def test_run_all_carries_the_posted_keys(supervisor, host):
    Fake.driver = doc(**{**CURRENT, META: (OLD, NEW)})
    api = checks.Api("test-token", base=supervisor)
    findings, state = checks.run_all(api, options(**host), {}, NOW)
    assert [f["check"] for f in findings].count("gpu_driver") == 1 and len(state["gpu_driver"]["posted"]) == 1
    assert state["optional"]["gpu_driver"] == "on, cards filed"
    findings, state2 = checks.run_all(api, options(**host), state, NOW)
    assert state2["gpu_driver"] == state["gpu_driver"] and len(Fake.asks) == 1
    _, off = checks.run_all(api, options(), {}, NOW)
    assert off["optional"]["gpu_driver"] == "off"


def test_a_non_http_url_is_refused_before_any_read():
    findings, state = gd.check({"gpu_driver_url": "file:///etc/passwd"}, {"posted": ["k"]})
    assert [f["severity"] for f in findings] == ["warn"]
    assert "not an http(s) URL" in findings[0]["title"]
    assert state == {"posted": ["k"]}
