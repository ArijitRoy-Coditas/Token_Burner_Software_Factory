"""Dashboard port check (SPEC §15, §23.11): a port left in TIME_WAIT by a stopped
dashboard is free; only a live listener makes it busy."""

import errno
import socket

import pytest

from factory.dashboard import app as dashboard_app
from factory.dashboard.app import HOST, bind_socket, port_free


def _listener(reuse: bool = True) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if reuse:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((HOST, 0))
    sock.listen()
    return sock


def _leave_time_wait() -> int:
    """Run and stop a 'dashboard' that served one connection and closed it first
    (as an HTTP server does), so its port is left in TIME_WAIT with no listener."""
    server = _listener()
    port = server.getsockname()[1]
    client = socket.create_connection((HOST, port))
    conn, _ = server.accept()
    conn.close()  # server side closes first -> 127.0.0.1:port enters TIME_WAIT
    client.recv(1)  # see the FIN
    client.close()
    server.close()
    return port


def test_dashboard_port_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from factory.dashboard.app import DEFAULT_PORT, PORT_ENV, dashboard_port

    monkeypatch.delenv(PORT_ENV, raising=False)
    assert dashboard_port() == DEFAULT_PORT
    monkeypatch.setenv(PORT_ENV, " 8766 ")
    assert dashboard_port() == 8766
    for bad in ("abc", "0", "70000", "-1", "8766; rm"):
        monkeypatch.setenv(PORT_ENV, bad)
        with pytest.raises(ValueError, match=PORT_ENV):
            dashboard_port()


def test_port_in_time_wait_is_free() -> None:
    port = _leave_time_wait()
    plain = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        plain.bind((HOST, port))  # the old check: no SO_REUSEADDR
    except OSError as exc:
        assert exc.errno == errno.EADDRINUSE  # the reported bug, reproduced
    else:
        pytest.skip("this platform does not block a plain bind on TIME_WAIT")
    finally:
        plain.close()
    assert port_free(port)
    sock = bind_socket(port)  # and the server can really bind and listen on it
    sock.listen()
    sock.close()


@pytest.mark.parametrize("reuse", [True, False])
def test_live_listener_is_busy(reuse: bool) -> None:
    listener = _listener(reuse)
    port = listener.getsockname()[1]
    try:
        assert not port_free(port)
        with pytest.raises(OSError):
            bind_socket(port)
    finally:
        listener.close()


def test_background_dashboard_uses_the_checked_socket(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:  # noqa: ANN001
    seen: list[list[socket.socket]] = []

    class FakeServer:
        def run(self, sockets=None) -> None:  # noqa: ANN001
            seen.append(sockets)

    monkeypatch.setattr(dashboard_app, "make_server", lambda ctx: FakeServer())
    port = _leave_time_wait()
    ctx = dashboard_app.DashboardContext(home=tmp_path, config_path=tmp_path / "factory.yaml", cwd=tmp_path, port=port)
    thread = dashboard_app.serve_in_background(ctx)
    assert thread is not None
    thread.join(5)
    (sock,) = seen[0]
    assert sock.getsockname() == (HOST, port)
    assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR)
    sock.close()

    listener = _listener()
    ctx.port = listener.getsockname()[1]
    try:
        assert dashboard_app.serve_in_background(ctx) is None
    finally:
        listener.close()
