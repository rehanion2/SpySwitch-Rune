"""spyhop Hop for Windows: manual WARP /64 identity rotation."""

from __future__ import annotations

import sys
import time

import pacing
from spyhop_common import (
    GUARD_STATE_FILE,
    L,
    find_warp_cli,
    get_egress_v6,
    get_warp_local_v6,
    hop_once,
    is_spyhop_off,
    keeper_pause_ctx,
    load_json,
    save_json_atomic,
)


def main() -> int:
    if is_spyhop_off():
        print(L("Turn on spyhop before changing IP.", "Enciende spyhop para cambiar de IP."), file=sys.stderr)
        return 1
    warp_bin = find_warp_cli()
    if not warp_bin:
        print("warp-cli.exe not found", file=sys.stderr)
        return 1

    # Adapter address first: instant, and it is the address OpenCode leaves with. Trace only as fallback.
    old_v6 = (get_warp_local_v6() or "") or get_egress_v6(timeout=8.0)
    print(f"old /64: {old_v6 or '?'}")
    print("-- rotating (keeper paused) --")

    if pacing.next_address_at("warp"):
        print(pacing.busy_message(), file=sys.stderr)
        return 1
    with keeper_pause_ctx("zen-hop", seconds=180):
        new_v6 = hop_once(warp_bin, max_reg_tries=5)

    if not new_v6:
        print("-- registration/tunnel failed — keeper will keep retrying --")
        return 1

    # Record the hop the same way the guard does, so the next wall is measured from it and the chats in
    # the panel know this address was fresh.
    try:
        st = load_json(GUARD_STATE_FILE, {})
        if not isinstance(st, dict):
            st = {}
        st["hops"] = int(st.get("hops", 0) or 0) + 1
        st["last_hop"] = int(time.time())
        st["last_ok_hop"] = time.time()
        st["current"] = new_v6
        st.pop("probe_spent", None)
        save_json_atomic(GUARD_STATE_FILE, st)
    except Exception:
        st = {}

    try:
        import ip_probe
        from auto_resume import clear_opencode_free_limit, resume_active_session

        waiting = list((st or {}).get("pending") or {})
        try:
            from zen_guard import _stuck_sessions
            waiting.extend(sid for sid in _stuck_sessions() if sid not in waiting)
        except Exception:
            pass
        ours = set(ip_probe.test_chats())   # spyhop's own hidden test chats never get 'continue'
        waiting = [sid for sid in dict.fromkeys(waiting) if sid and sid not in ours]
        clear_opencode_free_limit()
        if waiting:
            ok, msg = resume_active_session(waiting)
            if ok:
                print(f"== continued {len(waiting)} chat(s): {msg} ==")
            else:
                print(f"== FRESH /64 - re-send your message (couldn't continue: {msg}) ==")
        else:
            print("== FRESH /64 - re-send your message ==")
    except Exception as exc:
        print(f"== FRESH /64 - re-send your message (resume failed: {exc}) ==")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
