"""A local SOCKS5 listener that relays each CONNECT through a tunnel the caller names.

The caller supplies `resolve(host, listen_port) -> Upstream`: the tunnel's local port, a label for messages and a hint
for when the tunnel is closed. `resolve` raises RouteError to refuse a host (the client gets that SOCKS reply code).
Hostnames are sent on, so the far side resolves them. Stdlib only.
"""

from __future__ import annotations

import socket
import socketserver
import struct
import sys
import threading
from dataclasses import dataclass
from typing import Callable, Optional

LISTEN_HOST = "127.0.0.1"
UPSTREAM_TIMEOUT_S = 20
CLIENT_TIMEOUT_S = 60

# SOCKS5 reply codes (RFC 1928 section 6)
REP_OK = 0x00
REP_NOT_ALLOWED = 0x02
REP_HOST_UNREACHABLE = 0x04
REP_REFUSED = 0x05
REP_CMD_UNSUPPORTED = 0x07
REP_ATYP_UNSUPPORTED = 0x08

Log = Callable[[str], None]


class RouteError(Exception):
    """A request the proxy will not carry; `rep` is the SOCKS reply code the client gets."""

    def __init__(self, rep: int, reason: str) -> None:
        super().__init__(reason)
        self.rep = rep


@dataclass(frozen=True)
class Upstream:
    label: str  # named in the log line, e.g. a region
    port: int  # the local port of that tunnel's SOCKS listener
    hint: str = ""  # appended when the tunnel is closed, e.g. "run `x tunnel up NAME`"


Resolver = Callable[[str, int], Upstream]


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("connection closed")
        buf += chunk
    return buf


def open_upstream(up: Upstream, host: str, port: int) -> socket.socket:
    """Connect to the tunnel and CONNECT to host:port through it. RouteError with the tunnel's own refusal, or
    REP_REFUSED when the tunnel is not listening."""
    try:
        sock = socket.create_connection((LISTEN_HOST, up.port), timeout=UPSTREAM_TIMEOUT_S)
    except OSError as exc:
        closed = f"; {up.hint}" if up.hint else ""
        raise RouteError(REP_REFUSED, f"{up.label} tunnel :{up.port} is closed ({exc.strerror or exc}){closed}")
    try:
        sock.sendall(b"\x05\x01\x00")
        if recv_exact(sock, 2) != b"\x05\x00":
            raise RouteError(REP_REFUSED, f"{up.label} tunnel :{up.port} refused the handshake")
        raw = host.encode("ascii")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(raw)]) + raw + struct.pack(">H", port))
        head = recv_exact(sock, 4)
        if head[1] != REP_OK:
            raise RouteError(head[1], f"{up.label} tunnel could not reach {host}:{port} (reply {head[1]:#x})")
        atyp = head[3]
        if atyp == 0x01:
            recv_exact(sock, 4 + 2)
        elif atyp == 0x04:
            recv_exact(sock, 16 + 2)
        elif atyp == 0x03:
            recv_exact(sock, recv_exact(sock, 1)[0] + 2)
        else:
            raise RouteError(REP_REFUSED, f"{up.label} tunnel sent an unknown address type {atyp:#x}")
    except OSError as exc:
        sock.close()
        raise RouteError(REP_HOST_UNREACHABLE, f"{up.label} tunnel failed: {exc}")
    except RouteError:
        sock.close()
        raise
    sock.settimeout(None)
    return sock


def reply(sock: socket.socket, rep: int) -> None:
    sock.sendall(bytes([5, rep, 0, 1]) + bytes(4) + bytes(2))


def relay(a: socket.socket, b: socket.socket) -> None:
    def pump(src: socket.socket, dst: socket.socket) -> None:
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    back = threading.Thread(target=pump, args=(b, a), daemon=True)
    back.start()
    pump(a, b)
    back.join()
    a.close()
    b.close()


class _Handler(socketserver.BaseRequestHandler):
    server: "SocksServer"

    def handle(self) -> None:
        cli = self.request
        cli.settimeout(CLIENT_TIMEOUT_S)
        host = "?"
        try:
            ver, nmethods = recv_exact(cli, 2)
            methods = recv_exact(cli, nmethods)
            if ver != 5 or 0 not in methods:
                cli.sendall(b"\x05\xff")
                return
            cli.sendall(b"\x05\x00")
            ver, cmd, _rsv, atyp = recv_exact(cli, 4)
            if ver != 5:
                return
            if atyp != 0x03:
                reply(cli, REP_ATYP_UNSUPPORTED)
                self.server.log("refused: an IP address (connect with socks5h so the hostname reaches the proxy)")
                return
            host = recv_exact(cli, recv_exact(cli, 1)[0]).decode("ascii", "replace")
            port = struct.unpack(">H", recv_exact(cli, 2))[0]
            if cmd != 0x01:
                reply(cli, REP_CMD_UNSUPPORTED)
                self.server.log(f"refused {host}: only CONNECT is carried")
                return
            up = self.server.resolve(host, self.server.listen_port)
            upstream = open_upstream(up, host, port)
        except RouteError as exc:
            self.server.log(f"refused {host}: {exc}")
            try:
                reply(cli, exc.rep)
            except OSError:
                pass
            return
        except (OSError, ConnectionError, ValueError):
            return
        reply(cli, REP_OK)
        self.server.log(f"{host}:{port} -> {up.label} (:{up.port})")
        cli.settimeout(None)
        relay(cli, upstream)


class SocksServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, port: int, resolve: Resolver, log: Optional[Log] = None) -> None:
        self.listen_port = port
        self.resolve = resolve
        self.log = log or _stderr
        super().__init__((LISTEN_HOST, port), _Handler)


def _stderr(line: str) -> None:
    print(f"socks: {line}", file=sys.stderr, flush=True)


class SocksListener:
    """The listener on a background thread. `ensure()` starts it, or starts it again when it has stopped.
    Raises OSError when the port is taken."""

    def __init__(self, port: int, resolve: Resolver, log: Optional[Log] = None) -> None:
        self.port = port
        self.resolve = resolve
        self.log = log
        self._server: Optional[SocksServer] = None
        self._thread: Optional[threading.Thread] = None

    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def ensure(self) -> bool:
        if self.running():
            return True
        self.stop()
        self._server = SocksServer(self.port, self.resolve, self.log)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        if self._server is not None:
            if self.running():  # shutdown() waits for serve_forever to exit, so only when it runs
                self._server.shutdown()
                self._thread.join(timeout=5)
            self._server.server_close()
        self._server = None
        self._thread = None
