import shutil
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "src"))

import zen_guard  # noqa: E402


class Saved:
    def __init__(self):
        self.states = []

    def __call__(self, state):
        self.states.append(state)


def reset_poll(state):
    zen_guard._stuck_poll_at = 0.0
    return state


def test_database_rows_include_idle_timestamp_and_filters():
    tmp = HERE / "tmp" / f"test-stuck-{int(time.time() * 1000)}"
    tmp.mkdir(parents=True, exist_ok=True)
    db = tmp / "opencode.db"
    now_ms = int(time.time() * 1000)
    try:
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE session_message (session_id TEXT, seq INTEGER, type TEXT, time_created INTEGER, data TEXT)")
        con.execute("CREATE TABLE session_v2 (id TEXT, time_archived INTEGER)")
        rows = [
            ("ses_stuck", 1, "user", now_ms - 15_000, '{"text":"hi"}'),
            ("ses_stuck", 2, "idle", now_ms - 10_000, '{"error":{"type":"provider.free-limit"}}'),
            ("ses_done", 1, "idle", now_ms - 20_000, '{"error":{"type":"provider.free-limit"}}'),
            ("ses_done", 2, "user", now_ms - 5_000, '{"text":"continue"}'),
            ("ses_other", 1, "idle", now_ms - 9_000, '{"outcome":"succeeded"}'),
            ("ses_arch", 1, "idle", now_ms - 8_000, '{"error":{"type":"provider.free-limit"}}'),
            ("ses_mid", 1, "idle", now_ms - 600_000, '{"error":{"type":"provider.free-limit"}}'),
            ("ses_old", 1, "idle", now_ms - 4_000_000, '{"error":{"type":"provider.free-limit"}}'),
        ]
        con.executemany("INSERT INTO session_message VALUES (?,?,?,?,?)", rows)
        con.executemany("INSERT INTO session_v2 VALUES (?,?)", [
            ("ses_stuck", None), ("ses_done", None), ("ses_other", None),
            ("ses_arch", now_ms), ("ses_mid", None), ("ses_old", None),
        ])
        con.commit()
        con.close()

        old_db, old_stale, old_move = zen_guard.opencode_db_path, zen_guard._stale_chats, zen_guard._chat_move_enabled
        try:
            zen_guard.opencode_db_path = lambda: db
            zen_guard._stale_chats = lambda sids, now=None: set()
            zen_guard._chat_move_enabled = lambda: False
            detail = dict(zen_guard._stuck_session_rows())
            assert set(detail) == {"ses_stuck", "ses_mid"}, detail
            assert detail["ses_stuck"] == now_ms - 10_000, detail
            assert set(zen_guard._stuck_sessions()) == {"ses_stuck", "ses_mid"}
            assert zen_guard._stuck_sessions(max_age=180, min_age=0) == ["ses_stuck"]
        finally:
            zen_guard.opencode_db_path, zen_guard._stale_chats, zen_guard._chat_move_enabled = old_db, old_stale, old_move
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_poll_detects_silent_wall_once_and_throttles():
    now = 2_000_000_000
    idle = (now - 300) * 1000
    rows = [("ses_silent", idle)]
    calls = {"rows": 0}
    saved = Saved()
    old_rows, old_save, old_test = zen_guard._stuck_session_rows, zen_guard._save_state, None
    import ip_probe
    old_test = ip_probe.test_chats
    try:
        def fake_rows(max_age=zen_guard.STUCK_LOOKBACK, min_age=0):
            calls["rows"] += 1
            return list(rows)

        zen_guard._stuck_session_rows = fake_rows
        zen_guard._save_state = saved
        ip_probe.test_chats = lambda: []

        state = reset_poll({})
        assert zen_guard._poll_stuck_sessions(state, now) == ["ses_silent"]
        assert state["stuck_seen"] == {"ses_silent": idle}
        assert len(saved.states) == 1

        # Throttled for STUCK_POLL_SECONDS.
        assert zen_guard._poll_stuck_sessions(state, now + 5) == []
        assert calls["rows"] == 1

        # Same idle row later: remembered, not acted on again.
        assert zen_guard._poll_stuck_sessions(state, now + zen_guard.STUCK_POLL_SECONDS) == []
        assert calls["rows"] == 2
        assert len(saved.states) == 1
    finally:
        zen_guard._stuck_session_rows, zen_guard._save_state = old_rows, old_save
        ip_probe.test_chats = old_test


