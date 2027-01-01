"""Allowlisted CONNECT: validate DNS once, pin its IP and check the TLS server name.

It listens on a private Unix socket for a task, and in a container of its own for an agent (`gate_start.py`). There it
has only this file, `client_hello.py` and the standard library.
"""

from __future__ import annotations

import ipaddress
import os
import selectors
import socket
import socketserver
import sys
import threading
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from panestria.sandbox.client_hello import HelloDenied, pass_answer, read_client_hello

_DOCUMENTATION_V6 = ipaddress.IPv6Network("3fff::/20")  # RFC 9637; absent from older Python 3.12 registries.
# Deprecated 6to4 relay anycast (RFC 7526); IANA lists it as not globally reachable.
_RELAY_ANYCAST_V4 = ipaddress.IPv4Network("192.88.99.0/24")

# The servers of each vendor. A gate is for one vendor, so it never opens those of two.
HOSTS: Mapping[str, frozenset[str]] = {
    "claude-code": frozenset({"api.anthropic.com", "claude.ai", "platform.claude.com"}),
    # From the texts in the program, Codex 0.163.0: the model and the limits at https://chatgpt.com/backend-api, and the
    # renewal of a ChatGPT sign-in at https://auth.openai.com/oauth/token. No account has confirmed this list yet.
    # Left out: api.openai.com (for API keys), ab.chatgpt.com (measurements) and github.com (plugins, updates).
    "codex": frozenset({"chatgpt.com", "auth.openai.com"}),
}


class EgressDenied(Exception):
    pass


@dataclass(frozen=True)
class GateLimits:
    """What one gate lets through."""

    live: int = 8
    connection_seconds: float = 120
    connection_bytes: int = 16 * 1024**2
    idle_seconds: float = 120
    stalled_seconds: float = 5  # Until a side that takes nothing loses its connection.
    # In any period, for all connections together.
    period_seconds: float = 600
    period_connections: int = sys.maxsize
    period_bytes: int = sys.maxsize


TASK = GateLimits()  # One short task.
THREAD = GateLimits(  # A conversation, which can last for days.
    live=16,  # The program keeps some connections open, and a command may need one too.
    connection_seconds=float("inf"),  # One answer of a model can take longer than any limit that would mean something.
    connection_bytes=sys.maxsize,  # The program uses one connection for many messages. The period limits them all.
    idle_seconds=600,  # A model can think for minutes without a word. Codex itself waits for five.
    stalled_seconds=60,  # A slow line at home is no reason to break off a long message.
    period_connections=600,  # One each second. More is a program that tries again without a pause.
    period_bytes=512 * 1024**2,  # Each message can carry the whole conversation, some megabytes. This is many of them.
)


class _Allowance:
    """So much in each period, and nothing more until the next one begins."""

    def __init__(self, amount: int, seconds: float) -> None:
        self._amount, self._seconds, self._lock = amount, seconds, threading.Lock()
        self._left, self._began = amount, time.monotonic()

    def take(self, count: int) -> bool:
        with self._lock:
            if time.monotonic() - self._began >= self._seconds:
                self._left, self._began = self._amount, time.monotonic()
            if count > self._left:
                return False
            self._left -= count
            return True


