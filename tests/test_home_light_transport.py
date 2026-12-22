"""Exercise the resident light worker over a disposable loopback connection."""

import json
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import monotonic

import pytest

from rex.ha.configured import HAConnection
from rex.ha.light_read import read_home_light_state


@pytest.mark.parametrize("end_read", ["deadline", "shutdown"])
def test_stalled_light_worker_retires_and_a_fresh_read_succeeds(end_read):
    received_stall = Event()
    release_stall = Event()
    disconnected = Event()
    stopping = Event()
    seen_requests = []
    sample = {"state": "on", "last_changed": "2026-12-01T00:00:00+00:00"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen_requests.append((self.path, self.headers.get("Authorization")))
            if not received_stall.is_set():
                self.send_response(200)
                self.send_header("Content-Length", "10000")
                self.end_headers()
                received_stall.set()
                try:
                    while not release_stall.wait(0.1):
                        self.wfile.write(b" ")
                except (BrokenPipeError, ConnectionResetError):
                    disconnected.set()
                return
            body = json.dumps({"entity_id": "light.fixture", **sample}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server_thread = Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        connection = HAConnection(
            f"http://127.0.0.1:{server.server_port}", "fixture-token", 20, True
        )

        def read(seconds):
            return read_home_light_state(
                connection,
                "light.fixture",
                deadline=monotonic() + seconds,
                may_dispatch=lambda: True,
                is_stopping=stopping.is_set,
            )

        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                stalled = executor.submit(read, 20 if end_read == "shutdown" else 5)
                assert received_stall.wait(4)
                if end_read == "shutdown":
                    stopping.set()
                    assert stalled.result(timeout=3) is None
                    stopping.clear()
                else:
                    assert stalled.result(timeout=6) is None
            assert disconnected.wait(3)
            assert read(5) == sample
            assert seen_requests == [("/api/states/light.fixture", "Bearer fixture-token")] * 2
        finally:
            release_stall.set()
            server.shutdown()
            server_thread.join(timeout=5)
