"""A TUI/Wing lease idle past the window is released like a Desktop one.

A chat switch (``session.resume`` of another chat) on the same connection attaches the new session but
never detaches the old one: its transport stays live, so TTL/LRU reaping never applies. The idle-lease
release must therefore not depend on ``track_liveness`` (set for Desktop only), or the old chat stays
fenced against every other surface (``runtime_coordination_required``). Exclusivity is kept: only idle
leases are released; a running record keeps its lease.
"""

from __future__ import annotations

from hermes_cli.active_sessions import try_acquire_active_session
from tests.tui_gateway.test_idle_desktop_lease_release import _desktop_record, _held, resident  # noqa: F401
from tui_gateway import server


def _tui_record(key: str, **extra) -> dict:
    return {**_desktop_record(key), "source": "tui", **extra}


def test_idle_tui_lease_is_released_and_running_one_kept(resident):  # noqa: F811
    idle = resident("switched-away", _tui_record("stored-tui-idle"))
    resident("mid-turn", _tui_record("stored-tui-busy", running=True))
    assert _held() == ["stored-tui-busy", "stored-tui-idle"]
    assert not getattr(idle["active_session_lease"], "track_liveness", False)

    server._reap_idle_sessions()

    other, refusal = try_acquire_active_session(session_id="stored-tui-idle", surface="telegram", config={})
    try:
        assert refusal is None
        assert server._sessions.get("switched-away") is idle
    finally:
        if other is not None:
            other.release()
    assert _held() == ["stored-tui-busy"]


def test_recently_active_tui_lease_is_kept(resident):  # noqa: F811
    import time
    resident("fresh", _tui_record("stored-tui-fresh", last_active=time.time() - 60))
    server._reap_idle_sessions()
    assert _held() == ["stored-tui-fresh"]
