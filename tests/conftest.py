import threading
from http.server import ThreadingHTTPServer

import pytest

from test_loops import FakeSupervisor


@pytest.fixture
def supervisor():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeSupervisor)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    FakeSupervisor.posted.clear()
    FakeSupervisor.paths.clear()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
