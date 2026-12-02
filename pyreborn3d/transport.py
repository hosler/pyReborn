"""UDP socket pump for a :class:`reborn_protocol.link3d.Link3D`.

One call, :meth:`UdpTransport.step`, reads every waiting datagram, hands the
ones from the server to the link, then sends what the link has queued. A
render loop or a test drives it; there are no threads. The clock is injected
(monotonic seconds) so tests need no real time.
"""
from __future__ import annotations

import socket
import time
from typing import Callable, Dict, Optional, Tuple

from reborn_protocol.link3d import Link3D
from reborn_protocol.link3d.bitstream import BitReader, DecodeError
from reborn_protocol.link3d.limits import MAX_DATAGRAM_BYTES
from reborn_protocol.link3d.packets import read_header

#: Datagrams read per step, so a flood cannot starve the caller's loop.
MAX_READS_PER_STEP = 256
#: Round-trip samples are smoothed with this weight for the newest (the usual 1/8).
RTT_GAIN = 0.125
#: A sent packet is matched to an acknowledgement for this long at most (the 9-bit numbers wrap).
RTT_MATCH_S = 5.0


class RoundTrip:
    """The link's round trip, measured from packet headers alone: the time from sending a data packet to the
    first server packet that acknowledges its sequence number (that includes the server's own send pacing,
    which a refused step's overshoot includes too). ``value`` is the smoothed figure, None before a sample."""

    def __init__(self) -> None:
        self.value: Optional[float] = None
        self._sent: Dict[int, float] = {}        # 9-bit sequence -> when first sent

    @staticmethod
    def _header(data: bytes):
        try:
            return read_header(BitReader(data)) if data else None
        except DecodeError:
            return None

    def sent(self, data: bytes, now: float) -> None:
        h = self._header(data)
        if h is not None:
            self._sent.setdefault(h.seq, now)

    def received(self, data: bytes, now: float) -> None:
        h = self._header(data)
        if h is None:
            return
        at = self._sent.pop(h.ack, None)
        for seq in [s for s, t in self._sent.items() if now - t > RTT_MATCH_S]:
            del self._sent[seq]
        if at is None or not 0 <= now - at <= RTT_MATCH_S:
            return
        sample = now - at
        self.value = sample if self.value is None else self.value + RTT_GAIN * (sample - self.value)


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
        self.round_trip = RoundTrip()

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
            self.round_trip.received(data, now)
            self.link.datagram_received(data, now)
        for datagram in self.link.poll(now):
            try:
                self.sock.sendto(datagram, self._sockaddr)
                self.sent += 1
                self.round_trip.sent(datagram, now)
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
