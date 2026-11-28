"""Version profiles: the 2.31 build token and which versions send X2/Y2.

Reference: GServer-v2 gs2lib IUtil.cpp:107 (CLVER_2_31 = "GNW28015") and
PlayerProps.cpp (case X2: "Location, in pixels, of the player on the level in
2.30+ clients"). The server accepts X or X2 on any version, so the choice
follows what the real client of that version sends.
"""
import pytest

from pyreborn import client_state as cs
from pyreborn.protocol import VERSIONS, ClientType


def test_231_profile():
    v = VERSIONS["2.31"]
    assert v.protocol_string == "GNW28015"
    assert v.client_type is ClientType.TYPE_CLIENT3
    assert v.encryption_gen == 5
    assert not v.sends_build


@pytest.mark.parametrize("version,pixels", [
    ("1.411", False), ("2.17", False), ("2.21", False), ("2.22", False),
    ("2.31", True), ("2.3", True), ("2.30", True), ("2.151", False),
    ("6.037", True), ("6.037_linux", True),
])
def test_pixel_props_by_version(version, pixels):
    assert cs._sends_pixel_props(version) is pixels


def test_session_state_231_uses_pixel_props():
    assert cs.SessionState("2.31").use_pixel_props is True
    assert cs.SessionState("2.22").use_pixel_props is False
    assert cs.SessionState("2.31").original_flow is False
