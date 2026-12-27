import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer

import pytest

from test_loops import FakeSupervisor


@pytest.fixture
def run_server():
    @contextmanager
    def run(server):
        # The idle selector otherwise holds shutdown for up to half a second.
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        with server:
            thread.start()
            try:
                yield server
            finally:
                server.shutdown()
                thread.join()

    return run


@pytest.fixture
def supervisor(run_server):
    FakeSupervisor.posted.clear()
    FakeSupervisor.paths.clear()
    with run_server(ThreadingHTTPServer(("127.0.0.1", 0), FakeSupervisor)) as server:
        yield f"http://127.0.0.1:{server.server_address[1]}"
