import contextlib
import json
import shutil
import sys
import time
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "src"))

import auto_resume  # noqa: E402
import ip_probe  # noqa: E402
import zen_guard  # noqa: E402


@contextlib.contextmanager
def sandbox():
    """Keep every write (guard log, heartbeat, settings, retry file, probe state) inside the room."""
    tmp = HERE / "tmp" / f"test-keep-continue-{time.time_ns()}"
    tmp.mkdir(parents=True, exist_ok=True)
    saved = {
        "GUARD_LOG_FILE": zen_guard.GUARD_LOG_FILE,
        "HEARTBEAT_FILE": zen_guard.HEARTBEAT_FILE,
        "SETTINGS_FILE": zen_guard.SETTINGS_FILE,
        "RETRY_FILE": auto_resume.RETRY_FILE,
        "test_chats": ip_probe.test_chats,
        "archived": zen_guard._archived_chats,
        "stale": zen_guard._stale_chats,
        "probe_model": zen_guard._probe_model,
        "save_state": zen_guard._save_state,
        "egress_mode": zen_guard._egress_mode,
        "agent_exits": sys.modules.get("agent_exits"),
    }
    zen_guard.GUARD_LOG_FILE = tmp / "guard.log"
    zen_guard.HEARTBEAT_FILE = tmp / "heartbeat.txt"
    zen_guard.SETTINGS_FILE = tmp / "app_settings.json"
    zen_guard.SETTINGS_FILE.write_text(json.dumps({"test_ip_first": True}), encoding="utf-8")
    auto_resume.RETRY_FILE = tmp / "retry.json"
    ip_probe.test_chats = lambda: []
    zen_guard._archived_chats = lambda sids: set()
    zen_guard._stale_chats = lambda sids, now=None: set()
    zen_guard._probe_model = lambda sids: "test/model"
    zen_guard._save_state = lambda state: None
    zen_guard._egress_mode = lambda: "warp"
    try:
        yield tmp
    finally:
        zen_guard.GUARD_LOG_FILE = saved["GUARD_LOG_FILE"]
        zen_guard.HEARTBEAT_FILE = saved["HEARTBEAT_FILE"]
        zen_guard.SETTINGS_FILE = saved["SETTINGS_FILE"]
        auto_resume.RETRY_FILE = saved["RETRY_FILE"]
        ip_probe.test_chats = saved["test_chats"]
        zen_guard._archived_chats = saved["archived"]
        zen_guard._stale_chats = saved["stale"]
        zen_guard._probe_model = saved["probe_model"]
        zen_guard._save_state = saved["save_state"]
        zen_guard._egress_mode = saved["egress_mode"]
        if saved["agent_exits"] is None:
            sys.modules.pop("agent_exits", None)
        else:
            sys.modules["agent_exits"] = saved["agent_exits"]
        shutil.rmtree(tmp, ignore_errors=True)


@contextlib.contextmanager
def fake_auto_resume(resume_fn, enabled=True):
    saved = {
        "resume": auto_resume.resume_active_session,
        "enabled": auto_resume.is_auto_resume_enabled,
        "clear": auto_resume.clear_opencode_free_limit,
    }
    auto_resume.resume_active_session = resume_fn
    auto_resume.is_auto_resume_enabled = lambda: enabled
    auto_resume.clear_opencode_free_limit = lambda: 0
    try:
        yield
    finally:
        auto_resume.resume_active_session = saved["resume"]
        auto_resume.is_auto_resume_enabled = saved["enabled"]
        auto_resume.clear_opencode_free_limit = saved["clear"]


def fake_exits(**overrides):
    mod = types.ModuleType("agent_exits")
    mod.exits_active = lambda: True
    mod.has_session_exit = lambda sid: True
    mod.daemon_healthy = lambda timeout: True
    mod.ensure_daemon = lambda timeout: True
    mod.rotate_session = lambda sid, reason: {"ok": True, "port": 51234, "ip": "2a09::1", "rotations": 1}
    for key, value in overrides.items():
        setattr(mod, key, value)
    return mod


