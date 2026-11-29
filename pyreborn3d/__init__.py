"""Headless client for the 3D game link: UDP transport, world model, session.

Built on ``reborn_protocol.link3d`` (the sans-IO link) and pyReborn's normal
``Client`` for the TCP side. Nothing here imports pygame or any other
graphics library, so a renderer can sit on top of :class:`World` later.
"""
from .session import Session3D
from .transport import UdpTransport
from .world import World, WorldChange, WorldObject

__all__ = ["Session3D", "UdpTransport", "World", "WorldChange", "WorldObject"]
