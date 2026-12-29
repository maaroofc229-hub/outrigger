import socket
import struct
import threading

import pytest

from outrigger import socks


def _echo_server():
    """A tiny SOCKS5 tunnel: accepts CONNECT, then echoes."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def run():
        conn, _ = srv.accept()
        conn.recv(3)
        conn.sendall(b"\x05\x00")
        head = conn.recv(4)
        atyp = head[3]
        if atyp == 3:
            n = conn.recv(1)[0]
            conn.recv(n + 2)
        conn.sendall(b"\x05\x00\x00\x01" + bytes(6))
        data = conn.recv(100)
        conn.sendall(data)
        conn.close()

    threading.Thread(target=run, daemon=True).start()
    return srv, srv.getsockname()[1]


def test_refused_host_gets_the_reply_code_and_log_line():
    lines = []

    def resolve(host, listen):
        raise socks.RouteError(socks.REP_NOT_ALLOWED, f"{host}: no route")

    srv = socks.SocksServer(0, resolve, log=lines.append)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cli = socket.create_connection(("127.0.0.1", srv.server_address[1]))
        cli.sendall(b"\x05\x01\x00")
        assert cli.recv(2) == b"\x05\x00"
        raw = b"nowhere.test"
        cli.sendall(b"\x05\x01\x00\x03" + bytes([len(raw)]) + raw + struct.pack(">H", 443))
        rep = cli.recv(10)
        assert rep[1] == socks.REP_NOT_ALLOWED
        cli.close()
    finally:
        srv.shutdown()
        srv.server_close()
    assert any("refused nowhere.test" in line for line in lines)


def test_relays_through_the_named_tunnel():
    tunnel, port = _echo_server()
    lines = []

    def resolve(host, listen):
        return socks.Upstream(label="far", port=port, hint="open it")

    srv = socks.SocksServer(0, resolve, log=lines.append)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cli = socket.create_connection(("127.0.0.1", srv.server_address[1]))
        cli.sendall(b"\x05\x01\x00")
        assert cli.recv(2) == b"\x05\x00"
        raw = b"svc.test"
        cli.sendall(b"\x05\x01\x00\x03" + bytes([len(raw)]) + raw + struct.pack(">H", 80))
        assert cli.recv(10)[1] == socks.REP_OK
        cli.sendall(b"ping")
        assert cli.recv(4) == b"ping"
        cli.close()
    finally:
        srv.shutdown()
        srv.server_close()
        tunnel.close()
    assert any("svc.test:80 -> far" in line for line in lines)


def test_closed_tunnel_names_the_hint():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    closed_port = s.getsockname()[1]
    s.close()
    with pytest.raises(socks.RouteError) as info:
        socks.open_upstream(socks.Upstream("far", closed_port, "open it"), "x.test", 80)
    assert info.value.rep == socks.REP_REFUSED
    assert "open it" in str(info.value)