def test_test_ip_first_tolerates_old_and_broken_probe_scripts():
    with sandbox():
        calls = {"old": 0, "new": 0}

        def old_check_ip(model, ip="", wait=30, on_tick=None):
            calls["old"] += 1
            return "works", ""

        saved = ip_probe.check_ip
        try:
            ip_probe.check_ip = old_check_ip
            verdict = zen_guard._test_ip_first({}, ["ses_a"], standalone=True, proxy_port=51234, ip="2a09::1")
            assert verdict == "unknown", verdict
            assert calls["old"] == 0, calls
            assert "IP test script is older than the guard" in zen_guard.GUARD_LOG_FILE.read_text(encoding="utf-8")

            def broken_check_ip(model, ip="", wait=30, on_tick=None, standalone=False, proxy_port=None):
                calls["new"] += 1
                raise RuntimeError("probe crashed")

            ip_probe.check_ip = broken_check_ip
            verdict = zen_guard._test_ip_first({}, ["ses_a"], standalone=False, ip="2a09::1")
            assert verdict == "unknown", verdict
            assert calls["new"] == 1, calls
            assert "couldn't test the new IP (probe crashed)" in zen_guard.GUARD_LOG_FILE.read_text(encoding="utf-8")

            seen = {}

            def good_check_ip(model, ip="", wait=30, on_tick=None, standalone=False, proxy_port=None):
                seen.update(model=model, ip=ip, standalone=standalone, proxy_port=proxy_port)
                return "works", ""

            ip_probe.check_ip = good_check_ip
            verdict = zen_guard._test_ip_first({}, ["ses_a"], standalone=True, proxy_port=51234, ip="2a09::1")
            assert verdict == "works", verdict
            assert seen == {"model": "test/model", "ip": "2a09::1", "standalone": True, "proxy_port": 51234}, seen
        finally:
            ip_probe.check_ip = saved


def test_resume_active_session_falls_back_for_old_script_signature():
    with sandbox():
        calls = []

        def old_resume(session_ids=None):
            calls.append(list(session_ids or []))
            return True, "old script ok"

        with fake_auto_resume(old_resume):
            ok, msg = zen_guard._resume_active_session(["ses_a"], standalone=True)
        assert ok is True and msg == "old script ok", (ok, msg)
        assert calls == [["ses_a"]], calls


def test_resume_via_exit_daemon_down_still_sends_continue():
    with sandbox():
        sys.modules["agent_exits"] = fake_exits(ensure_daemon=lambda timeout: False)
        calls = []

        def resume(session_ids=None, standalone=None):
            calls.append((list(session_ids or []), standalone))
            return True, "started 'continue' for 1 chat"

        state = {}
        with fake_auto_resume(resume):
            ok = zen_guard._resume_via_exit(state, "ses_exit", 1_000)
        assert ok is True, ok
        assert calls == [(["ses_exit"], True)], calls
        assert "ses_exit" not in state.get("pending", {}), state
        assert "ses_exit" in state.get("resumed", {}), state
        log = zen_guard.GUARD_LOG_FILE.read_text(encoding="utf-8")
        assert "per-session exits daemon isn't running — sending 'continue' anyway" in log, log


def test_resume_via_exit_rotate_failure_still_sends_continue():
    with sandbox():
        sys.modules["agent_exits"] = fake_exits(
            rotate_session=lambda sid, reason: {"ok": False, "error": "no exit"})
        calls = []

        def resume(session_ids=None, standalone=None):
            calls.append((list(session_ids or []), standalone))
            return True, "started 'continue' for 1 chat"

        state = {}
        with fake_auto_resume(resume):
            ok = zen_guard._resume_via_exit(state, "ses_exit", 1_000)
        assert ok is True, ok
        assert calls == [(["ses_exit"], True)], calls
        log = zen_guard.GUARD_LOG_FILE.read_text(encoding="utf-8")
        assert "couldn't rotate its own WARP exit (no exit) — sending 'continue' anyway" in log, log


