"""spyhop Guard for Windows: watches OpenCode's log for quota walls and rotates /64."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

# Ensure local script and bundled directories are resolvable
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
_SCRIPTS = Path(os.environ.get("LOCALAPPDATA", "")) / "spyhop" / "scripts"
if _SCRIPTS.is_dir() and str(_SCRIPTS) not in sys.path:
    # Keep the bundled copy first: stale scripts in %LOCALAPPDATA% must not shadow this build.
    sys.path.append(str(_SCRIPTS))

import pacing
from spyhop_common import (
    DEST_DIR,
    EGRESS_EPOCH_FILE,
    GUARD_LOG_FILE,
    GUARD_STATE_FILE,
    MUTEX_GUARD,
    OPENCODE_LOG_FILE,
    SERVICE_PROXY_PORT,
    acquire_mutex,
    opencode_db_path,
    append_log,
    ensure_dirs,
    find_warp_cli,
    get_egress_v6,
    get_warp_local_v6,
    hop_once,
    bump_egress_epoch,
    keeper_pause_ctx,
    load_json,
    next_free_reset,
    normalize_v6_64,
    save_json_atomic,
    trace_via_socks,
    warp_path_leaking,
)

POLL_SECONDS = 5
COOLDOWN_SECONDS = 75
# If the limit comes back this soon after a new IP, that IP was already used up (shared addresses: WARP,
# Tor and proxy IPs are used by many people, and each one only has so many free messages per day).
# Then we look for the next address right away instead of waiting the normal cooldown, up to
# FAILED_HOPS_MAX in a row, and only then pause.
REWALL_SECONDS = 180
FAILED_HOPS_MAX = 15  # at busy hours most shared WARP /64s are already used up (seen: 7 in a row)
CUSTOM_RETRIES_MAX = 3  # pause paid proxy retries after repeated quota errors
HUNT_GAP_SECONDS = 12   # minimum gap between two quick tries (lets the 'continue' come back)
CONTINUE_RETRY_SECONDS = 60  # while no fresh IP can be found, keep sending 'continue' to waiting chats
BACKOFF_SECONDS = 3 * 60
TOR_TRIES = 4
HEARTBEAT_FILE = GUARD_LOG_FILE.parent / "heartbeat.txt"
KICK_FILE = GUARD_LOG_FILE.parent / "kick"   # written by the app's "Try now" / "Try Tor": end the pause now
RESCUE_FILE = GUARD_LOG_FILE.parent / "rescue"  # written by the app's "chats are stopped at the limit" fix
SETTINGS_FILE = DEST_DIR / "app_settings.json"  # read directly: the worker must not import the UI modules


def _heartbeat() -> None:
    """Cheap liveness signal the app checks: a running but hung guard stops writing this."""
    try:
        HEARTBEAT_FILE.write_text(str(int(time.time())), encoding="utf-8")
    except Exception:
        pass
MAX_HOP_TRIES = 8
BLACKLIST_MAX = 200
MAX_READ_BYTES = 50_000_000


def _default_state(offset: int = 0) -> dict:
    return {
        "blacklist": [],
        "offset": offset,
        "last_hop": 0,
        "hops": 0,
        "current": "",
        "pending": {},   # chats that hit the limit and still need a 'continue': {sessionID: first seen}
        "resumed": {},   # when each chat last got a 'continue' from us: {sessionID: time}
        "failed_hops": 0,   # new IPs that ran into the limit again almost immediately
        "backoff_until": 0, # while set, don't rotate: it would just loop
        "hop_counted": 0,   # last rotation already counted as a failed hop
        "backoff_logged": 0,
        "pause_started": 0, # when the current rotation pause began
        "day_key": 0,       # next_free_reset() of the free-limit day day_hops counts
        "day_hops": 0,      # new addresses tried since the last daily reset (for the "Used IPs" summary)
    }


def _count_new_ip(state: dict, now: float | None = None) -> None:
    """Count one more new address for today's summary. "Today" = since the last daily reset (~01:05 UTC)."""
    day = int(next_free_reset(now))
    if int(state.get("day_key", 0) or 0) != day:
        state["day_key"] = day
        state["day_hops"] = 0
    state["day_hops"] = int(state.get("day_hops", 0) or 0) + 1


def _count_good_ip(state: dict, verified: bool) -> None:
    """One more new address that really worked: what the app shows as "new IPs" (state "hops"
    counts every address tried, used-up ones too). Once per address. verified=False (no IP test: the setting is
    off, or the test couldn't tell) is taken back if the limit comes back right after this IP (_note_wall)."""
    hop = float(state.get("last_ok_hop", 0) or 0)
    if float(state.get("good_hop_at", 0) or 0) != hop:
        state["good_hop_at"] = hop
        state["good_hops"] = int(state.get("good_hops", 0) or 0) + 1
        if _egress_mode() in pacing.SHARED_MODES:
            pacing.note_working(hop)
        if not verified:
            state["good_unverified"] = hop
            return
    if verified:
        state.pop("good_unverified", None)


def _uncount_unverified_ip(state: dict) -> None:
    """The limit came back right after the IP change: an untested address didn't work after all."""
    hop = float(state.get("good_unverified", 0) or 0)
    if hop and hop == float(state.get("last_ok_hop", 0) or 0):
        state["good_hops"] = max(0, int(state.get("good_hops", 0) or 0) - 1)
        pacing.forget_working(hop)
        state.pop("good_unverified", None)
        state.pop("good_hop_at", None)


def _backfill_good_hops(state: dict) -> None:
    """Guards older than this didn't count the addresses that worked: estimate it once from guard.log
    (every address tried, minus the ones the limit came back on right away)."""
    if "good_hops" in state:
        return
    failed = 0
    try:
        with GUARD_LOG_FILE.open("r", encoding="utf-8", errors="replace") as f:
            failed = sum(1 for line in f if "after the last IP change (failed attempt" in line)
    except OSError:
        pass
    state["good_hops"] = max(0, int(state.get("hops", 0) or 0) - failed)
    _save_state(state)


def _load_state() -> dict:
    if not GUARD_STATE_FILE.is_file():
        offset = OPENCODE_LOG_FILE.stat().st_size if OPENCODE_LOG_FILE.is_file() else 0
        state = _default_state(offset)
        _save_state(state)
        return state
    try:
        data = load_json(GUARD_STATE_FILE)
        if isinstance(data, dict):
            return {**_default_state(), **data}
    except Exception:
        pass
    return _default_state()


def _save_state(state: dict) -> None:
    # Atomic: the app writes this file too (manual hop, settings). A half-written state.json used to make the
    # guard load defaults and forget its offset, blacklist and pending chats.
    try:
        save_json_atomic(GUARD_STATE_FILE, state)
    except Exception:
        pass


# ---------------------------------------------------------------- rotation history
# One JSON line per rotation, capped. 300 entries is about 45 KB: enough to look back over a day,
# small enough that it can never becomes one of those files nobody wants on their disk.
HISTORY_FILE = GUARD_LOG_FILE.parent / "rotations.jsonl"
HISTORY_MAX = 300


def _history_last_to() -> str:
    try:
        lines = HISTORY_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-5:]
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            value = json.loads(line)
            if isinstance(value, dict) and value.get("to"):
                return str(value["to"])
        except Exception:
            continue
    return ""


def _history_trim() -> None:
    try:
        lines = HISTORY_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    if len(lines) <= HISTORY_MAX:
        return
    tmp = HISTORY_FILE.with_name("rotations.jsonl.tmp")
    try:
        tmp.write_text("\n".join(lines[-HISTORY_MAX:]) + "\n", encoding="utf-8")
        tmp.replace(HISTORY_FILE)
    except OSError:
        pass


def _history_add(state: dict, chats: int) -> None:
    """Record the rotation that just finished. Deduplicated per hop, so each new address is one line."""
    hop = int(state.get("last_ok_hop", 0) or 0)
    if not hop or int(state.get("history_hop", 0) or 0) == hop:
        return
    state["history_hop"] = hop
    started = float(state.get("last_hop", 0) or 0)
    entry = {
        "t": int(hop),
        "mode": _egress_mode(),
        "from": _history_last_to(),
        "to": str(state.get("current", "") or ""),
        "wait": max(0, int(hop - started)) if started else 0,
        "chats": max(0, int(chats)),
    }
    try:
        HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        with HISTORY_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
    except OSError as exc:
        append_log(GUARD_LOG_FILE, f"rotation history not written: {exc}")
        return
    _history_trim()



PENDING_MAX_AGE = 30 * 60   # forget chats that hit the limit longer ago than this
STUCK_LOOKBACK = 30 * 60    # at start-up, chats that ended on the free limit this recently still need help
STUCK_POLL_SECONDS = 15     # how often the main loop checks OpenCode's database for silent limit failures
STUCK_SEEN_MAX = 500        # bound the remembered database rows the guard has already acted on


def _stuck_session_rows(max_age: int = STUCK_LOOKBACK, min_age: int = 0) -> list[tuple[str, float]]:
    """Chats whose last run ended on the free limit in the last max_age seconds, with the idle row's time (ms).

    The guard only watches opencode.log for *new* lines, so a limit hit while it wasn't running (spyhop
    installed on a PC that was already at the limit, or during an update/restart) was never fixed: the
    chats stayed stuck and the panel said "Everything is working". OpenCode writes an 'idle' row when a
    run ends; if a chat's latest one is the free-limit error, that chat is still waiting.
    """
    db = opencode_db_path()
    if not db.is_file():
        return []
    now = time.time()
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=3.0)
        try:
            rows = con.execute(
                # The chat's very latest row (any type) must be that 'idle': if anything came after it,
                # a new run already started (a 'continue' went through) and the chat isn't stuck.
                "SELECT m.session_id, m.data, m.time_created FROM session_message m JOIN ("
                "  SELECT session_id, MAX(seq) AS s FROM session_message WHERE session_id IN ("
                "    SELECT DISTINCT session_id FROM session_message WHERE type = 'idle' AND time_created >= ?"
                "  ) GROUP BY session_id"
                ") last ON m.session_id = last.session_id AND m.seq = last.s"
                " WHERE m.type = 'idle' AND m.time_created >= ? AND m.time_created <= ?"
                # archived chats (put away by the user, or spyhop's own test runs) don't need help
                " AND m.session_id NOT IN (SELECT id FROM session_v2 WHERE time_archived IS NOT NULL)",
                ((now - max_age) * 1000, (now - max_age) * 1000, (now - min_age) * 1000)).fetchall()
        finally:
            con.close()
    except Exception:
        return []  # older OpenCode without this table: nothing to do
    out = [(str(sid), float(created or 0)) for sid, data, created in rows
           if sid and "provider.free-limit" in str(data or "")]
    stale = _stale_chats([sid for sid, _created in out], now)   # its last limit came from an old 'continue', not from someone using it
    out = [(sid, created) for sid, created in out if sid not in stale]
    if not _chat_move_enabled():
        return out        # chats moved earlier still get help like any other chat
    try:
        import chat_handoff as ch
        out = [(sid, created) for sid, created in out if not ch.already_moved(ch.root_chat(sid))]   # its work goes on in a new chat
    except Exception:
        pass
    return out


def _stuck_sessions(max_age: int = STUCK_LOOKBACK, min_age: int = 0) -> list[str]:
    """Chats whose last run ended on the free limit in the last max_age seconds."""
    return [sid for sid, _created in _stuck_session_rows(max_age, min_age)]


