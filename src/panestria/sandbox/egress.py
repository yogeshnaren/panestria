"""Allowlisted CONNECT over a private Unix socket; validate DNS once, pin its IP and check the TLS server name."""

from __future__ import annotations

import ipaddress
import os
import selectors
import socket
import socketserver
import threading
import time
from collections import deque
from pathlib import Path

from panestria.sandbox.client_hello import HelloDenied, pass_answer, read_client_hello

_DOCUMENTATION_V6 = ipaddress.IPv6Network("3fff::/20")  # RFC 9637; absent from older Python 3.12 registries.
# Deprecated 6to4 relay anycast (RFC 7526); IANA lists it as not globally reachable.
_RELAY_ANYCAST_V4 = ipaddress.IPv4Network("192.88.99.0/24")


class EgressDenied(Exception):
    pass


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


def tunnel(left: socket.socket, right: socket.socket, *, timeout: float = 120, byte_cap: int = 16 * 1024**2) -> None:
    selector = selectors.DefaultSelector()
    selector.register(left, selectors.EVENT_READ, right)
    selector.register(right, selectors.EVENT_READ, left)
    deadline = time.monotonic() + timeout
    remaining = byte_cap
    try:
        while time.monotonic() < deadline and remaining > 0:
            for key, _ in selector.select(min(0.5, max(0, deadline - time.monotonic()))):
                source = key.fileobj
                if not isinstance(source, socket.socket):
                    raise EgressDenied("invalid_tunnel")
                data = source.recv(min(16_384, remaining))
                if not data:
                    return
                remaining -= len(data)
                key.data.sendall(data)
    finally:
        selector.close()


class _Gateway(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    block_on_close = False
    allowed_hosts: frozenset[str]
    audit: deque[tuple[str, str]]
    admission: threading.BoundedSemaphore
    connections: set[socket.socket]
    connection_lock: threading.Lock
    closing: threading.Event

    def process_request(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> None:
        if not isinstance(request, socket.socket):
            raise EgressDenied("stream_socket_required")
        if self.closing.is_set() or not self.admission.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.admission.release()
            request.close()
            raise


class _Connect(socketserver.BaseRequestHandler):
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
                self.request.settimeout(5)
                upstream.settimeout(5)
                upstream.sendall(hello)
                tunnel(self.request, upstream)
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
    def __init__(self, directory: Path, allowed_hosts: frozenset[str]) -> None:
        if not allowed_hosts or not allowed_hosts.issubset({"api.anthropic.com", "claude.ai", "platform.claude.com"}):
            raise EgressDenied("unknown_provider_allowlist")
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        self.path = directory / "connect.sock"
        self.server = _Gateway(str(self.path), _Connect)
        self.server.allowed_hosts = allowed_hosts
        self.server.audit = deque(maxlen=256)
        self.server.admission = threading.BoundedSemaphore(8)
        self.server.connections = set()
        self.server.connection_lock = threading.Lock()
        self.server.closing = threading.Event()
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