def test_resume_via_exit_test_ip_crash_still_sends_through_exit():
    with sandbox():
        sys.modules["agent_exits"] = fake_exits()
        calls = []
        saved_check = ip_probe.check_ip

        def crash(model, ip="", wait=30, on_tick=None, standalone=False, proxy_port=None):
            raise RuntimeError("check_ip() got an unexpected keyword argument 'standalone'")

        def resume(session_ids=None, standalone=None):
            calls.append((list(session_ids or []), standalone))
            return True, "started 'continue' for 1 chat"

        state = {}
        ip_probe.check_ip = crash
        try:
            with fake_auto_resume(resume):
                ok = zen_guard._resume_via_exit(state, "ses_exit", 1_000)
        finally:
            ip_probe.check_ip = saved_check
        assert ok is True, ok
        assert calls == [(["ses_exit"], True)], calls
        assert "ses_exit" not in state.get("pending", {}), state
        log = zen_guard.GUARD_LOG_FILE.read_text(encoding="utf-8")
        assert "couldn't test the new IP" in log and "'continue' sent through its own exit" in log, log


def test_resume_via_exit_all_spent_falls_back_to_continue():
    with sandbox():
        rotations = {"n": 0}

        def rotate(sid, reason):
            rotations["n"] += 1
            return {"ok": True, "port": 51234, "ip": f"2a09::{rotations['n']}", "rotations": rotations["n"]}

        sys.modules["agent_exits"] = fake_exits(rotate_session=rotate)
        calls = []

        def resume(session_ids=None, standalone=None):
            calls.append((list(session_ids or []), standalone))
            return True, "started 'continue' for 1 chat"

        old_test = zen_guard._test_ip_first
        zen_guard._test_ip_first = lambda *args, **kwargs: "spent"
        state = {}
        try:
            with fake_auto_resume(resume):
                ok = zen_guard._resume_via_exit(state, "ses_exit", 1_000)
        finally:
            zen_guard._test_ip_first = old_test
        assert ok is True, ok
        assert rotations["n"] == zen_guard.EXIT_WALL_TRIES, rotations
        assert calls == [(["ses_exit"], True)], calls
        assert "ses_exit" not in state.get("pending", {}), state


def test_resume_via_exit_resume_failure_falls_back_to_continue():
    with sandbox():
        sys.modules["agent_exits"] = fake_exits()
        calls = []

        def resume(session_ids=None, standalone=None):
            calls.append((list(session_ids or []), standalone))
            if len(calls) == 1:
                return False, "CLI didn't start"
            return True, "started 'continue' for 1 chat"

        state = {}
        with fake_auto_resume(resume):
            ok = zen_guard._resume_via_exit(state, "ses_exit", 1_000)
        assert ok is True, ok
        assert calls == [(["ses_exit"], True), (["ses_exit"], True)], calls
        assert "ses_exit" not in state.get("pending", {}), state
        log = zen_guard.GUARD_LOG_FILE.read_text(encoding="utf-8")
        assert "that exit didn't start 'continue' — sending 'continue' anyway" in log, log


def test_handle_session_exits_keeps_failed_exit_in_shared_lane():
    with sandbox():
        sys.modules["agent_exits"] = fake_exits(
            has_session_exit=lambda sid: sid == "ses_exit",
            rotate_session=lambda sid, reason: {"ok": False, "error": "no exit"})
        calls = []

        def resume(session_ids=None, standalone=None):
            calls.append(list(session_ids or []))
            return False, "OpenCode CLI not found"

        with fake_auto_resume(resume):
            state = {}
            sessions, handled = zen_guard._handle_session_exits(
                state, 1_000, ["ses_exit", "ses_shared"])
        assert handled is True, handled
        assert sessions == ["ses_shared", "ses_exit"], sessions
        assert "ses_exit" in state.get("pending", {}), state
        assert calls == [["ses_exit"]], calls