_stuck_poll_at = 0.0


def _poll_stuck_sessions(state: dict, now: int, known: list[str] | None = None) -> list[str]:
    """Chats whose free-limit failure only shows in OpenCode's database: treat them like a new wall.

    OpenCode does not write an opencode.log line for every failed turn (seen 2026-12-23: a chat
    ended with provider.free-limit, the guard noticed nothing, changed IP for other chats and never
    sent this one 'continue'). The main loop polls the same database check as the start-up rescue
    every STUCK_POLL_SECONDS, so a silent wall gets rescued by itself. Each idle row is acted on
    once (state["stuck_seen"][session_id] = its time_created), and chats already waiting, already
    sent a 'continue' after that row, or named in this tick's log wall are left alone.
    """
    global _stuck_poll_at
    if now - _stuck_poll_at < STUCK_POLL_SECONDS:
        return []
    _stuck_poll_at = now
    rows = _stuck_session_rows(max_age=STUCK_LOOKBACK, min_age=0)
    raw_seen = state.get("stuck_seen")
    seen = {str(k): float(v or 0) for k, v in raw_seen.items()} if isinstance(raw_seen, dict) else {}
    resumed = state.get("resumed") or {}
    pending = state.get("pending") or {}
    known_set = set(known or ())
    try:
        import ip_probe
        ours = set(ip_probe.test_chats())   # spyhop's own IP-test chat never gets 'continue'
    except Exception:
        ours = set()
    out: list[str] = []
    changed = False
    live: set[str] = set()
    for sid, created in rows:
        if not sid or sid in ours:
            continue
        live.add(sid)
        if float(seen.get(sid, 0) or 0) >= created:
            continue
        seen[sid] = created
        changed = True
        if sid in known_set or sid in pending:
            continue
        # A 'continue' we already sent at/after this failure is either in flight or being verified.
        # (0.5 s covers the idle row of the same failure being written as the continue launches; a
        # failed continue writes a newer idle row afterwards and is picked up as a new wall.)
        if float(resumed.get(sid, 0) or 0) * 1000 + 500 >= created:
            continue
        out.append(sid)
    cutoff = (now - max(PENDING_MAX_AGE, STUCK_LOOKBACK)) * 1000
    for sid in list(seen):
        if sid not in live and seen[sid] < cutoff:
            seen.pop(sid, None)
            changed = True
    if len(seen) > STUCK_SEEN_MAX:
        seen = dict(sorted(seen.items(), key=lambda kv: kv[1])[-STUCK_SEEN_MAX:])
        changed = True
    if changed:
        state["stuck_seen"] = seen
        _save_state(state)
    return out


def _rescue_stuck_at_start(state: dict, warp_bin: str | None, asked: bool = False) -> None:
    """Fix a free limit that happened before the guard was running (see _stuck_sessions).

    asked=True: the user pressed the fix for "chats are stopped at the free limit" in the app. Then the
    normal cooldown doesn't apply and a rotation pause is ended, like "Try now".
    """
    try:
        now = int(time.time())
        if _egress_mode() == "vpn":
            return
        if asked:
            if now < int(state.get("backoff_until", 0) or 0):
                state["backoff_until"] = 0
                state["failed_hops"] = 0
                state["backoff_logged"] = 0
                state["hop_counted"] = 0
        elif now < int(state.get("backoff_until", 0) or 0):
            return
        stuck = _stuck_sessions()
        if not asked and stuck and now - int(state.get("last_hop", 0) or 0) < COOLDOWN_SECONDS:
            _move_limited_chats(state, stuck, now)
            return
        if not stuck:
            if asked:
                append_log(GUARD_LOG_FILE, "asked to help chats stopped at the free limit, but none are stopped now")
            return
        if asked:
            append_log(GUARD_LOG_FILE, f"the user asked to help {len(stuck)} chat(s) stopped at the free limit — "
                                       f"getting a new IP and sending them 'continue'")
        else:
            append_log(GUARD_LOG_FILE, f"{len(stuck)} chat(s) were already stuck on the free limit when the guard "
                                       f"started — getting a new IP and sending them 'continue'")
        stuck, handled = _move_limited_chats(state, stuck, now)
        if handled and not stuck:
            return
        pending = state.setdefault("pending", {})
        for sid in stuck:
            pending.setdefault(sid, now)
        _save_state(state)
        stuck, exit_handled = _handle_session_exits(state, now, stuck, "wall-session")
        if exit_handled and not stuck:
            return
        _rotate(state, warp_bin)
    except Exception as exc:
        append_log(GUARD_LOG_FILE, f"start-up check failed: {exc}")


def _waiting_chats(state: dict) -> list[str]:
    """Every chat still on the waiting list (pending), minus test, archived and stale chats."""
    try:
        import ip_probe
        ours = set(ip_probe.test_chats())   # spyhop's own IP-test chat never gets 'continue'
    except Exception:
        ours = set()
    sids = [sid for sid in (state.get("pending") or {}) if sid and sid not in ours]
    if not sids:
        return []
    skip = _archived_chats(sids) | _stale_chats(sids)
    return [sid for sid in sids if sid not in skip]


def _resumable(state: dict) -> list[str]:
    """Chats that hit the limit and haven't had a 'continue' since the last new IP."""
    last_hop = float(state.get("last_ok_hop", 0) or 0)
    resumed = state.get("resumed") or {}
    return [sid for sid in _waiting_chats(state)
            if float(resumed.get(sid, 0) or 0) < last_hop]


def _archived_chats(sids: list[str]) -> set[str]:
    """The chats among sids that are archived: put away by the user, or test runs (`opencode run --archived`,
    such as spyhop's own tests). They never get 'continue': once 25 test chats got one each, and every
    'continue' spends a free message of the new IP. If the database can't be read, none are left out."""
    if not sids:
        return set()
    db = opencode_db_path()
    if not db.is_file():
        return set()
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=3.0)
        try:
            marks = ",".join("?" * len(sids))
            rows = con.execute(f"SELECT id FROM session_v2 WHERE time_archived IS NOT NULL AND id IN ({marks})",
                               list(sids)).fetchall()
        finally:
            con.close()
    except Exception:
        return set()
    return {str(r[0]) for r in rows}


HELP_WINDOW = 3 * 3600   # a chat gets new IPs and 'continue' only this long after it last did real work


def _stale_chats(sids: list[str], now: float | None = None) -> set[str]:
    """The chats among sids that nobody is using any more: nothing typed by the user (spyhop's own 'continue'
    doesn't count) and no run that finished without an error in the last HELP_WINDOW.

    Before 4.1.0 a chat that hit the limit was helped for days: every 'continue' that failed put it back on
    the waiting list, so spyhop kept changing IP all day and night and sending 'continue' to chats left weeks
    ago, even with OpenCode closed ('opencode run' needs no window). Chats the database says nothing about,
    or an unreadable database, leave nobody out."""
    sids = [s for s in sids if s]
    if not sids:
        return set()
    db = opencode_db_path()
    if not db.is_file():
        return set()
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=3.0)
        try:
            marks = ",".join("?" * len(sids))
            rows = con.execute(
                f"SELECT session_id, MAX(time_created) FROM session_message WHERE session_id IN ({marks}) AND ("
                "(type = 'user' AND REPLACE(data, ' ', '') NOT LIKE '%\"text\":\"continue\"%')"
                " OR (type = 'idle' AND REPLACE(data, ' ', '') LIKE '%\"outcome\":\"succeeded\"%')) GROUP BY session_id",
                list(sids)).fetchall()
        finally:
            con.close()
    except Exception:
        return set()
    cutoff = ((time.time() if now is None else now) - HELP_WINDOW) * 1000
    return {str(sid) for sid, last in rows if last is not None and float(last) < cutoff}


_stale_checked = 0.0


def _forget_stale_waiting(state: dict, now: float) -> None:
    """At most once a minute: chats nobody is using any more stop waiting (see _stale_chats). With no chat
    left waiting, spyhop stops looking for new addresses for them."""
    global _stale_checked
    pending = state.get("pending") or {}
    if not pending or now - _stale_checked < 60:
        return
    _stale_checked = now
    stale = _stale_chats(list(pending), now)
    if not stale:
        return
    for sid in stale:
        pending.pop(sid, None)
    if not pending:
        state.pop("next_address_at", None)
        state.pop("probe_spent", None)
    _save_state(state)
    append_log(GUARD_LOG_FILE, f"stopped helping {len(stale)} chat(s) nobody has used for {HELP_WINDOW // 3600} h "
                               f"— no more new IPs or 'continue' for them")


def _collect_retries(state: dict, now: float) -> None:
    """Put chats whose 'continue' did not land back on the waiting list.

    auto_resume verifies each launch against OpenCode's database and writes the failures to
    guard\\retry.json. Before this, a failed 'continue' was only shown in the panel: the chat stayed
    stopped until the user typed something.
    """
    try:
        from auto_resume import RETRY_FILE
    except Exception:
        return
    if not RETRY_FILE.is_file():
        return
    try:
        data = json.loads(RETRY_FILE.read_text(encoding="utf-8"))
        RETRY_FILE.unlink(missing_ok=True)
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    pending = state.setdefault("pending", {})
    resumed = state.get("resumed") or {}
    added = 0
    for sid, at in data.items():
        try:
            at_f = float(at)
        except (TypeError, ValueError):
            continue
        if not sid or now - at_f > PENDING_MAX_AGE:
            continue
        if float(resumed.get(sid, 0) or 0) > at_f:
            continue   # a later 'continue' worked: nothing to retry
        pending.setdefault(sid, now)
        added += 1
    if added:
        _save_state(state)
        append_log(GUARD_LOG_FILE, f"{added} chat(s) whose 'continue' didn't land are waiting again")


def _prune(state: dict) -> None:
    cutoff = time.time() - PENDING_MAX_AGE
    for key in ("pending", "resumed"):
        state[key] = {k: v for k, v in (state.get(key) or {}).items() if float(v or 0) >= cutoff}


