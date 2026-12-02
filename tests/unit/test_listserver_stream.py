"""A list server that streams forever, or never ends a packet, must not hold the client past its timeout."""
from __future__ import annotations

import socket
import threading
import time

from pyreborn.listserver import ListServerClient


def _streaming_server(chunk: bytes, pause: float):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    stop = threading.Event()

    def run():
        srv.settimeout(5)
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        conn.settimeout(1)
        try:
            while not stop.is_set():
                conn.sendall(chunk)
                if pause:
                    time.sleep(pause)
        except OSError:
            pass
        finally:
            conn.close()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return srv, stop, t


def _login_duration(chunk: bytes, pause: float, timeout: float = 1.0) -> float:
    srv, stop, t = _streaming_server(chunk, pause)
    client = ListServerClient("127.0.0.1", srv.getsockname()[1])
    box = []

    def go():
        t0 = time.monotonic()
        try:
            client.login("u", "p", timeout=timeout)
        finally:
            box.append(time.monotonic() - t0)
    worker = threading.Thread(target=go, daemon=True)
    worker.start()
    worker.join(timeout * 6 + 2)
    stop.set()
    client.disconnect()
    srv.close()
    assert box, "login did not return: the receive loop never ends"
    return box[0]


def test_a_nonstop_stream_ends_at_the_timeout():
    assert _login_duration(b"x" * 1024, 0.0) < 4.0


def test_a_trickle_that_never_completes_a_packet_ends_at_the_timeout():
    assert _login_duration(b"\x01", 0.02) < 4.0