def test_rotate_failure_retries_continue_for_waiting_chat():
    with sandbox():
        calls = []

        def resume(session_ids=None, standalone=None):
            calls.append((list(session_ids or []), standalone))
            return True, "started 'continue' for 1 chat"

        state = {"pending": {"ses_a": 1_000}, "continue_retry_at": 0}
        old_rotate = zen_guard._rotate_connection
        zen_guard._rotate_connection = lambda *args, **kwargs: None
        try:
            with fake_auto_resume(resume):
                zen_guard._rotate(state, None)
        finally:
            zen_guard._rotate_connection = old_rotate
        assert calls == [(["ses_a"], True)], calls
        assert state.get("pending") == {}, state
        log = zen_guard.GUARD_LOG_FILE.read_text(encoding="utf-8")
        assert "no fresh IP yet — sending 'continue' again to 1 waiting chat(s)" in log, log


def test_pending_retry_cadence_and_failed_verification_retry():
    with sandbox():
        calls = []

        def resume(session_ids=None, standalone=None):
            calls.append((list(session_ids or []), standalone))
            return True, "started 'continue' for 1 chat"

        now = int(time.time())
        state = {"pending": {"ses_a": now - 300}, "resumed": {}, "last_ok_hop": now - 400}
        with fake_auto_resume(resume):
            assert zen_guard._retry_pending_continues(state, now) is True
            assert calls == [(["ses_a"], True)], calls
            assert state.get("pending") == {}, state

            # A retry row that failed verification puts the chat back on the waiting list. Even though its
            # resumed timestamp is newer than the last new IP, the direct retry lane sends it again.
            state["pending"]["ses_a"] = now
            assert zen_guard._retry_pending_continues(state, now + 10) is False
            assert calls == [(["ses_a"], True)], calls
            assert zen_guard._retry_pending_continues(state, now + zen_guard.CONTINUE_RETRY_SECONDS + 1) is True
            assert calls == [(["ses_a"], True), (["ses_a"], True)], calls

            # A failed launch stays pending so the next cadence tick tries again.
            state["pending"]["ses_a"] = now + 200
            state["continue_retry_at"] = now + 200 - zen_guard.CONTINUE_RETRY_SECONDS - 1

            def fail(session_ids=None, standalone=None):
                calls.append((list(session_ids or []), standalone))
                return False, "CLI missing"

            auto_resume.resume_active_session = fail
            assert zen_guard._retry_pending_continues(state, now + 200) is True
            assert "ses_a" in state.get("pending", {}), state


def test_collect_retries_then_keeps_sending_without_new_ip():
    with sandbox():
        auto_resume.RETRY_FILE.write_text(json.dumps({"ses_a": 1045.0}), encoding="utf-8")
        calls = []

        def resume(session_ids=None, standalone=None):
            calls.append(list(session_ids or []))
            return True, "started 'continue' for 1 chat"

        state = {"pending": {}, "resumed": {"ses_a": 1000.0}, "last_ok_hop": 900.0,
                 "continue_retry_at": 1000.0}
        with fake_auto_resume(resume):
            zen_guard._collect_retries(state, 1046)
            assert "ses_a" in state.get("pending", {}), state
            assert zen_guard._retry_pending_continues(state, 1061) is True
        assert calls == [["ses_a"]], calls
        assert state.get("pending") == {}, state


if __name__ == "__main__":
    test_test_ip_first_tolerates_old_and_broken_probe_scripts()
    test_resume_active_session_falls_back_for_old_script_signature()
    test_resume_via_exit_daemon_down_still_sends_continue()
    test_resume_via_exit_rotate_failure_still_sends_continue()
    test_resume_via_exit_test_ip_crash_still_sends_through_exit()
    test_resume_via_exit_all_spent_falls_back_to_continue()
    test_resume_via_exit_resume_failure_falls_back_to_continue()
    test_handle_session_exits_keeps_failed_exit_in_shared_lane()
    test_rotate_failure_retries_continue_for_waiting_chat()
    test_pending_retry_cadence_and_failed_verification_retry()
    test_collect_retries_then_keeps_sending_without_new_ip()
    print("spyhop keep-continue regression tests passed")