def _wait_tunnel_drain(hop_at: float, timeout: float = 3.0) -> None:
    """Wait for the proxy to close OpenCode's tunnels opened on the old exit IP.

    The proxy watches guard/lane/egress_epoch.txt once a second and drops those tunnels when it changes.
    A fixed 3 s sleep was always paid, even when the epoch was already seen. Now the wait ends as soon as
    the file shows the hop, plus a short beat for the FINs to land.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if EGRESS_EPOCH_FILE.stat().st_mtime >= hop_at - 1.0:
                break
        except OSError:
            break
        time.sleep(0.1)
    time.sleep(0.4)


def _resume_active_session(session_ids: list[str] | None, standalone: bool = False) -> tuple[bool, str]:
    """Call auto_resume.resume_active_session, tolerating older deployed scripts without `standalone`."""
    from auto_resume import resume_active_session
    try:
        return resume_active_session(session_ids, standalone=standalone)
    except TypeError as exc:
        if "standalone" not in str(exc):
            raise
        return resume_active_session(session_ids)


def _send_continue_now(state: dict, sids: list[str], standalone: bool = True) -> tuple[bool, str]:
    """Send 'continue' directly without waiting for an IP test or a successful rotation.

    Used whenever the fresh-IP path gives up: waiting chats still get their 'continue'. Pending entries are
    kept when the launch fails so the main loop keeps retrying. Returns (started, message).
    """
    targets = [sid for sid in dict.fromkeys(sids) if sid]
    if not targets:
        return False, "no waiting chats"
    try:
        from auto_resume import is_auto_resume_enabled, clear_opencode_free_limit
        if not is_auto_resume_enabled():
            return False, "Auto-resume is disabled."
        clear_opencode_free_limit()
    except Exception:
        pass
    state["continue_retry_at"] = time.time()
    try:
        ok, msg = _resume_active_session(targets, standalone=standalone)
    except Exception as exc:
        ok, msg = False, str(exc)
    pending = state.setdefault("pending", {})
    if ok:
        resumed = state.setdefault("resumed", {})
        sent_at = time.time()
        for sid in targets:
            resumed[sid] = sent_at
            pending.pop(sid, None)
    else:
        for sid in targets:
            pending[sid] = int(time.time())   # keep waiting; refreshed so the retry lane never prunes it
    _save_state(state)
    append_log(GUARD_LOG_FILE,
               f"[auto-resume] {'sent' if ok else 'not sent'} 'continue' without a fresh IP: {msg}")
    return ok, msg


def _retry_pending_continues(state: dict, now: int) -> bool:
    """Keep sending 'continue' to waiting chats while no fresh IP can be found or rotation is paused.

    Returns True when a new 'continue' launch was attempted.
    """
    waiting = _waiting_chats(state)
    if not waiting:
        return False
    try:
        from auto_resume import is_auto_resume_enabled
        if not is_auto_resume_enabled():
            return False
    except Exception:
        return False
    last_try = float(state.get("continue_retry_at", 0) or 0)
    if last_try and now - last_try < CONTINUE_RETRY_SECONDS:
        return False
    state["continue_retry_at"] = float(now)
    append_log(GUARD_LOG_FILE, f"no fresh IP yet — sending 'continue' again to {len(waiting)} waiting chat(s)")
    _send_continue_now(state, waiting, standalone=True)
    return True


def _dispatch_auto_resume(state: dict) -> None:
    """After a new IP: send 'continue' to every chat (tab) that hit the limit, not just the latest one."""
    mode = _egress_mode()
    if mode == "vpn":
        return
    custom_retry = state.get("custom_reconnect") if mode == "custom" else None
    try:
        from auto_resume import resume_active_session, is_auto_resume_enabled, clear_opencode_free_limit

        # Always clear client-side free-limit locks immediately upon rotation
        clear_opencode_free_limit()

        if is_auto_resume_enabled():
            _wait_tunnel_drain(float(state.get("last_ok_hop", 0) or 0))
        # Recomputed after the wait: a chat whose wall line landed while the tunnels were closing is
        # waiting by now and belongs in this batch (it used to be left for the next wall).
        sids = _resumable(state)
        _history_add(state, len(sids))
        if custom_retry is not None and (not sids or not is_auto_resume_enabled()):
            custom_retry["status"] = "ready"
            _save_state(state)
            return
        if is_auto_resume_enabled():
            if sids:
                sids, exit_handled = _handle_session_exits(state, int(time.time()), sids, "wall-session")
                if exit_handled:
                    _save_state(state)
                    if not sids:
                        _prune(state)
                        _save_state(state)
                        return
            # Safety gate: never launch 'continue' unless OpenCode really goes through spyhop. preflight()
            # verifies/repairs the shared background service; if it can't be verified, use a private
            # --standalone server (it inherits the proxy env auto_resume/ip_probe put on the CLI process).
            # If spyhop's proxy or OpenCode v2 CLI isn't ready, keep the chats waiting instead of sending.
            pf_now = time.time()
            if pf_now < float(state.get("oc_preflight_until", 0) or 0):
                return
            _heartbeat()
            try:
                import opencode_service
                pf = opencode_service.preflight(SERVICE_PROXY_PORT)
            except Exception as exc:
                pf = {"ok": False, "use_standalone": False, "message": str(exc)}
            _heartbeat()
            if not pf.get("ok"):
                detail = str(pf.get("message") or "spyhop's proxy or OpenCode CLI isn't ready")
                if (detail != str(state.get("oc_preflight_msg") or "")
                        or pf_now - float(state.get("oc_preflight_logged", 0) or 0) >= 60):
                    append_log(GUARD_LOG_FILE, f"[auto-resume] not sending 'continue': {detail}")
                    state["oc_preflight_logged"] = pf_now
                state["oc_preflight_msg"] = detail
                state["oc_preflight_until"] = pf_now + 30
                if custom_retry is not None:
                    custom_retry["status"] = "resume_failed"
                _save_state(state)
                return
            if state.get("oc_preflight_msg") or state.get("oc_preflight_until"):
                state.pop("oc_preflight_msg", None)
                state.pop("oc_preflight_until", None)
                state.pop("oc_preflight_logged", None)
                _save_state(state)
            use_standalone = bool(pf.get("use_standalone"))
            if use_standalone:
                append_log(GUARD_LOG_FILE,
                           f"[auto-resume] {pf.get('message') or 'using a private server through spyhop (--standalone)'}")
            # A rotating provider may give the test chat and the real chat different exits.
            verdict = "unknown" if mode == "custom" else _test_ip_first(state, sids, use_standalone)
            if verdict == "spent":
                # The new IP is already used up: the user's chats get nothing (no pile of 'continue'). They stay
                # waiting. If this address gets its messages back very soon, wait for it (a new random address
                # is usually used up too, and this one would be lost); otherwise the main loop looks for the
                # next address (see _ip_known_spent).
                if _wait_for_back(state):
                    return
                append_log(GUARD_LOG_FILE, "trying the next address")
                state["probe_spent"] = float(state.get("last_ok_hop", 0) or 0)
                _save_state(state)
                return
            if mode != "custom":
                _count_good_ip(state, verified=verdict == "works")
            ok, res_msg = _resume_active_session(sids or None, standalone=use_standalone)
            state["continue_retry_at"] = time.time()
            if custom_retry is not None:
                custom_retry["status"] = "chat_retry" if ok else "resume_failed"
            dispatch_status = "request started" if ok else "request not started"
            append_log(GUARD_LOG_FILE, f"[auto-resume] {dispatch_status}: {res_msg}")
        else:
            _count_good_ip(state, verified=False)
            ok = True   # auto-resume is off: nothing waits for a 'continue'
        now = time.time()
        if ok:
            for sid in sids:
                state.setdefault("resumed", {})[sid] = now
                (state.get("pending") or {}).pop(sid, None)
        _prune(state)
        _save_state(state)
    except Exception as exc:
        if custom_retry is not None:
            custom_retry["status"] = "resume_failed"
            _save_state(state)
        append_log(GUARD_LOG_FILE, f"[auto-resume] note: {exc}")


# ---------------------------------------------------------------- test the new IP in spyhop's own chat first
# Since 2026-11-16 almost every new shared IP arrives already used up, so 'continue' after each new IP piled
# dozens of 'continue' messages into the user's chats. Now spyhop first sends one small message to its own hidden
# chat (ip_probe.py) and only sends 'continue' when that chat got an answer. Setting "test_ip_first" (on by default).

def _test_ip_first_enabled() -> bool:
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return bool(data.get("test_ip_first", True)) if isinstance(data, dict) else True
    except Exception:
        return True


def _probe_model(sids: list[str]) -> str:
    """The model of the first waiting chat (or the latest chat), as provider/model#variant."""
    try:
        import chat_handoff as ch
        for sid in sids:
            info = ch.chat_info(ch.root_chat(sid)) or {}
            if info.get("model"):
                return str(info["model"])
        from auto_resume import get_latest_session_info
        latest = get_latest_session_info()
        if latest:
            return str((ch.chat_info(latest[0]) or {}).get("model") or "")
    except Exception:
        pass
    return ""


def _test_ip_first(state: dict, sids: list[str], standalone: bool = False,
                   proxy_port: int | None = None, ip: str | None = None) -> str:
    """'works', 'spent' or 'unknown' ('unknown' = send 'continue' as before 3.8).

    proxy_port: test through this chat's own per-session WARP gateway instead of the shared proxy.
    """
    if not _test_ip_first_enabled():
        return "unknown"
    try:
        import ip_probe
    except Exception as exc:
        append_log(GUARD_LOG_FILE, f"IP test unavailable ({exc}) — sending 'continue' directly")
        return "unknown"
    _heartbeat()
    test_ip = str(state.get("current") or "") if ip is None else str(ip or "")
    kwargs = {"on_tick": _heartbeat, "standalone": standalone}
    if proxy_port:
        kwargs["proxy_port"] = int(proxy_port)
    try:
        import inspect
        params = inspect.signature(ip_probe.check_ip).parameters
        if not any(p.kind == p.VAR_KEYWORD for p in params.values()):
            missing = [key for key in kwargs if key not in params]
            if missing:
                append_log(GUARD_LOG_FILE, f"IP test script is older than the guard (no {', '.join(missing)}) — "
                                           f"sending 'continue' without the test")
                return "unknown"
    except (TypeError, ValueError):
        pass
    try:
        verdict, note = ip_probe.check_ip(_probe_model(sids), ip=test_ip, **kwargs)
    except Exception as exc:
        _heartbeat()
        append_log(GUARD_LOG_FILE, f"couldn't test the new IP ({exc}) — sending 'continue' directly")
        return "unknown"
    _heartbeat()
    n = len(sids) or 1
    if verdict == "works":
        append_log(GUARD_LOG_FILE, f"tested the new IP in spyhop's own hidden chat: it answered ✓ — "
                                   f"sending 'continue' to {n} chat(s)")
    elif verdict == "spent":
        append_log(GUARD_LOG_FILE, f"tested the new IP in spyhop's own hidden chat: {note} — your chats "
                                   f"get no 'continue' on this IP yet")
    else:
        append_log(GUARD_LOG_FILE, f"couldn't test the new IP ({note}) — sending 'continue' directly")
    return verdict


# ---------------------------------------------------------------- per-session WARP exits
EXIT_WALL_TRIES = 4   # a chat's own exit can land on used-up addresses too; try a few before waiting


def _resume_via_exit(state: dict, sid: str, now: int, reason: str = "wall-session") -> bool:
    """Rotate only this chat's WARP exit, test it through that gateway, then send it 'continue'.

    If the exit can't be rotated, its new addresses are already used up, or the IP test breaks, fall back
    to sending 'continue' anyway so the chat never just waits for another IP that never comes.
    """
    import agent_exits
    pending = state.setdefault("pending", {})
    pending.setdefault(sid, now)

    def fallback(why: str) -> bool:
        append_log(GUARD_LOG_FILE, f"chat {sid[:12]}…: {why} — sending 'continue' anyway")
        ok, _msg = _send_continue_now(state, [sid], standalone=True)
        return ok

    try:
        if not agent_exits.ensure_daemon(15.0):
            return fallback("per-session exits daemon isn't running")
        for _attempt in range(1, EXIT_WALL_TRIES + 1):
            _heartbeat()
            res = agent_exits.rotate_session(sid, reason)
            if not res.get("ok"):
                return fallback(f"couldn't rotate its own WARP exit ({res.get('error') or 'no exit'})")
            port = int(res.get("port") or 0)
            ip = str(res.get("ip") or "")
            rotations = int(res.get("rotations", 0) or 0)
            append_log(GUARD_LOG_FILE, f"chat {sid[:12]}… hit the limit — rotated only its own WARP exit "
                                       f"#{rotations} -> {ip or '?'} (other chats keep their exits)")
            verdict = "unknown"
            if port:
                verdict = _test_ip_first(state, [sid], standalone=True, proxy_port=port, ip=ip)
            if verdict == "spent":
                append_log(GUARD_LOG_FILE, f"chat {sid[:12]}…: that exit is already used up — "
                                           f"trying another address for this chat")
                continue
            ok, res_msg = _resume_session_through_exit([sid])
            state["continue_retry_at"] = time.time()
            if ok:
                state.setdefault("resumed", {})[sid] = time.time()
                pending.pop(sid, None)
                _save_state(state)
                append_log(GUARD_LOG_FILE, f"[auto-resume] chat {sid[:12]}…: 'continue' sent through its own exit "
                                           f"({res_msg})")
                return True
            append_log(GUARD_LOG_FILE, f"[auto-resume] chat {sid[:12]}…: 'continue' not started through its own exit "
                                       f"({res_msg})")
            return fallback("that exit didn't start 'continue'")
        return fallback(f"{EXIT_WALL_TRIES} new exits in a row were already used up")
    except Exception as exc:
        return fallback(f"per-session exit error: {exc}")


