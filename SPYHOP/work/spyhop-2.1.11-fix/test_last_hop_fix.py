import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

import spyhop_app  # noqa: E402


def test_effective_last_hop_uses_verified_exit_rotation():
    guard = {"last_hop": 800}
    exits = {
        "agents": {
            "session:used": {
                "status": "verified",
                "ip": "2a09:1::1",
                "prefix": "2a09:1::/64",
                "created": 500,
                "last_rotation": 1015.5,
            },
            "session:starting": {
                "status": "candidate",
                "ip": "",
                "created": 2000,
                "last_rotation": 2000,
            },
            "session:verified-without-address": {
                "status": "verified",
                "ip": "",
                "prefix": "",
                "created": 3000,
                "last_rotation": 3000,
            },
        }
    }
    assert spyhop_app.effective_last_hop(guard, exits) == 1015.5
    assert spyhop_app.effective_last_hop({"last_hop": 1200}, exits) == 1200
    assert spyhop_app.effective_last_hop({"last_hop": 0}, {"agents": {}}) == 0


def test_effective_last_hop_picks_newest_verified_and_handles_bad_records():
    exits = {
        "agents": {
            "session:older": {
                "status": "verified", "ip": "a", "prefix": "p",
                "created": 400, "last_rotation": 700,
            },
            "session:newer": {
                "status": "verified", "ip": "a", "prefix": "p",
                "created": 600, "last_rotation": 950.75,
            },
            "session:created-only": {
                "status": "verified", "ip": "a", "prefix": "p",
                "created": 800,
            },
            "session:retired": {
                "status": "retired", "ip": "a", "prefix": "p",
                "created": 2000, "last_rotation": 2000,
            },
            "session:bad-time": {
                "status": "verified", "ip": "a", "prefix": "p",
                "created": "soon", "last_rotation": "later",
            },
            "session:not-a-dict": "nope",
        }
    }
    assert spyhop_app.effective_last_hop({"last_hop": 500}, exits) == 950.75
    # A missing rotation falls back to when that verified exit was created.
    created_only = {"agents": {"session:x": {
        "status": "verified", "ip": "a", "prefix": "p", "created": 850,
    }}}
    assert spyhop_app.effective_last_hop({"last_hop": 500}, created_only) == 850
    # Malformed or missing state must never crash the health computation.
    for bad in (None, {}, {"agents": None}, {"agents": []}, {"agents": {"x": {}}}):
        assert spyhop_app.effective_last_hop({"last_hop": 123}, bad) == 123
    for bad_guard in ({"last_hop": "bad"}, {"last_hop": None}, {}):
        assert spyhop_app.effective_last_hop(bad_guard, exits) == 950.75


def test_incident_finishes_after_per_session_exit_rotation():
    inc = {"phase": "none", "id": 0}
    wall = 1000.0
    # A wall arrives while guard/state.json's last_hop is stale at 800.
    inc = spyhop_app.step_incident(
        inc, 1010.0, active=True, rotating=False, last_wall=wall, last_hop=800.0,
        guard_failed=0, backoff_until=0,
    )
    assert inc["phase"] == "fixing", inc
    # agent_exits rotated and verified a new exit at 1015.5; exits/state.json
    # drives effective_last_hop even though guard/state.json still says 800.
    exits = {"agents": {"session:x": {
        "status": "verified", "ip": "2a09:1::2", "prefix": "2a09:1::/64",
        "created": 500.0, "last_rotation": 1015.5,
    }}}
    hop = spyhop_app.effective_last_hop({"last_hop": 800}, exits)
    inc = spyhop_app.step_incident(
        inc, 1020.0, active=True, rotating=False, last_wall=wall, last_hop=hop,
        guard_failed=0, backoff_until=0,
    )
    assert inc["phase"] == "checking", inc
    inc = spyhop_app.step_incident(
        inc, 1080.0, active=True, rotating=False, last_wall=wall, last_hop=hop,
        guard_failed=0, backoff_until=0,
    )
    assert inc["phase"] == "done", inc
    assert abs(inc["took"] - 15.5) < 1e-6, inc


if __name__ == "__main__":
    test_effective_last_hop_uses_verified_exit_rotation()
    test_effective_last_hop_picks_newest_verified_and_handles_bad_records()
    test_incident_finishes_after_per_session_exit_rotation()
    print("spyhop incident regression tests passed")
