"""scripts/export_meeting_inventory.py's _get() retries a dropped connection.

Regression: on 2026-12-17 two Archive exports died partway (after 8,000 and
13,500 rows) on a bare ConnectionResetError, which urllib raises without
wrapping it in URLError when the drop comes while waiting for the response.
A real local socket server is used so urllib's own wrapping is what is tested.
"""

import socket
import struct
import threading

import pytest

import scripts.export_meeting_inventory as export

BODY = b'{"pages": [], "next_after_id": null}'
OK = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(BODY) + BODY
NOT_FOUND = b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n"
CUT_OFF = b'HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n{"pages": ['
RESET = None


@pytest.fixture
def serve(monkeypatch):
    """serve([reply, ...]) answers one connection per reply; returns the base
    URL and the list of replies sent so far."""
    monkeypatch.setattr(export.time, "sleep", lambda _s: None)
    monkeypatch.setenv("no_proxy", "*")
    listeners = []

    def start(replies):
        listener = socket.create_server(("127.0.0.1", 0))
        listener.settimeout(10)
        listeners.append(listener)
        sent = []

        def run():
            for reply in replies:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                conn.recv(65536)
                sent.append(reply)
                if reply is RESET:
                    # Zero linger makes close() send a TCP reset.
                    conn.setsockopt(
                        socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                    )
                else:
                    conn.sendall(reply)
                conn.close()

        threading.Thread(target=run, daemon=True).start()
        return f"http://127.0.0.1:{listener.getsockname()[1]}", sent

    yield start
    for listener in listeners:
        listener.close()


@pytest.mark.parametrize("failure", [RESET, CUT_OFF], ids=["reset", "cut-off-body"])
def test_get_retries_a_dropped_connection(serve, failure):
    base, sent = serve([failure, failure, OK])
    assert export._get(base, "t", "/x") == {"pages": [], "next_after_id": None}
    assert len(sent) == 3


def test_get_gives_up_after_five_drops(serve):
    base, sent = serve([RESET] * 6)
    with pytest.raises(SystemExit, match="failed after retries"):
        export._get(base, "t", "/x")
    assert len(sent) == 5


def test_get_does_not_retry_a_404(serve):
    base, sent = serve([NOT_FOUND, OK])
    with pytest.raises(SystemExit, match="404 from the Archive"):
        export._get(base, "t", "/x")
    assert len(sent) == 1