def _resume_session_through_exit(session_ids: list[str]) -> tuple[bool, str]:
    try:
        return _resume_active_session(session_ids, standalone=True)
    except Exception as exc:
        return False, str(exc)


def _handle_session_exits(state: dict, now: int, sessions: list[str],
                          reason: str = "wall-session") -> tuple[list[str], bool]:
    """Handle the sessions that have their own WARP exit; leave the rest for the shared lane."""
    try:
        import agent_exits
        if not agent_exits.exits_active():
            return list(sessions), False
        exit_sids = [sid for sid in sessions if sid and agent_exits.has_session_exit(sid)]
        if not exit_sids:
            return list(sessions), False
        if not agent_exits.daemon_healthy(1.0) and not agent_exits.ensure_daemon(15.0):
            append_log(GUARD_LOG_FILE, "per-session exits daemon unavailable — using the shared WARP lane")
            return list(sessions), False
    except Exception as exc:
        append_log(GUARD_LOG_FILE, f"per-session exits unavailable ({exc}) — using the shared WARP lane")
        return list(sessions), False
    pending = state.setdefault("pending", {})
    for sid in exit_sids:
        pending.setdefault(sid, now)
    _save_state(state)
    failed_exits: list[str] = []
    for sid in exit_sids:
        _heartbeat()
        if not _resume_via_exit(state, sid, now, reason):
            failed_exits.append(sid)
    _save_state(state)
    exit_set = set(exit_sids)
    return [sid for sid in sessions if sid not in exit_set] + failed_exits, True


WAIT_FOR_BACK_SECONDS = 150   # an address whose messages come back within this long is waited for, not skipped
BACK_MARGIN_SECONDS = 5


def _wait_for_back(state: dict, now: float | None = None) -> bool:
    """The test found this address used up, but it gets its messages back within WAIT_FOR_BACK_SECONDS: stay on
    it and test it again then (the main loop calls _check_wait_for_back). True = waiting."""
    now = time.time() if now is None else now
    try:
        import ip_probe
        back = ip_probe.last_back_at()
    except Exception:
        back = 0.0
    if not back or not 0 < back - now <= WAIT_FOR_BACK_SECONDS:
        return False
    state["wait_back_until"] = back + BACK_MARGIN_SECONDS
    state["wait_back_hop"] = float(state.get("last_ok_hop", 0) or 0)
    state.pop("probe_spent", None)
    _save_state(state)
    append_log(GUARD_LOG_FILE, f"this address gets its free messages back in {int(back - now) + 1}s — waiting for "
                               f"it instead of skipping it, then testing it again")
    return True


def _check_wait_for_back(state: dict, now: float, sessions: list[str]) -> bool:
    """While waiting for the current address to come back: hold rotation (True). When the time is up, test it
    again: 'continue' if it answers, otherwise the usual search for the next address."""
    until = float(state.get("wait_back_until", 0) or 0)
    if not until:
        return False
    if float(state.get("wait_back_hop", 0) or 0) != float(state.get("last_ok_hop", 0) or 0):
        # The IP changed meanwhile (the user pressed "Get a new IP", ...): nothing to wait for any more.
        state.pop("wait_back_until", None)
        state.pop("wait_back_hop", None)
        _save_state(state)
        return False
    if sessions:
        pending = state.setdefault("pending", {})
        for sid in sessions:
            pending.setdefault(sid, now)
        _save_state(state)
    if now < until:
        return True
    state.pop("wait_back_until", None)
    state.pop("wait_back_hop", None)
    _save_state(state)
    append_log(GUARD_LOG_FILE, "the address should have its free messages back now — testing it again")
    _dispatch_auto_resume(state)
    return True


def _ip_known_spent(state: dict) -> bool:
    """The test chat found the current IP already used up (and no newer IP was set since)."""
    spent = float(state.get("probe_spent", 0) or 0)
    return bool(spent) and spent == float(state.get("last_ok_hop", 0) or 0)


# ---------------------------------------------------------------- per-chat limit: move the work to a new chat
# OFF in 3.8 (chat_handoff.AVAILABLE): the 2026-11-19 analysis of logs and reports showed real chats hit the
# per-IP cap, not a per-chat one (docs/research-chat-limit/2026-11-19-findings-per-ip.md). Original idea:
# Since 2026-11-16 OpenCode counts the free limit per chat: a chat that hit it stays blocked on every new IP,
# while a new chat on the same IP works. So the first answer to a limit is a new chat that carries on
# (chat_handoff.py). A new IP is only needed when a chat spyhop JUST opened hits the limit too.
CHAT_MOVE_FRESH = 150        # a chat spyhop opened less than this ago that hits the limit -> it's the IP
CHAT_MOVES_PER_HOUR = 10     # safety cap


def _chat_move_enabled() -> bool:
    try:
        import chat_handoff
        if not chat_handoff.AVAILABLE:
            return False
    except Exception:
        return False
    try:
        raw = json.loads((DEST_DIR / "app_settings.json").read_text(encoding="utf-8"))
        if isinstance(raw, dict) and "new_chat_on_limit" in raw:
            return bool(raw["new_chat_on_limit"])
    except Exception:
        pass
    return True


def _move_limited_chats(state: dict, sessions: list[str], now: int) -> tuple[list[str], int]:
    """Move each limited chat to a new chat. Returns (chats that still need a new IP, how many were handled)."""
    if not sessions or not _chat_move_enabled():
        return sessions, 0
    try:
        import chat_handoff as ch
        from auto_resume import is_auto_resume_enabled
    except Exception as exc:
        append_log(GUARD_LOG_FILE, f"new-chat step unavailable: {exc}")
        return sessions, 0
    if not is_auto_resume_enabled():
        return sessions, 0
    moves = [t for t in (state.get("chat_moves_at") or []) if now - float(t) < 3600]
    left: list[str] = []
    handled = 0
    for sid in dict.fromkeys(s for s in sessions if s):
        root = ch.root_chat(sid)
        if ch.already_moved(root):
            handled += 1          # its work already continues in a new chat
            (state.get("pending") or {}).pop(sid, None)
            continue
        came = ch.moved_from(root)
        if (came and now - float(came.get("at", 0) or 0) < CHAT_MOVE_FRESH) or ch.answers(root) == 0:
            # A chat spyhop opened hit the limit right away, or any chat hit it before its first answer: its
            # own quota is untouched, so the address is used up -> new IP, not another new chat.
            left.append(sid)
            continue
        if len(moves) >= CHAT_MOVES_PER_HOUR:
            if now - int(state.get("chat_move_cap_logged", 0) or 0) > 600:
                state["chat_move_cap_logged"] = now
                append_log(GUARD_LOG_FILE, f"already opened {len(moves)} new chats in the last hour — "
                                           "not opening more for now (trying a new IP instead)")
            left.append(sid)
            continue
        new, note = ch.move_to_new_chat(root)
        if new:
            moves.append(now)
            handled += 1
            (state.get("pending") or {}).pop(sid, None)
            append_log(GUARD_LOG_FILE, f"chat {root[:12]}… hit the free limit (OpenCode now limits each chat) — "
                                       f"opened a new chat {new[:12]}… that carries on with its work ✓")
        else:
            append_log(GUARD_LOG_FILE, f"couldn't open a new chat for {root[:12]}…: {note} — trying a new IP")
            left.append(sid)
    state["chat_moves_at"] = moves
    _save_state(state)
    return left, handled


def _blacklist_add(state: dict, addr: str) -> None:
    """Remember a used-up address until OpenCode's daily reset (a bit after 01:00 UTC)."""
    prefix = normalize_v6_64(addr)
    if not prefix:
        return
    now = time.time()
    until = {k: v for k, v in (state.get("burnt_until") or {}).items() if float(v or 0) > now}
    until.pop(prefix, None)   # re-insert at the end: the list stays newest-last
    until[prefix] = next_free_reset(now)
    state["burnt_until"] = dict(list(until.items())[-BLACKLIST_MAX:])
    state["blacklist"] = list(state["burnt_until"].keys())


def _is_burnt(state: dict, addr: str) -> bool:
    """Used up today by this PC."""
    prefix = normalize_v6_64(addr)
    if not prefix:
        return False
    return float((state.get("burnt_until") or {}).get(prefix, 0) or 0) > time.time()


def _tor_used_up_exits(state: dict, now: float | None = None) -> list[str]:
    """Today's used-up IPv4 addresses that haven't reset yet, newest last (Tor exits are IPv4)."""
    now = time.time() if now is None else now
    return [a for a, until in (state.get("burnt_until") or {}).items()
            if a and ":" not in a and float(until or 0) > now]


def _tor_skip_used_up(state: dict) -> int:
    """Tell spyhop's own Tor not to pick exits we already know are used up today.

    Returns how many it was told to skip (0 = not applied: a Tor Browser / system Tor, or nothing to skip).
    """
    try:
        from tor_manager import set_tor_exclude_exits
        done, count = set_tor_exclude_exits(_tor_used_up_exits(state))
        return count if done else 0
    except Exception:
        return 0


# When OpenCode's free messages come back. The 429 FreeUsageLimitError rows in opencode.db carry
# retryAfterMs: the reset is time_created + retryAfterMs (each address between 00:00 and 01:00 UTC).
_back_cache: dict = {"at": 0.0, "value": None}