def _public_unicast(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if type(value) is not str or "%" in value:
        return None
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if not address.is_global or any(
        (address.is_multicast, address.is_reserved, address.is_unspecified, address.is_loopback, address.is_link_local)
    ):
        return None
    if isinstance(address, ipaddress.IPv4Address) and address in _RELAY_ANYCAST_V4:
        return None
    if isinstance(address, ipaddress.IPv6Address) and (
        address.is_site_local
        or address in _DOCUMENTATION_V6
        or any(item is not None for item in (address.ipv4_mapped, address.sixtofour, address.teredo))
    ):
        return None
    return address


def _verify_peer(peer: tuple[str, int] | tuple[str, int, int, int], expected_ip: str, expected_port: int) -> None:
    address = _public_unicast(peer[0])
    if (
        address is None
        or address != _public_unicast(expected_ip)
        or peer[1] != expected_port
        or (len(peer) == 4 and peer[3] != 0)
    ):
        raise EgressDenied("private_or_unpinned_peer_denied")


def resolve_destination(authority: str, allowed_hosts: frozenset[str]) -> tuple[str, int]:
    host, separator, port = authority.rpartition(":")
    if not separator or port != "443" or host.lower() not in allowed_hosts or host != host.lower():
        raise EgressDenied("destination_denied")
    try:
        answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise EgressDenied("dns_unavailable") from None
    addresses = {str(answer[4][0]) for answer in answers}
    if (
        not addresses
        or any(_public_unicast(ip) is None for ip in addresses)
        or any(len(answer[4]) == 4 and answer[4][3] != 0 for answer in answers)
    ):
        raise EgressDenied("private_destination_denied")
    # Return an IP, not a hostname: connect cannot perform a second DNS lookup.
    return sorted(addresses)[0], 443


def tunnel(left: socket.socket, right: socket.socket, gateway: _Gateway) -> None:
    selector = selectors.DefaultSelector()
    selector.register(left, selectors.EVENT_READ, right)
    selector.register(right, selectors.EVENT_READ, left)
    limits, heard = gateway.limits, time.monotonic()
    deadline = heard + limits.connection_seconds
    remaining = limits.connection_bytes
    try:
        while remaining > 0 and not gateway.closing.is_set():
            left_seconds = min(deadline, heard + limits.idle_seconds) - time.monotonic()
            if left_seconds <= 0:
                return
            for key, _ in selector.select(min(0.5, left_seconds)):
                source = key.fileobj
                if not isinstance(source, socket.socket):
                    raise EgressDenied("invalid_tunnel")
                data = source.recv(min(16_384, remaining))
                if not data or not gateway.byte_allowance.take(len(data)):
                    return
                remaining -= len(data)
                key.data.sendall(data)
                heard = time.monotonic()
    finally:
        selector.close()


def check_hosts(hosts: frozenset[str]) -> None:
    if not hosts or not any(hosts <= known for known in HOSTS.values()):
        raise EgressDenied("unknown_provider_allowlist")


class _Gateway(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """`open_to` says what it lets through, and has to come before the first connection is answered."""

    daemon_threads = True
    block_on_close = False
    request_queue_size = THREAD.live  # With fewer, a busy computer refuses connections that the limits allow.
    allowed_hosts: frozenset[str]
    limits: GateLimits
    connection_allowance: _Allowance
    byte_allowance: _Allowance
    audit: deque[tuple[str, str]]
    admission: threading.BoundedSemaphore
    connections: set[socket.socket]
    connection_lock: threading.Lock
    closing: threading.Event

    def open_to(self, allowed_hosts: frozenset[str], limits: GateLimits) -> None:
        check_hosts(allowed_hosts)
        self.allowed_hosts, self.limits, self.audit = allowed_hosts, limits, deque(maxlen=256)
        self.connection_allowance = _Allowance(limits.period_connections, limits.period_seconds)
        self.byte_allowance = _Allowance(limits.period_bytes, limits.period_seconds)
        self.admission = threading.BoundedSemaphore(limits.live)
        self.connections, self.connection_lock, self.closing = set(), threading.Lock(), threading.Event()

    def process_request(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> None:
        if not isinstance(request, socket.socket):
            raise EgressDenied("stream_socket_required")
        if self.closing.is_set() or not self.connection_allowance.take(1) or not self.admission.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.admission.release()
            request.close()
            raise


class _SocketGateway(_Gateway):
    """For whoever can open the file."""

    address_family = socket.AF_UNIX


class NetworkGateway(_Gateway):
    """For whoever reaches the address. So it belongs on a network that nobody else is in."""

    def get_request(self) -> tuple[socket.socket, object]:
        request, address = super().get_request()
        request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # The words of a model come in small pieces.
        return request, address


class Connect(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        gateway = self.server
        if not isinstance(gateway, _Gateway):
            return
        with gateway.connection_lock:
            gateway.connections.add(self.request)
        established = False
        try:
            self.request.settimeout(5)
            header = bytearray()
            while not header.endswith(b"\r\n\r\n"):
                chunk = self.request.recv(1)
                if not chunk or len(header) >= 8192:
                    raise EgressDenied("invalid_connect")
                header.extend(chunk)
            method, authority, version = bytes(header).split(b"\r\n", 1)[0].decode("ascii").split(" ")
            if method != "CONNECT" or version != "HTTP/1.1":
                raise EgressDenied("connect_required")
            ip, port = resolve_destination(authority, gateway.allowed_hosts)
            if gateway.closing.is_set():
                raise EgressDenied("gateway_closed")
            with socket.create_connection((ip, port), timeout=5) as upstream:
                with gateway.connection_lock:
                    if gateway.closing.is_set():
                        raise EgressDenied("gateway_closed")
                    gateway.connections.add(upstream)
                peer = upstream.getpeername()
                _verify_peer(peer, ip, port)
                established = True
                self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                host = authority.rpartition(":")[0]
                hello = read_client_hello(self.request, host)
                gateway.audit.append((authority, "ALLOWED"))
                self.request.settimeout(5)
                upstream.sendall(hello)
                again = pass_answer(upstream, self.request)
                hello = read_client_hello(self.request, host, again=True) if again else b""
                self.request.settimeout(gateway.limits.stalled_seconds)
                upstream.settimeout(gateway.limits.stalled_seconds)
                upstream.sendall(hello)
                tunnel(self.request, upstream, gateway)
        except (OSError, ValueError, UnicodeError, EgressDenied, HelloDenied):
            gateway.audit.append(("redacted", "DENIED"))
            try:
                if not established:  # After that, the bytes belong to the TLS connection.
                    self.request.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
        finally:
            with gateway.connection_lock:
                gateway.connections.discard(self.request)
                gateway.connections = {peer for peer in gateway.connections if peer.fileno() != -1}
            gateway.admission.release()


class EgressGateway:
    def __init__(self, directory: Path, allowed_hosts: frozenset[str], limits: GateLimits = TASK) -> None:
        check_hosts(allowed_hosts)
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        self.path = directory / "connect.sock"
        self.server = _SocketGateway(str(self.path), Connect)  # type: ignore[arg-type]
        self.server.open_to(allowed_hosts, limits)
        os.chmod(self.path, 0o600)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> EgressGateway:
        self.thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self.server.closing.set()
        self.server.shutdown()
        with self.server.connection_lock:
            peers = list(self.server.connections)
        for peer in peers:
            try:
                peer.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            peer.close()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.path.unlink(missing_ok=True)
        self.path.parent.rmdir()