def test_poll_skips_pending_known_test_and_resumed_chats():
    now = 2_100_000_000
    idle = (now - 200) * 1000
    rows = [("ses_pending", idle), ("ses_known", idle), ("ses_ours", idle),
            ("ses_resumed_after", idle), ("ses_resumed_grace", idle),
            ("ses_fast_fail", idle), ("ses_fresh", idle)]
    saved = Saved()
    old_rows, old_save = zen_guard._stuck_session_rows, zen_guard._save_state
    import ip_probe
    old_test = ip_probe.test_chats
    try:
        zen_guard._stuck_session_rows = lambda max_age=zen_guard.STUCK_LOOKBACK, min_age=0: list(rows)
        zen_guard._save_state = saved
        ip_probe.test_chats = lambda: ["ses_ours"]
        state = reset_poll({
            "pending": {"ses_pending": now},
            "resumed": {
                "ses_resumed_after": idle / 1000 + 5,
                "ses_resumed_grace": idle / 1000 - 0.2,
                # A failed continue can write its new idle row about a second after launching.
                "ses_fast_fail": idle / 1000 - 1.0,
            },
        })
        out = zen_guard._poll_stuck_sessions(state, now, known=["ses_known"])
        assert out == ["ses_fast_fail", "ses_fresh"], out
        # Every current idle row is remembered, including the skipped ones.
        for sid in ("ses_pending", "ses_known", "ses_resumed_after", "ses_resumed_grace",
                    "ses_fast_fail", "ses_fresh"):
            assert state["stuck_seen"][sid] == idle, (sid, state["stuck_seen"])
        assert "ses_ours" not in state["stuck_seen"]
    finally:
        zen_guard._stuck_session_rows, zen_guard._save_state = old_rows, old_save
        ip_probe.test_chats = old_test


def test_poll_detects_new_failure_after_resume_but_not_old_one():
    now = 2_200_000_000
    idle1 = (now - 300) * 1000
    idle2 = idle1 + 60_000
    saved = Saved()
    old_rows, old_save = zen_guard._stuck_session_rows, zen_guard._save_state
    import ip_probe
    old_test = ip_probe.test_chats
    try:
        current = {"rows": [("ses_chat", idle1)]}
        zen_guard._stuck_session_rows = lambda max_age=zen_guard.STUCK_LOOKBACK, min_age=0: list(current["rows"])
        zen_guard._save_state = saved
        ip_probe.test_chats = lambda: []
        state = reset_poll({"resumed": {"ses_chat": idle1 / 1000 + 10}})
        assert zen_guard._poll_stuck_sessions(state, now) == []
        # A later failed run (new idle row well after the resume) is acted on again.
        current["rows"] = [("ses_chat", idle2)]
        zen_guard._stuck_poll_at = 0.0
        assert zen_guard._poll_stuck_sessions(state, now + 15) == ["ses_chat"]
        assert state["stuck_seen"]["ses_chat"] == idle2
    finally:
        zen_guard._stuck_session_rows, zen_guard._save_state = old_rows, old_save
        ip_probe.test_chats = old_test


def test_log_wall_line_before_resume_is_ignored_but_newer_one_is_kept():
    tmp = Path(__file__).resolve().parent / "tmp" / f"test-wall-ts-{int(time.time() * 1000)}"
    tmp.mkdir(parents=True, exist_ok=True)
    log = tmp / "opencode.log"
    old_log, old_save = zen_guard.OPENCODE_LOG_FILE, zen_guard._save_state
    try:
        zen_guard.OPENCODE_LOG_FILE, zen_guard._save_state = log, (lambda state: None)
        base = "timestamp=2026-12-22T20:13:41.058Z level=ERROR run=x message=\"Failed to drain Session\" " \
               "sessionID=ses_chat cause=\"provider.free-limit\"\n"
        log.write_text(base, encoding="utf-8")
        state = {"offset": 0, "resumed": {"ses_chat": zen_guard._log_line_epoch(base)}}
        assert zen_guard._read_new_log_bytes(state) == (False, []), state
        newer = "timestamp=2026-12-22T20:14:00.000Z level=ERROR run=x message=\"Failed to drain Session\" " \
                "sessionID=ses_chat cause=\"provider.free-limit\"\n"
        with log.open("a", encoding="utf-8") as fh:
            fh.write(newer)
        wall, sids = zen_guard._read_new_log_bytes(state)
        assert wall is True and sids == ["ses_chat"], (wall, sids, state)
    finally:
        zen_guard.OPENCODE_LOG_FILE, zen_guard._save_state = old_log, old_save
        shutil = __import__("shutil")
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_database_rows_include_idle_timestamp_and_filters()
    test_poll_detects_silent_wall_once_and_throttles()
    test_poll_skips_pending_known_test_and_resumed_chats()
    test_poll_detects_new_failure_after_resume_but_not_old_one()
    test_log_wall_line_before_resume_is_ignored_but_newer_one_is_kept()
    print("spyhop silent-wall database poll tests passed")