def free_limit_back(now: float | None = None) -> dict:
    """{"at": epoch, "to": 0} from the newest free-limit error, or the daily window when there's none:
    {"at": next 00:00 UTC, "to": next 01:00 UTC}. Cached for a minute (the app polls this)."""
    now = time.time() if now is None else now
    cached = _back_cache.get("value")
    if cached and now - float(_back_cache.get("at", 0) or 0) < 60 and float(cached["to"] or cached["at"]) > now:
        return dict(cached)
    value = None
    db = opencode_db_path()
    if db.is_file():
        try:
            import sqlite3
            con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=3.0)
            try:
                rows = con.execute(
                    "SELECT time_created, data FROM session_message WHERE data LIKE '%provider.free-limit%' "
                    "ORDER BY time_created DESC LIMIT 5").fetchall()
            finally:
                con.close()
            for created, data in rows:
                try:
                    d = json.loads(data)
                    err = d.get("error") or {}
                    ms = float(err.get("retryAfterMs", d.get("retryAfterMs")) or 0)
                    at = float(created or 0) / 1000 + ms / 1000
                except Exception:
                    continue
                if ms > 0 and now < at < now + 26 * 3600:
                    value = {"at": int(at), "to": 0}
                    break
        except Exception:
            pass
    if value is None:
        day = int(now // 86400) * 86400
        if now >= day + 3600:
            day += 86400
        value = {"at": max(day, int(now)), "to": day + 3600}   # already inside the window: from now on
    _back_cache.update(at=now, value=value)
    return dict(value)


def used_up_line(now: float | None = None) -> str:
    """Plain words for the guard log when every address is used up: when they come back, in local time."""
    back = free_limit_back(now)
    clock = time.strftime("%H:%M", time.localtime(back["at"]))
    when = (f"between {clock} and {time.strftime('%H:%M', time.localtime(back['to']))}" if back["to"]
            else f"around {clock}")
    return (f"every address tried today is used up. OpenCode refills them {when} (your time). "
            f"spyhop keeps trying.")


def _note_wall(state: dict, now: int) -> bool:
    """Track walls that return right after a new IP and pause rotation when it's clearly a loop.

    Returns True while auto-rotation is paused (the caller should not rotate or resume).
    """
    backoff_until = int(state.get("backoff_until", 0) or 0)
    if backoff_until and now >= backoff_until:
        state["backoff_until"] = 0
        state["failed_hops"] = 0
        append_log(GUARD_LOG_FILE, "rotation pause is over — trying again on the next limit")
    if now < int(state.get("backoff_until", 0) or 0):
        if now - int(state.get("backoff_logged", 0) or 0) >= 60:
            state["backoff_logged"] = now
            _save_state(state)
            left = max(0, (int(state["backoff_until"]) - now) // 60)
            append_log(
                GUARD_LOG_FILE,
                f"limit seen again, but auto-rotation is paused for ~{left} more min "
                f"(new IPs kept hitting the limit immediately)",
            )
        return True

    mode = _egress_mode()
    hops_max = CUSTOM_RETRIES_MAX if mode == "custom" else _hops_max()
    state["hops_max"] = hops_max   # the app shows "address N of up to <this>"
    last_hop = int(state.get("last_ok_hop", 0) or 0)
    # spyhop fix: a wall whose log line landed while we were rotating is not proof this address is
    # spent. Those chats were never resumed after the hop, so they get 'continue' instead of a strike.
    straggle = _resumable(state) if last_hop and now - last_hop <= REWALL_SECONDS else []
    if straggle:
        append_log(
            GUARD_LOG_FILE,
            f"{len(straggle)} chat(s) hit the limit around the last IP change ({now - last_hop}s ago) "
            f"and were never continued — not counting a failed IP",
        )
    elif last_hop and now - last_hop <= REWALL_SECONDS:
        if int(state.get("hop_counted", 0) or 0) != last_hop:
            state["hop_counted"] = last_hop
            state["failed_hops"] = int(state.get("failed_hops", 0) or 0) + 1
            if mode == "custom" and isinstance(state.get("custom_reconnect"), dict):
                state["custom_reconnect"]["status"] = "limited"
            _uncount_unverified_ip(state)
            append_log(
                GUARD_LOG_FILE,
                f"limit came back {now - last_hop}s after the last IP change "
                f"(failed attempt {state['failed_hops']} of {hops_max})",
            )
    elif last_hop:
        # The previous IP lasted long enough: this isn't a rotation loop.
        state["failed_hops"] = 0

    if int(state.get("failed_hops", 0) or 0) >= hops_max:
        state["backoff_until"] = now + BACKOFF_SECONDS
        state["backoff_logged"] = now
        state["pause_started"] = now   # _auto_tor() only acts on a pause that starts on this wall
        if mode == "custom":
            append_log(GUARD_LOG_FILE, f"custom proxy: OpenCode still reports the free limit after {hops_max} "
                                       f"reconnects; waiting {BACKOFF_SECONDS // 60} min before retrying")
        elif hops_max < FAILED_HOPS_MAX:
            append_log(GUARD_LOG_FILE, f"the last {hops_max} new WARP addresses were already used up and Tor is "
                                       f"ready — switching to Tor now instead of trying more WARP addresses")
        else:
            append_log(
                GUARD_LOG_FILE,
                f"pausing auto-rotation for {BACKOFF_SECONDS // 60} min: the last "
                f"{hops_max} new addresses hit the limit again immediately. "
                f"It will try one more address by itself after that; you can also press "
                f"'Get a new IP' or try Tor now.",
            )
            append_log(GUARD_LOG_FILE, used_up_line(now))
    _save_state(state)
    return now < int(state.get("backoff_until", 0) or 0)


# The free-limit error itself. These are the words OpenCode 2.2-2.4 writes (error type
# provider.free-limit, AI.Error.QuotaExceeded, "Free usage limit reached").
_STRONG_WALL = (
    "free usage limit",
    "free usage exceeded",
    "free-tier usage limit",
    "provider.free-limit",
    "ai.error.quotaexceeded",
    "quotaexceeded",
    "quota_exceeded",
    "quota exceeded",
    "exceeded your current quota",
    "usage limit reached",
    "credits exhausted",
)
# A bare 429 is not proof: any retried request can log one. Only counts when the line is also a model
# error with a chat attached - that is what a real wall looks like. Before this, an unrelated 429 could
# start a rotation and burn a good /64.
_WEAK_WALL = (
    "rate limit exceeded",
    "rate_limit_exceeded",
    "429 too many requests",
    "too many requests",
    "status=429",
    "status: 429",
    "status 429",
    "code=429",
    "resource_exhausted",
    "ratelimit",
)


def _wall_hit(line_low: str) -> bool:
    if any(p in line_low for p in _STRONG_WALL):
        return True
    if not any(p in line_low for p in _WEAK_WALL):
        return False
    return "sessionid=" in line_low and ("ai.error" in line_low or "aierror" in line_low or "provider." in line_low)


_LOG_TS_RE = re.compile(r"\btimestamp=(\d{4}-\d{2}-\d{2}T[0-9:.+-]+Z?)")


def _log_line_epoch(line: str) -> float:
    """Epoch seconds of an OpenCode log line's `timestamp=...` field, or 0.0 when absent."""
    match = _LOG_TS_RE.search(line)
    if not match:
        return 0.0
    try:
        from datetime import datetime
        stamp = match.group(1)
        if stamp.endswith("Z"):
            stamp = stamp[:-1] + "+00:00"
        return float(datetime.fromisoformat(stamp).timestamp())
    except Exception:
        return 0.0


def _wall_already_resumed(state: dict, sid: str, when: float) -> bool:
    """True when a wall line predates the 'continue' already sent to this chat after that failure.

    An older/newer run can write its free-limit line while the guard is rotating/testing its own
    fresh exit for the same chat. Acting on that stale line rotates the exit again and drops the
    healthy request in flight (saw: ECONNRESET right after 'continue' arrived).
    """
    if not sid or not when:
        return False
    resumed = state.get("resumed") or {}
    try:
        sent = float(resumed.get(sid, 0) or 0)
    except (TypeError, ValueError):
        return False
    return bool(sent and when <= sent + 0.5)


def _read_new_log_bytes(state: dict, *, scan: bool = True) -> tuple[bool, list[str]]:
    """Follow the OpenCode log; optionally skip interpreting new entries."""
    if not OPENCODE_LOG_FILE.is_file():
        return False, []
    try:
        size = OPENCODE_LOG_FILE.stat().st_size
    except OSError:
        return False, []

    offset = int(state.get("offset", 0) or 0)
    if not scan:
        if size != offset:
            state["offset"] = size
            _save_state(state)
        return False, []
    if size < offset:
        offset = 0

    delta = size - offset
    wall = False
    sessions: list[str] = []
    if delta > MAX_READ_BYTES:
        # The log jumped (rotated, or spyhop was off for days). Read the newest slice instead of nothing:
        # the old version skipped the whole chunk and could miss the wall that was just written.
        offset = size - MAX_READ_BYTES
        delta = MAX_READ_BYTES
    if delta > 0:
        try:
            with OPENCODE_LOG_FILE.open("rb") as fh:
                fh.seek(offset)
                chunk = fh.read(delta).decode("utf-8", errors="replace")
            lines = chunk.splitlines()
            if any(_wall_hit(line.lower()) for line in lines):
                try:
                    from auto_resume import session_id_in
                except Exception:
                    session_id_in = None
                try:
                    import ip_probe
                    ours = set(ip_probe.test_chats())   # spyhop's own IP-test chat: handled by _test_ip_first
                except Exception:
                    ours = set()
                if session_id_in is None:
                    wall = True
                else:
                    for line in lines:
                        if not _wall_hit(line.lower()):
                            continue
                        sid = session_id_in(line)
                        if sid and sid in ours:
                            continue
                        if _wall_already_resumed(state, sid, _log_line_epoch(line)):
                            continue
                        wall = True
                        if sid and sid not in sessions:
                            sessions.append(sid)
        except OSError:
            pass

    state["offset"] = size
    _save_state(state)
    return wall, sessions


def _rotate(state: dict, warp_bin: str | None, fresh: bool = False, resume: bool = True) -> None:
    # Every caller is wall recovery or a rescue: rotate now. Shared-address pacing used to hold this
    # for 5-40 more minutes while the same limit kept coming back; it only spaces out voluntary hops
    # now (the manual "Get a new IP" commands, which check pacing themselves).
    mode = _egress_mode()
    if state.pop("next_address_at", None):
        _save_state(state)
    _rotate_connection(state, warp_bin, mode, fresh, resume)
    # Every rotation failure path ends here too: if chats are still waiting (no new address was found,
    # rotation was skipped, or the fresh address was already used up), keep sending them 'continue'.
    if resume and _waiting_chats(state):
        _retry_pending_continues(state, int(time.time()))


def _rotate_connection(state: dict, warp_bin: str | None, mode: str, fresh: bool, resume: bool) -> None:
    """Get a new address in the current connection type and send 'continue' to the chats waiting.

    fresh=True: we only just switched to this connection type, so the current address never hit the
    limit and isn't added to the used-up list.
    resume=False (an address changed ahead of time): no chat hit the limit, so no 'continue'.
    """
    now = int(time.time())
    _heartbeat()

    # 1. Tor Network mode: new circuit, and check the new exit isn't one we already saw used up today
    if mode == "tor":
        try:
            from tor_manager import get_active_tor_target, rotate_tor_circuit
            target = get_active_tor_target()
            old_ip = trace_via_socks(target[0], target[1]).get("ip", "") if target else ""
            if fresh:
                append_log(GUARD_LOG_FILE, f"now on Tor (exit {old_ip or '?'}) — new circuit")
            else:
                append_log(GUARD_LOG_FILE, f"wall detected in Tor mode (exit {old_ip or '?'}) — new circuit")
            if old_ip and not fresh:
                _blacklist_add(state, old_ip)
            # Only spyhop's own Tor: skip the exits already used up today, so it doesn't land on them again.
            skipped = _tor_skip_used_up(state)
            new_ip, msg = "", ""
            for attempt in range(1, TOR_TRIES + 1):
                _heartbeat()
                ok, msg = rotate_tor_circuit()
                target = get_active_tor_target()
                new_ip = trace_via_socks(target[0], target[1]).get("ip", "") if target else ""
                if not new_ip and skipped:
                    # With those exits left out Tor may find no working one: let it use all of them again.
                    append_log(GUARD_LOG_FILE, f"Tor found no working exit while skipping {skipped} used-up "
                                               f"ones — letting it use all exits again")
                    from tor_manager import clear_tor_exclude_exits
                    clear_tor_exclude_exits()
                    skipped = 0
                    target = get_active_tor_target()
                    new_ip = trace_via_socks(target[0], target[1]).get("ip", "") if target else ""
                if not new_ip or (not _is_burnt(state, new_ip) and new_ip != old_ip):
                    break
                append_log(GUARD_LOG_FILE, f"try {attempt}: Tor exit {new_ip} was already used up today — another one")
                time.sleep(10)  # Tor ignores new-circuit requests closer than 10 s apart
            bump_egress_epoch()
            state["last_hop"] = now
            state["hops"] = int(state.get("hops", 0) or 0) + 1
            _count_new_ip(state)
            if new_ip:
                state["current"] = new_ip
            _save_state(state)
            skip_note = f" — skipped {skipped} used-up exits" if skipped else ""
            append_log(GUARD_LOG_FILE, f"Tor rotated #{state['hops']}: {old_ip or '?'} -> {new_ip or '?'} ({msg}){skip_note}")
            state["last_ok_hop"] = time.time()
            _dispatch_auto_resume(state)
            return
        except Exception as exc:
            append_log(GUARD_LOG_FILE, f"Tor rotation error: {exc}")
            return

    # Your VPN uses the server selected by the user.
    if mode == "vpn":
        return

    # 3. Custom Proxy mode: cycle proxy node in pool
    if mode == "custom":
        append_log(GUARD_LOG_FILE, "wall detected in Custom Proxy mode — requesting a fresh connection")
        state["custom_reconnect"] = {"at": now, "status": "connecting"}
        _save_state(state)
        try:
            from proxy_chain import reconnect_custom_proxy
            ok, msg = reconnect_custom_proxy()
            state["last_hop"] = now
            if not ok:
                state["custom_reconnect"]["status"] = "failed"
                append_log(GUARD_LOG_FILE, f"Custom proxy reconnect skipped: {msg}")
                _save_state(state)
                return
            state["hops"] = int(state.get("hops", 0) or 0) + 1
            _save_state(state)
            append_log(GUARD_LOG_FILE, f"Custom proxy reconnect #{state['hops']}: {msg}")
            state["last_ok_hop"] = time.time()
            _dispatch_auto_resume(state)
            return
        except Exception as exc:
            state["custom_reconnect"]["status"] = "failed"
            append_log(GUARD_LOG_FILE, f"Custom proxy rotation error: {exc}")
            state["last_hop"] = now
            state["hops"] = int(state.get("hops", 0) or 0) + 1
            _save_state(state)
            return

    # 3. WARP / Clean Endpoint mode: rotate IPv6 /64 subnet
    if not warp_bin:
        append_log(GUARD_LOG_FILE, "wall detected but warp-cli is not installed for WARP rotation")
        return

    # The WARP adapter's own IPv6 (TUN mode) is the address OpenCode's traffic leaves with, and reading it
    # from the OS table costs tens of milliseconds. The Cloudflare trace costs a curl round trip (up to 8 s)
    # and used to run first on every wall. Only ask the network when the adapter reports nothing.
    old_v6 = (get_warp_local_v6() or "") or get_egress_v6(timeout=8.0)
    old_prefix = normalize_v6_64(old_v6)
    append_log(GUARD_LOG_FILE, f"wall detected — rotating WARP /64 (was: {old_v6 or '?'})")
    _blacklist_add(state, old_v6)
    _save_state(state)

    new_v6 = ""
    with keeper_pause_ctx("zen-guard", seconds=300):
        for attempt in range(1, MAX_HOP_TRIES + 1):
            _heartbeat()
            cand = hop_once(warp_bin)
            if not cand:
                if warp_path_leaking(max_age=60):
                    # WARP says Connected but sends traffic out with the user's own IP. More hops won't
                    # change that, and "continue" would just hit the limit again on the real IP.
                    append_log(
                        GUARD_LOG_FILE,
                        f"try {attempt}: WARP is connected but traffic leaves with your own IP — "
                        f"not rotating further; OpenCode stays blocked until WARP is repaired",
                    )
                    break
                append_log(GUARD_LOG_FILE, f"try {attempt}: tunnel repair failed")
                continue
            if old_prefix and normalize_v6_64(cand) == old_prefix:
                append_log(
                    GUARD_LOG_FILE,
                    f"try {attempt}: WARP returned the same address again ({cand}) — not a new IP",
                )
                continue
            if _is_burnt(state, cand):
                append_log(
                    GUARD_LOG_FILE,
                    f"try {attempt}: cloudflare returned a blacklisted /64 ({cand}) — again",
                )
                continue
            new_v6 = cand
            break

        if not new_v6 and not warp_path_leaking(max_age=60):
            append_log(GUARD_LOG_FILE, "everything blacklisted — recycling oldest block")
            cand = hop_once(warp_bin)
            if cand:
                new_v6 = cand

    state["last_hop"] = now
    same_address = bool(old_prefix) and bool(new_v6) and normalize_v6_64(new_v6) == old_prefix
    if new_v6 and not same_address:
        state["current"] = new_v6
        state["hops"] = int(state.get("hops", 0) or 0) + 1
        _count_new_ip(state)
        _save_state(state)
        append_log(GUARD_LOG_FILE, f"rotated #{state['hops']}: {old_v6} -> {new_v6} ✓")
        try:
            from spyhop_common import LANE_DIR
            (LANE_DIR / "edge_reroll").write_text(str(time.time()), encoding="utf-8")
        except Exception:
            pass
        state["last_ok_hop"] = time.time()
        if resume:
            _dispatch_auto_resume(state)
        else:
            _save_state(state)
    elif same_address:
        # Don't send "continue" to the same limited IP: that is exactly the loop users were seeing.
        state["last_ok_hop"] = time.time()
        state["hop_counted"] = state["last_ok_hop"]
        state["failed_hops"] = int(state.get("failed_hops", 0) or 0) + 1
        _save_state(state)
        append_log(
            GUARD_LOG_FILE,
            f"rotation ended on the same address ({new_v6}) — chat left paused instead of looping",
        )
    else:
        _save_state(state)
        append_log(
            GUARD_LOG_FILE,
            "rotation failed — keeper will keep the tunnel alive, retrying next wall",
        )


VPN_WAIT_MAX = 45 * 60   # stop waiting for a new VPN server after this (the next limit asks again)
VPN_STRAGGLERS = 30      # limit errors this soon after a new VPN IP come from before the change
VPN_AUTO_STEP_CLI = 45   # after asking a VPN app for another place, wait this long for the new IP
VPN_AUTO_STEP_WG = 10    # a WireGuard file is up in a couple of seconds
VPN_AUTO_TRIES = 8       # most automatic changes in a row before asking the user


def _vpn_id() -> str:
    try:
        from proxy_chain import get_egress_config
        return str(get_egress_config().get("vpn_id") or "")
    except Exception:
        return ""


def _vpn_name(vpn_id: str) -> str:
    try:
        from vpn_detect import get_vpn
        return str((get_vpn(vpn_id) or {}).get("name") or vpn_id or "your VPN")
    except Exception:
        return vpn_id or "your VPN"


def _vpn_ask_new_server(state: dict, fresh: bool = False) -> None:
    """The free limit, on a VPN app: remember the used-up exit IP and wait for the user to change server.

    The app shows "Change server in <VPN>" (state "vpn_wait") and the tray says it once, with a button that
    opens the VPN. _vpn_wait_check() sees the new IP and sends 'continue' by itself.
    """
    from vpn_detect import vpn_exit_ip
    now = int(time.time())
    vpn_id = _vpn_id()
    old_ip = vpn_exit_ip(vpn_id) or str(state.get("current", "") or "")
    if fresh:
        # Just switched to this VPN: its IP never hit the limit, so nothing to wait for.
        if old_ip:
            state["current"] = old_ip
        state["last_ok_hop"] = time.time()
        _save_state(state)
        append_log(GUARD_LOG_FILE, f"now on {_vpn_name(vpn_id)} (exit {old_ip or '?'})")
        _dispatch_auto_resume(state)
        return
    if old_ip:
        _blacklist_add(state, old_ip)
    wait = {"since": now, "old_ip": old_ip, "vpn": vpn_id, "burnt_seen": "", "auto": False, "tried": []}
    state["vpn_wait"] = wait
    state["last_hop"] = now
    try:
        from vpn_detect import can_change_server
        auto = can_change_server(vpn_id)
    except Exception:
        auto = False
    if auto:
        if vpn_id == "wireguard":
            try:
                import wg_manager
                cur = wg_manager.current_conf()
                wg_manager.record_exit(cur, old_ip)
                wait["tried"] = [cur] if cur else []
            except Exception:
                pass
        wait["auto"] = True
        append_log(GUARD_LOG_FILE, f"free limit on {_vpn_name(vpn_id)} (exit {old_ip or '?'}) — changing server")
        _vpn_auto_step(state, wait)
        _save_state(state)
        return
    _save_state(state)
    append_log(GUARD_LOG_FILE, f"free limit on {_vpn_name(vpn_id)} (exit {old_ip or '?'}) — {_vpn_name(vpn_id)} "
                               f"can't change server by itself: waiting for you to pick another server in the app")


def _vpn_auto_step(state: dict, wait: dict) -> None:
    """Change server by ourselves: the next WireGuard file, or another place through the VPN's command line.

    Servers already known to be used up today are skipped without trying them. When nothing is left the
    wait becomes a normal "pick another server" (auto off) so the app asks the user.
    """
    vpn_id = str(wait.get("vpn") or "")
    tried = wait.setdefault("tried", [])
    wait["step_at"] = int(time.time())
    if len(tried) >= VPN_AUTO_TRIES + (1 if vpn_id == "wireguard" else 0):
        wait["auto"] = False
        append_log(GUARD_LOG_FILE, f"{_vpn_name(vpn_id)}: {VPN_AUTO_TRIES} servers in a row were used up — "
                                   f"pick another one yourself, or add more")
        return
    if vpn_id == "wireguard":
        import wg_manager
        nxt = wg_manager.next_conf(tried, is_burnt=lambda ip: _is_burnt(state, ip))
        if not nxt:
            wait["auto"] = False
            wait["exhausted"] = True
            n = len(wg_manager.list_confs())
            append_log(GUARD_LOG_FILE, f"all {n} WireGuard file(s) are used up today — add more files "
                                       f"(another server or country) and spyhop goes on by itself")
            return
        tried.append(nxt)
        wg_manager.set_current(nxt)
        ok, msg = wg_manager.ensure_running()
        wait["target"] = wg_manager._label(nxt)
        append_log(GUARD_LOG_FILE, f"WireGuard: switching to {wait['target']}" + ("" if ok else f" ({msg})"))
        return
    from vpn_detect import change_server
    res = change_server(vpn_id, tried)
    if res.get("place"):
        tried.append(res["place"])
    wait["target"] = res.get("place", "")
    if res.get("ok"):
        append_log(GUARD_LOG_FILE, f"{_vpn_name(vpn_id)}: asked for a server in {res['place']}")
    elif res.get("place"):
        append_log(GUARD_LOG_FILE, f"{_vpn_name(vpn_id)} couldn't go to {res['place']}: {res.get('message', '')}")
        wait["step_at"] = 0   # try the next place on the next check
    else:
        wait["auto"] = False
        append_log(GUARD_LOG_FILE, f"{_vpn_name(vpn_id)} can't change server by itself ({res.get('message', '')})"
                                   f" — waiting for you to pick another server in the app")


def _vpn_wait_check(state: dict) -> bool:
    """While waiting for a new VPN server: has the exit IP changed? Then 'continue'. True while still waiting."""
    wait = state.get("vpn_wait")
    if not wait:
        return False
    now = int(time.time())
    vpn_id = str(wait.get("vpn") or "")
    if _egress_mode() != "vpn" or vpn_id != _vpn_id():
        state.pop("vpn_wait", None)
        _save_state(state)
        append_log(GUARD_LOG_FILE, "connection type changed — no longer waiting for a new VPN server")
        return False
    if now - int(wait.get("since", now) or now) > VPN_WAIT_MAX:
        state.pop("vpn_wait", None)
        _save_state(state)
        append_log(GUARD_LOG_FILE, f"stopped waiting for a new {_vpn_name(vpn_id)} server after "
                                   f"{VPN_WAIT_MAX // 60} min — the next limit asks again")
        return False
    from vpn_detect import vpn_exit_ip
    new_ip = vpn_exit_ip(vpn_id, timeout=6.0)
    old_ip = str(wait.get("old_ip") or "")
    if vpn_id == "wireguard" and new_ip:
        try:
            import wg_manager
            wg_manager.record_exit(wg_manager.current_conf(), new_ip)
        except Exception:
            pass
    if not new_ip or new_ip == old_ip or _is_burnt(state, new_ip):
        if wait.get("auto"):
            # WireGuard switches before we get here, so any answer is the new server's. A VPN app takes a
            # while: the old IP just means it hasn't moved yet. A used-up new IP needs no more waiting.
            if vpn_id == "wireguard":
                min_wait = 2 if new_ip else VPN_AUTO_STEP_WG
            else:
                min_wait = 2 if (new_ip and new_ip != old_ip) else VPN_AUTO_STEP_CLI
            if now - int(wait.get("step_at", 0) or 0) >= min_wait:
                if new_ip and new_ip != old_ip:
                    append_log(GUARD_LOG_FILE, f"{_vpn_name(vpn_id)} is now on {new_ip}, but that one already "
                                               f"hit the limit today — trying the next one")
                _vpn_auto_step(state, wait)
                _save_state(state)
            return True
    if not new_ip or new_ip == old_ip:
        return True   # still the same server, or the VPN is reconnecting
    if _is_burnt(state, new_ip):
        if wait.get("burnt_seen") != new_ip:
            wait["burnt_seen"] = new_ip
            _save_state(state)
            append_log(GUARD_LOG_FILE, f"{_vpn_name(vpn_id)} is now on {new_ip}, but that one already hit the "
                                       f"limit today — waiting for another server")
        return True
    state.pop("vpn_wait", None)
    bump_egress_epoch()   # close OpenCode's open connections so they reconnect through the new server
    state["current"] = new_ip
    state["hops"] = int(state.get("hops", 0) or 0) + 1
    _count_new_ip(state)
    state["last_ok_hop"] = time.time()
    _save_state(state)
    append_log(GUARD_LOG_FILE, f"{_vpn_name(vpn_id)} changed server #{state['hops']}: {old_ip or '?'} -> {new_ip} ✓")
    _dispatch_auto_resume(state)
    return False


def _vpn_on_wall(state: dict, warp_bin: str | None, now: int, sessions: list[str]) -> None:
    """The limit in VPN mode. No pause/backoff here: only the user can change the server."""
    pending = state.setdefault("pending", {})
    for sid in sessions:
        pending.setdefault(sid, now)
    _save_state(state)
    if state.get("vpn_wait"):
        return   # already asked; the new IP sends 'continue' to these chats too
    since_ok = now - int(state.get("last_ok_hop", 0) or 0)
    if since_ok < VPN_STRAGGLERS and _resumable(state):
        append_log(GUARD_LOG_FILE, f"{len(_resumable(state))} more chat(s) hit the limit just before the new "
                                   f"server ({since_ok}s ago) — sending them 'continue'")
        _dispatch_auto_resume(state)
        return
    _rotate(state, warp_bin)


_maint_logged = False


def _end_pause(state: dict, warp_bin: str | None, now: int) -> bool:
    """Called every tick: if the rotation pause is over, try one fresh IP for the chats still waiting.

    Returns True when a rotation was attempted.
    """
    if not state.get("backoff_until") or now < int(state["backoff_until"]):
        return False
    state["backoff_until"] = 0
    state["failed_hops"] = 0
    state["backoff_logged"] = 0
    state["hop_counted"] = 0
    _save_state(state)
    append_log(GUARD_LOG_FILE, "rotation pause is over")
    if not state.get("pending"):
        return False
    append_log(
        GUARD_LOG_FILE,
        f"trying a fresh IP for {len(state['pending'])} chat(s) that are still waiting",
    )
    _rotate(state, warp_bin)
    return True


def _retry_waiting_address(state: dict, warp_bin: str | None, now: int) -> None:
    # Kept for old state.json files that still carry a pacing wait. The guard no longer paces a
    # wall: if chats are waiting, rotate right away; otherwise just drop the stale wait marker.
    if not state.get("next_address_at"):
        return
    if not state.get("pending"):
        state.pop("next_address_at", None)
        _save_state(state)
    elif now >= int(state.get("backoff_until", 0) or 0):
        _rotate(state, warp_bin)


def _auto_tor_enabled() -> bool:
    """The app's "Switch to Tor by itself" setting (app_settings.json "auto_tor", off unless the user turns it on)."""
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return bool(data.get("auto_tor", False)) if isinstance(data, dict) else False
    except Exception:
        return True


def _egress_mode() -> str:
    try:
        from proxy_chain import get_egress_config
        return str(get_egress_config().get("mode", "warp") or "warp")
    except Exception:
        return "warp"


def _tor_available() -> tuple[bool, str]:
    """Tor already running, or installed so it can start in seconds. (No download here: that can take minutes.)"""
    try:
        from tor_manager import find_tor_exe, get_active_tor_target
        if get_active_tor_target() or find_tor_exe():
            return True, ""
        return False, "Tor isn't installed yet"
    except Exception as exc:
        return False, f"couldn't check Tor ({exc})"


TOR_PREFETCH_AT = 5          # WARP addresses in a row that hit the limit before Tor is downloaded (in the background)
TOR_EARLY_AT = 6             # with Tor ready, switch after this many used-up WARP addresses instead of FAILED_HOPS_MAX
TOR_WAIT_MAX = 30 * 60       # how long a pause keeps waiting for that download to finish
_tor_dl: dict = {"thread": None, "ok": None, "msg": ""}


def _hops_max() -> int:
    """Used-up addresses in a row before the guard gives up on this kind of address.

    On WARP, with "Switch to Tor by itself" on and Tor already downloaded, that's TOR_EARLY_AT: a report showed
    Tor ready after 5 used-up WARP addresses while the guard kept trying WARP up to 15 (another ~3 min stuck),
    and when 6 in a row are used up the rest usually are too. Otherwise FAILED_HOPS_MAX, as before.
    """
    try:
        if _egress_mode() in ("warp", "clean") and _auto_tor_enabled() and _tor_available()[0]:
            return TOR_EARLY_AT
    except Exception:
        pass
    return FAILED_HOPS_MAX


def _tor_downloading() -> bool:
    t = _tor_dl.get("thread")
    return bool(t and t.is_alive())


def _prefetch_tor(why: str) -> None:
    """Download Tor (~15 MB) in a background thread, so a later switch takes seconds instead of blocking the guard.

    Only when the auto-Tor setting is on, in WARP mode, Tor isn't there yet, and no download is running.
    A failed download is retried at most every 10 minutes.
    """
    if _tor_downloading() or not _auto_tor_enabled() or _egress_mode() not in ("warp", "clean"):
        return
    if _tor_available()[0]:
        return
    if _tor_dl.get("ok") is False and time.time() - float(_tor_dl.get("at", 0) or 0) < 600:
        return
    import threading

    def run() -> None:
        try:
            from tor_manager import download_and_extract_tor
            ok, msg = download_and_extract_tor()
        except Exception as exc:
            ok, msg = False, str(exc)
        _tor_dl.update(ok=ok, msg=msg, at=time.time())
        append_log(GUARD_LOG_FILE, f"Tor download {'finished' if ok else 'failed'}: {msg}")

    append_log(GUARD_LOG_FILE, f"{why} — downloading Tor (~15 MB) in the background, so spyhop can switch to it "
                               f"by itself if WARP's addresses stay used up")
    _tor_dl.update(ok=None, msg="", at=time.time())
    t = threading.Thread(target=run, name="tor-download", daemon=True)
    _tor_dl["thread"] = t
    t.start()


def _auto_tor_when_ready(state: dict, warp_bin: str | None, now: int) -> bool:
    """A pause began while Tor was still downloading: switch as soon as it's ready (while the pause lasts)."""
    wanted = int(state.get("auto_tor_wanted", 0) or 0)
    if not wanted:
        return False
    if now - wanted > TOR_WAIT_MAX or now >= int(state.get("backoff_until", 0) or 0):
        state.pop("auto_tor_wanted", None)   # pause over: the normal "pause is over" path takes it from here
        _save_state(state)
        return False
    if _tor_downloading() or not _tor_available()[0]:
        return False
    state.pop("auto_tor_wanted", None)
    _save_state(state)
    return _auto_tor(state, warp_bin, now, [], waited=True)


def _auto_tor(state: dict, warp_bin: str | None, now: int, sessions: list[str], waited: bool = False) -> bool:
    """WARP's shared addresses are used up (the guard just paused): switch to Tor instead of waiting.

    Only when the pause starts on this wall, in WARP mode, with the setting on. The switch is marked as
    automatic (egress_mode.json "auto_tor_until" = the next daily reset) so _auto_tor_back() can undo it;
    a Tor switch the user made is never undone. If Tor can't start, the pause and the app's
    "Try Tor" notice stay exactly as before. Returns True when it switched (and rotated on Tor).
    """
    if (not waited and int(state.get("pause_started", 0) or 0) != now) or now >= int(state.get("backoff_until", 0) or 0):
        return False
    if _egress_mode() not in ("warp", "clean"):
        return False
    if not _auto_tor_enabled():
        append_log(GUARD_LOG_FILE, "not switching to Tor by itself: that setting is off in the app")
        return False
    ok, why = _tor_available()
    if not ok:
        pending = state.setdefault("pending", {})
        for sid in sessions:
            pending.setdefault(sid, now)
        _prefetch_tor("WARP's addresses are used up")
        if _tor_downloading():
            state["auto_tor_wanted"] = now
            _save_state(state)
            append_log(GUARD_LOG_FILE, "WARP's addresses are used up and Tor is still downloading — spyhop switches "
                                       "to Tor by itself as soon as it's ready")
        else:
            _save_state(state)
            append_log(GUARD_LOG_FILE, f"WARP's addresses are used up, but spyhop can't switch to Tor by itself: "
                                       f"{_tor_dl.get('msg') or why}. Waiting instead; 'Try Tor' in the app sets it up.")
        return False

    # Tor is the fallback for used-up WARP addresses: switch now instead of waiting behind the Tor
    # shared-address spacing. This only runs for a wall with chats waiting.
    return _activate_auto_tor(state, warp_bin, now, sessions)


def _activate_auto_tor(state: dict, warp_bin: str | None, now: int, sessions: list[str]) -> bool:
    until = next_free_reset(now)
    back_at = time.strftime("%H:%M", time.localtime(until))
    append_log(GUARD_LOG_FILE, f"WARP's shared addresses are used up right now ({int(state.get('failed_hops', 0) or 0) or FAILED_HOPS_MAX} in a row hit the "
                               f"limit) — switching to Tor by itself instead of pausing. It goes back to WARP "
                               f"after the daily reset ({back_at}).")
    # Lift the pause while Tor starts, so the app doesn't announce a pause that isn't happening.
    backoff_until = int(state.get("backoff_until", 0) or 0)
    state.update(backoff_until=0, failed_hops=0, hop_counted=0, backoff_logged=0)
    pending = state.setdefault("pending", {})
    for sid in sessions:
        pending.setdefault(sid, now)
    _save_state(state)
    _heartbeat()
    try:
        from proxy_chain import switch_to_tor
        switched, msg = switch_to_tor(wait=True, auto_until=until)
    except Exception as exc:
        switched, msg = False, str(exc)
    _heartbeat()
    if not switched:
        state.update(backoff_until=max(backoff_until, int(time.time()) + 60), failed_hops=FAILED_HOPS_MAX,
                     backoff_logged=int(time.time()))
        _save_state(state)
        append_log(GUARD_LOG_FILE, f"couldn't start Tor ({msg}) — staying on WARP and waiting instead")
        return False
    state["auto_tor_at"] = int(time.time())
    state.pop("next_address_at", None)
    _save_state(state)
    append_log(GUARD_LOG_FILE, f"switched to Tor by itself ({msg or 'Tor is running'}) — getting a Tor address "
                               f"and sending 'continue'")
    _rotate_connection(state, warp_bin, "tor", fresh=True, resume=True)
    return True


def _auto_tor_back(state: dict, now: float) -> bool:
    """After the daily reset, go back to WARP if (and only if) spyhop switched to Tor by itself."""
    try:
        from proxy_chain import get_egress_config, switch_back_from_auto_tor
        cfg = get_egress_config()
        until = float(cfg.get("auto_tor_until", 0) or 0)
        if cfg.get("mode") != "tor" or not until or now < until:
            return False
        if not switch_back_from_auto_tor(now):
            return False
    except Exception as exc:
        append_log(GUARD_LOG_FILE, f"couldn't switch back to WARP: {exc}")
        return False
    state.update(backoff_until=0, failed_hops=0, hop_counted=0, backoff_logged=0)
    state.pop("auto_tor_at", None)
    _save_state(state)
    append_log(GUARD_LOG_FILE, "the free limit has reset for the day, so spyhop switched back from Tor to WARP "
                               "(it had switched to Tor by itself)")
    return True


def main() -> int:
    ensure_dirs()
    from spyhop_common import is_spyhop_off
    if is_spyhop_off():   # the user turned spyhop off: the logon task must not bring it back
        return 0
    mutex = acquire_mutex(MUTEX_GUARD)
    if mutex is None:
        return 0

    warp_bin = find_warp_cli()
    state = _load_state()
    _backfill_good_hops(state)
    append_log(
        GUARD_LOG_FILE,
        f"guard up (poll {POLL_SECONDS}s, cooldown {COOLDOWN_SECONDS}s, warp={'found' if warp_bin else 'none'})",
    )
    _heartbeat()
    _rescue_stuck_at_start(state, warp_bin)

    previous_mode = _egress_mode()
    while True:
        time.sleep(POLL_SECONDS)
        try:
            _heartbeat()
            now = int(time.time())
            mode = _egress_mode()
            if mode != previous_mode:
                if "custom" in (mode, previous_mode):
                    for key in ("backoff_until", "failed_hops", "hop_counted", "pause_started", "probe_spent",
                                "wait_back_until", "wait_back_hop", "hops_max", "last_ok_hop", "last_hop", "custom_reconnect"):
                        state.pop(key, None)
                    _save_state(state)
                previous_mode = mode
            if mode == "vpn":
                _read_new_log_bytes(state, scan=False)
                _retry_pending_continues(state, now)
                continue
            # "Try now" / "Try Tor" in the app: end the pause right away.
            if KICK_FILE.is_file():
                try:
                    KICK_FILE.unlink()
                except OSError:
                    pass
                if int(state.get("backoff_until", 0) or 0) > now:
                    append_log(GUARD_LOG_FILE, "the user asked to try again now")
                    state["backoff_until"] = now
            # "N chats are stopped at the free limit" fix in the app: new IP + 'continue' for them.
            if RESCUE_FILE.is_file():
                try:
                    RESCUE_FILE.unlink()
                except OSError:
                    pass
                _rescue_stuck_at_start(state, warp_bin, asked=True)
                continue
            # Switched to Tor by itself earlier and the daily reset has passed: back to WARP.
            _auto_tor_back(state, now)
            # A pause started while Tor was downloading: switch now that it's ready.
            if _auto_tor_when_ready(state, warp_bin, now):
                continue
            _forget_stale_waiting(state, now)
            _collect_retries(state, now)
            # Even when no fresh IP can be found or rotation is paused, waiting chats keep getting 'continue'.
            _retry_pending_continues(state, now)
            # Pause is over and chats are still waiting: try one fresh address by ourselves,
            # instead of waiting for the user to type and hit the limit again just to trigger us.
            _end_pause(state, warp_bin, now)
            _retry_waiting_address(state, warp_bin, now)
            wall, sessions = _read_new_log_bytes(state)
            if _check_wait_for_back(state, now, sessions):
                continue
            # A limit failure that never reached opencode.log (the guard only follows that file):
            # the database still knows the chat is stopped, so rescue it like any other wall.
            db_wall = _poll_stuck_sessions(state, now, sessions)
            if db_wall:
                append_log(
                    GUARD_LOG_FILE,
                    f"{len(db_wall)} chat(s) hit the free limit without a log line — handling them as a wall",
                )
                sessions = [*sessions, *(sid for sid in db_wall if sid not in sessions)]
                wall = True
            # The test chat found this IP used up: same as the limit coming back right after the IP change.
            probe_wall = _ip_known_spent(state)
            if probe_wall and not wall and not state.get("pending"):
                # No chat is waiting any more: don't keep looking for an address nobody needs.
                state.pop("probe_spent", None)
                _save_state(state)
                append_log(GUARD_LOG_FILE, "no chat is waiting any more — not looking for another address")
                probe_wall = False
            wall = wall or probe_wall
            if not wall:
                continue
            if wall:
                # Every chat still stopped at the limit, straight from OpenCode's database. A log line
                # names one session at most (older builds name none), so a wall in one tab used to leave
                # the other stopped tabs out of the batch.
                extra = [
                    sid for sid, created in _stuck_session_rows(max_age=REWALL_SECONDS, min_age=0)
                    if sid not in sessions
                    and not _wall_already_resumed(state, sid, float(created or 0) / 1000.0)
                ]
                if extra:
                    sessions = [*sessions, *extra]
            if _egress_mode() == "vpn":
                continue
            if sessions:
                sessions, handled = _move_limited_chats(state, sessions, now)
                if handled and not sessions:
                    continue   # every limited chat now continues in a new chat: no new IP needed
            if sessions:
                sessions, exit_handled = _handle_session_exits(state, now, sessions)
                if exit_handled:
                    if not sessions:
                        if probe_wall:
                            state.pop("probe_spent", None)
                        _save_state(state)
                        continue   # each limited chat got a fresh exit of its own; other chats untouched
                    _save_state(state)
            if _note_wall(state, now):
                state.pop("probe_spent", None)   # counted once; the pause / Tor switch takes it from here
                # Keep chats waiting through the pause so _end_pause tries a fresh address for them.
                pending = state.setdefault("pending", {})
                for sid in sessions:
                    pending.setdefault(sid, now)
                _save_state(state)
                # WARP's addresses are used up: try Tor by itself instead of waiting (if allowed and possible).
                _auto_tor(state, warp_bin, now, sessions)
                continue
            pending = state.setdefault("pending", {})
            for sid in sessions:
                pending.setdefault(sid, now)
            _save_state(state)
            if state.get("next_address_at") and not state.get("pending"):
                continue
            if int(state.get("failed_hops", 0) or 0) >= TOR_PREFETCH_AT:
                _prefetch_tor(f"{state['failed_hops']} new WARP addresses in a row were already used up")
            last_hop = int(state.get("last_hop", 0) or 0)
            age = now - last_hop
            # The new IP was already used up: look for the next one now, not after the normal cooldown.
            hunting = (
                int(state.get("failed_hops", 0) or 0) > 0
                and now - int(state.get("last_ok_hop", 0) or 0) <= REWALL_SECONDS
            )
            last_ok = int(state.get("last_ok_hop", 0) or 0)
            waiting = _resumable(state)
            if probe_wall:
                # The hidden test chat already answered "used up" for this address. Re-dispatching would
                # run the 45 s test again and spend another message on a dead address; the old code did
                # that on every tick for the whole 3 min window. The only move is the next /64.
                if age >= HUNT_GAP_SECONDS:
                    append_log(GUARD_LOG_FILE, "that address was already used up — trying the next one right away")
                    state.pop("probe_spent", None)
                    _rotate(state, warp_bin)
                else:
                    append_log(GUARD_LOG_FILE, f"that address was already used up — trying the next one in "
                                               f"{max(1, HUNT_GAP_SECONDS - age)}s")
            # spyhop fix: never burn a fresh address while chats are still waiting on it.
            elif waiting and now - last_ok <= REWALL_SECONDS:
                append_log(
                    GUARD_LOG_FILE,
                    f"{len(waiting)} chat(s) still waiting on the fresh address ({age}s after the hop) "
                    f"— sending them 'continue' instead of burning it",
                )
                _dispatch_auto_resume(state)
            elif age >= COOLDOWN_SECONDS or (hunting and age >= HUNT_GAP_SECONDS):
                if hunting and age < COOLDOWN_SECONDS:
                    append_log(GUARD_LOG_FILE, "that address was already used up — trying the next one right away")
                state.pop("probe_spent", None)   # one test result = one limit: a failed rotation waits as before
                _rotate(state, warp_bin)
            elif waiting:
                # Other tabs that were cut off by the same wall (their errors arrive while or just after we
                # switched IP). The new IP is fresh, so just send them 'continue' too, once each.
                append_log(
                    GUARD_LOG_FILE,
                    f"{len(waiting)} more chat(s) hit the limit around the last IP change "
                    f"({age}s ago) — sending them 'continue'",
                )
                _dispatch_auto_resume(state)
            else:
                append_log(
                    GUARD_LOG_FILE,
                    f"wall seen but in cooldown ({age}s < {COOLDOWN_SECONDS}s) — waiting",
                )
        except Exception as exc:
            append_log(GUARD_LOG_FILE, f"guard error: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
