"""UDP socket pump for a :class:`reborn_protocol.link3d.Link3D`.

One call, :meth:`UdpTransport.step`, reads every waiting datagram, hands the
ones from the server to the link, then sends what the link has queued. A
render loop or a test drives it; there are no threads. The clock is injected
(monotonic seconds) so tests need no real time.
"""
from __future__ import annotations

import socket
import time
from typing import Callable, Optional, Tuple

from reborn_protocol.link3d import Link3D
from reborn_protocol.link3d.limits import MAX_DATAGRAM_BYTES

#: Datagrams read per step, so a flood cannot starve the caller's loop.
MAX_READS_PER_STEP = 256


class UdpTransport:
    """Pumps one link over one non-blocking UDP socket.

    The host is resolved once, in the constructor (IPv4 or IPv6; an IPv4 address wins when a
    name has both, so a dual-stack ``localhost`` keeps working). Datagrams from any
    other address are counted in ``foreign`` and dropped before the link sees
    them.
    """

    def __init__(self, link: Link3D, host: str, port: int, *,
                 clock: Callable[[], float] = time.monotonic,
                 sock: Optional[socket.socket] = None) -> None:
        self.link = link
        self.clock = clock
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_DGRAM)
        if sock is not None:
            infos = [i for i in infos if i[0] == sock.family] or infos
        infos.sort(key=lambda i: i[0] != socket.AF_INET)
        family, _type, _proto, _name, sockaddr = infos[0]
        self._sockaddr = sockaddr           # what sendto needs (four fields for IPv6)
        self.server: Tuple[str, int] = tuple(sockaddr[:2])  # type: ignore[assignment]
        self._owns_socket = sock is None
        self.sock = sock if sock is not None else socket.socket(family, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        self.foreign = 0
        self.received = 0
        self.sent = 0
        self.send_errors = 0
        self.started = False

    def start(self, now: Optional[float] = None) -> None:
        """Queue the first handshake packet (sent by the next :meth:`step`)."""
        if not self.started:
            self.started = True
            self.link.start(self.clock() if now is None else now)

    def step(self, now: Optional[float] = None) -> int:
        """Receive, run the link's timers, send. Returns the datagrams read from the server."""
        now = self.clock() if now is None else now
        got = 0
        for _ in range(MAX_READS_PER_STEP):
            try:
                data, addr = self.sock.recvfrom(MAX_DATAGRAM_BYTES + 1)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:  # e.g. an ICMP refusal surfacing on some platforms
                break
            if tuple(addr[:2]) != self.server:
                self.foreign += 1
                continue
            got += 1
            self.received += 1
            self.link.datagram_received(data, now)
        for datagram in self.link.poll(now):
            try:
                self.sock.sendto(datagram, self._sockaddr)
                self.sent += 1
            except OSError:
                self.send_errors += 1
        return got

    def close(self) -> None:
        """Send the link's disconnect (if connected), then close the socket if we made it."""
        self.link.disconnect()
        for datagram in self.link.poll(self.clock()):
            try:
                self.sock.sendto(datagram, self._sockaddr)
            except OSError:
                pass
        if self._owns_socket:
            self.sock.close()
