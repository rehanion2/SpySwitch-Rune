"""Windows WARP keeper: enforces TUN mode and auto-repairs WARP connections."""

from __future__ import annotations

import os
import socket
import sys
import threading
import time

from spyhop_common import (
    apply_warp_mode,
    current_warp_scope,
    ensure_warp_connection,
    ensure_warp_protocol,
    KEEPER_LOG_FILE,
    MUTEX_KEEPER,
    SERVICE_PROXY_PORT,
    acquire_mutex,
    append_log,
    ensure_dirs,
    find_warp_cli,
    get_warp_local_v6,
    is_admin,
    is_keeper_paused,
    record_warp_path,
    run_warp,
    trace_warp_path,
    warp_proxy_ready,
    warp_status,
)
from spyhop_firewall import install_killswitch, is_killswitch_installed
from zen_proxy import start_proxy_server

TICK_SECONDS = 45
PROXY_WATCH_SECONDS = 3.0
# How often we check that WARP really carries the traffic (one small HTTPS request through WARP).
PATH_CHECK_SECONDS = 20
PATH_REPAIR_GAP = 120   # don't reconnect WARP more than once per 2 minutes for this
HEARTBEAT_FILE = KEEPER_LOG_FILE.parent / "heartbeat.txt"


def _heartbeat() -> None:
    """Cheap liveness signal the app checks: a running but hung keeper stops writing this."""
    try:
        HEARTBEAT_FILE.write_text(str(int(time.time())), encoding="utf-8")
    except Exception:
        pass


def _port_listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.8):
            return True
    except OSError:
        return False


def _proxy_watchdog() -> None:
    """Keep 127.0.0.1:SERVICE_PROXY_PORT served; restart the proxy whenever it disappears."""
    servers = []  # keep references so the servers are not garbage collected
    bind_failing = False
    while True:
        try:
            if not _port_listening(SERVICE_PROXY_PORT):
                try:
                    srv, bound_port, edge = start_proxy_server(SERVICE_PROXY_PORT)
                    servers.append(srv)
                    append_log(KEEPER_LOG_FILE, f"desktop/service proxy listening on 127.0.0.1:{bound_port} (edge={edge})")
                    bind_failing = False
                except Exception as exc:
                    if not bind_failing:
                        append_log(KEEPER_LOG_FILE, f"service proxy bind failed on port {SERVICE_PROXY_PORT}: {exc} (retrying)")
                        bind_failing = True
        except Exception:
            pass
        time.sleep(PROXY_WATCH_SECONDS)


def _desktop_brand_loop() -> None:
    """Keep OpenCode Desktop's limit card and extras in line with their settings (only while it's closed)."""
    time.sleep(20)
    last = ""
    while True:
        try:
            import desktop_brand
            res = desktop_brand.sync()
            if res not in ("ok", "skip") and res != last:
                append_log(KEEPER_LOG_FILE, f"desktop patches: {res}")
            last = res
        except Exception as exc:
            append_log(KEEPER_LOG_FILE, f"desktop patches error: {exc}")
        time.sleep(120)


def _extras_helper() -> None:
    """Local helper for spyhop's extras inside OpenCode Desktop (voice typing, site icons). 127.0.0.1 only."""
    try:
        import opencode_extras
        opencode_extras.serve_forever()
    except Exception as exc:
        append_log(KEEPER_LOG_FILE, f"extras helper error: {exc}")


def _opencode_service_watchdog() -> None:
    """Self-heal OpenCode's background service wiring (Desktop respawn with env-less env, config wipe).

    Runs while the app window is closed: verifies the running service's live process environment really
    uses spyhop and repairs drift through opencode_service.watchdog_tick. Only changes/failures are logged.
    """
    time.sleep(8)
    last_err = ""
    last_log = 0.0
    while True:
        try:
            from spyhop_common import is_spyhop_off
            if not is_spyhop_off() and _port_listening(SERVICE_PROXY_PORT):
                import opencode_service
                res = opencode_service.watchdog_tick(SERVICE_PROXY_PORT, enable=True)
                action = str(res.get("action") or "none")
                if action == "failed":
                    err = str(res.get("error") or "unknown error")
                    now = time.time()
                    if err != last_err or now - last_log >= 180.0:
                        append_log(KEEPER_LOG_FILE,
                                   f"OpenCode service watchdog: couldn't wire the background service: {err} "
                                   "(will retry)")
                        last_err, last_log = err, now
                elif action not in ("none", "skip"):
                    out = res.get("result") or {}
                    append_log(
                        KEEPER_LOG_FILE,
                        f"OpenCode service watchdog repaired wiring: action={out.get('action') or action} "
                        f"running={out.get('running')} verified={out.get('verified')}",
                    )
                    last_err = ""
        except Exception as exc:
            now = time.time()
            if str(exc) != last_err or now - last_log >= 180.0:
                append_log(KEEPER_LOG_FILE, f"OpenCode service watchdog error: {exc}")
                last_err, last_log = str(exc), now
        time.sleep(15)


def _egress_mode() -> str:
    try:
        from proxy_chain import get_egress_config
        return get_egress_config().get("mode", "warp")
    except Exception:
        return "warp"


def _repair_leaking_warp(warp_bin: str) -> bool:
    """WARP says Connected but sends traffic out with the real IP: reconnect, then reset the tunnel.

    A connected status is only trusted once the local proxy port 40000 is answering again in isolated scope.
    """
    scope = current_warp_scope()
    steps = (
        ("reconnecting WARP", []),
        ("resetting the WARP tunnel", [["tunnel", "endpoint", "reset"], ["tunnel", "rotate-keys"]]),
    )
    for label, extra in steps:
        append_log(KEEPER_LOG_FILE, f"WARP leak repair: {label}")
        run_warp(["disconnect"], warp_bin=warp_bin)
        time.sleep(1.0)
        for cmd in extra:
            run_warp(cmd, warp_bin=warp_bin)
        if scope == "isolated":
            apply_warp_mode("isolated", warp_bin=warp_bin)
            ensure_warp_protocol("masque", warp_bin=warp_bin)
        run_warp(["connect"], warp_bin=warp_bin)
        for _ in range(14):
            time.sleep(1.5)
            connected, _, _ = warp_status(warp_bin)
            if not connected:
                continue
            if scope == "isolated" and not warp_proxy_ready(1.0):
                continue   # still restarting the local proxy
            info = trace_warp_path(timeout=6.0)
            if info:
                record_warp_path(info)
            if info.get("warp") in ("on", "plus"):
                append_log(KEEPER_LOG_FILE, "WARP leak repair: fixed, traffic goes through WARP again")
                return True
            if info.get("warp") == "off":
                break   # connected but still leaking: next step
    append_log(
        KEEPER_LOG_FILE,
        "WARP leak repair: still not fixed. OpenCode is blocked instead of using your own IP. "
        "Try 'Repair WARP' or restart Cloudflare WARP.",
    )
    return False


def _warp_path_watch(warp_bin: str) -> None:
    """Catch WARP's silent leak: 'Connected', but its proxy sends traffic outside the tunnel."""
    time.sleep(10)
    leaks = 0
    last_repair = 0.0
    reported = False
    while True:
        try:
            if _egress_mode() in ("warp", "clean") and not is_keeper_paused():
                connected, _, _ = warp_status(warp_bin)
                scope = current_warp_scope()
                if connected and scope == "isolated" and not warp_proxy_ready(1.0):
                    # WARP may say Connected while port 40000 is down (boot, sleep, a settings change).
                    # Reconnecting/repairing once in a while restores the local proxy; no leak verdict.
                    leaks = 0
                    if time.time() - last_repair >= PATH_REPAIR_GAP:
                        last_repair = time.time()
                        append_log(KEEPER_LOG_FILE, "WARP says Connected but its local proxy (port 40000) "
                                                    "isn't answering — repairing WARP")
                        ensure_warp_connection(warp_bin, scope, timeout=28.0)
                    time.sleep(PATH_CHECK_SECONDS)
                    continue
                info = trace_warp_path(timeout=6.0) if connected else {}
                if info:
                    record_warp_path(info)
                if info.get("warp") == "off":
                    leaks += 1
                    if not reported:
                        reported = True
                        append_log(
                            KEEPER_LOG_FILE,
                            "WARP says Connected, but traffic is leaving with your own IP (warp=off). "
                            "Blocking OpenCode traffic and repairing WARP.",
                        )
                    if leaks >= 2 and time.time() - last_repair >= PATH_REPAIR_GAP and not is_keeper_paused():
                        last_repair = time.time()
                        if _repair_leaking_warp(warp_bin):
                            leaks = 0
                            reported = False
                elif info.get("warp") in ("on", "plus"):
                    if reported:
                        append_log(KEEPER_LOG_FILE, "traffic goes through WARP again")
                    leaks = 0
                    reported = False
        except Exception as exc:
            append_log(KEEPER_LOG_FILE, f"WARP path check error: {exc}")
        time.sleep(PATH_CHECK_SECONDS)


_WARP_NOTICE = {"last": "", "at": 0.0}


def _deps_warm() -> None:
    """Fresh PC: download/install missing pinned helper tools (wgcf, wireproxy, OpenCode CLI, WARP)."""
    try:
        import deps
        results = deps.ensure_all(include_webview2=False)
        line = deps.summary_line(results)
        append_log(KEEPER_LOG_FILE, f"dependency setup: {line or 'all helper tools ready'}")
        warp_bin = find_warp_cli()
        if warp_bin and _egress_mode() in ("warp", "clean"):
            ok, detail = ensure_warp_connection(warp_bin, timeout=30.0)
            if ok:
                _WARP_NOTICE["last"], _WARP_NOTICE["at"] = str(detail), time.time()
                append_log(KEEPER_LOG_FILE, f"WARP startup after install: {detail}")
    except Exception as exc:
        append_log(KEEPER_LOG_FILE, f"dependency setup error: {exc}")


def _warp_notice(detail: str) -> None:
    detail = detail or "not connected"
    now = time.time()
    if detail != _WARP_NOTICE["last"] or now - float(_WARP_NOTICE["at"] or 0) >= 180.0:
        append_log(KEEPER_LOG_FILE, f"WARP: {detail}")
        _WARP_NOTICE["last"], _WARP_NOTICE["at"] = detail, now


def ensure_connected(warp_bin: str | None = None) -> bool:
    """Verify/repair WARP through the shared serialized helper (service, scope, port 40000, throttled repair)."""
    if not warp_bin:
        warp_bin = find_warp_cli()
    if not warp_bin:
        return False
    ok, detail = ensure_warp_connection(warp_bin, timeout=30.0)
    if ok:
        if detail and detail != "connected" and not str(detail).startswith("paused"):
            _warp_notice(str(detail))
        return True
    _warp_notice(str(detail or "not connected"))
    return False


_exits_warm = threading.Event()


def _exits_supervisor() -> None:
    """Keep the per-session WARP exits daemon running and warm its tools/profile once."""
    last_log = 0.0
    while True:
        try:
            import agent_exits
            if agent_exits.exits_active():
                if not agent_exits.daemon_healthy(1.0):
                    if agent_exits.ensure_daemon(20.0):
                        append_log(KEEPER_LOG_FILE, "per-session exits daemon is up")
                    else:
                        now = time.time()
                        if now - last_log >= 300.0:
                            append_log(KEEPER_LOG_FILE, "per-session exits daemon didn't start (will retry)")
                            last_log = now
                elif not _exits_warm.is_set():
                    _exits_warm.set()

                    def _warm() -> None:
                        try:
                            ok, msg = agent_exits.prepare(timeout=120.0)
                            if ok:
                                append_log(KEEPER_LOG_FILE, "per-session exits tools/profile ready")
                            else:
                                append_log(KEEPER_LOG_FILE, f"per-session exits not ready yet: {msg}")
                                _exits_warm.clear()
                        except Exception as exc:
                            append_log(KEEPER_LOG_FILE, f"per-session exits prepare error: {exc}")
                            _exits_warm.clear()

                    threading.Thread(target=_warm, name="exits-prepare", daemon=True).start()
            elif agent_exits.daemon_healthy(0.5):
                agent_exits.shutdown_daemon()
                _exits_warm.clear()
                append_log(KEEPER_LOG_FILE, "per-session exits stopped (not in WARP mode)")
        except Exception as exc:
            now = time.time()
            if now - last_log >= 300.0:
                append_log(KEEPER_LOG_FILE, f"per-session exits supervisor error: {exc}")
                last_log = now
        time.sleep(30)


def _wireguard_loop() -> None:
    """WireGuard files (Your VPN): keep wireproxy up while they're in use, stop it otherwise (5 s tick)."""
    last_msg = ""
    while True:
        try:
            import wg_manager
            from proxy_chain import get_egress_config
            cfg = get_egress_config()
            if cfg.get("mode") == "vpn" and str(cfg.get("vpn_id") or "") == wg_manager.VPN_ID:
                ok, msg = wg_manager.ensure_running()
                if not ok and msg != "busy" and msg != last_msg:
                    append_log(KEEPER_LOG_FILE, f"WireGuard: {msg}")
                last_msg = "" if ok else msg
            elif wg_manager.running_conf():
                wg_manager.stop()
                last_msg = ""
                append_log(KEEPER_LOG_FILE, "WireGuard files not in use any more: wireproxy stopped")
        except Exception as exc:
            append_log(KEEPER_LOG_FILE, f"WireGuard error: {exc}")
        time.sleep(5)


def main() -> int:
    ensure_dirs()
    from spyhop_common import is_spyhop_off
    if is_spyhop_off():   # the user turned spyhop off: the logon task must not bring it back
        return 0
    mutex = acquire_mutex(MUTEX_KEEPER)
    if mutex is None:
        return 0

    warp_bin = find_warp_cli()
    append_log(KEEPER_LOG_FILE, f"keeper up (tick={TICK_SECONDS}s, warp={'found' if warp_bin else 'none'})")
    _heartbeat()

    # 1. ALWAYS keep the desktop/service proxy on port 41987 alive so OpenCode can route in all modes.
    # A watchdog (re)binds it within seconds whenever nothing is listening (e.g. the port was held by
    # another process that exited), which is what previously caused long ECONNREFUSED outages.
    threading.Thread(target=_proxy_watchdog, daemon=True).start()
    threading.Thread(target=_desktop_brand_loop, daemon=True).start()
    threading.Thread(target=_extras_helper, daemon=True).start()
    threading.Thread(target=_wireguard_loop, daemon=True).start()
    threading.Thread(target=_opencode_service_watchdog, daemon=True).start()
    threading.Thread(target=_exits_supervisor, daemon=True).start()
    threading.Thread(target=_deps_warm, name="deps-warm", daemon=True).start()
    if warp_bin:
        threading.Thread(target=_warp_path_watch, args=(warp_bin,), daemon=True).start()
    for _ in range(40):
        if _port_listening(SERVICE_PROXY_PORT):
            break
        time.sleep(0.25)

    # On startup, bring WARP up through the shared serialized repair helper (service start, mode,
    # protocol, port 40000 readiness). No more blind 8-second key-rotation loops.
    if warp_bin and _egress_mode() in ("warp", "clean"):
        ok, detail = ensure_warp_connection(warp_bin, timeout=30.0)
        append_log(KEEPER_LOG_FILE, f"WARP startup check: {detail if ok else (detail or 'not connected')}")
        if ok:
            _WARP_NOTICE["last"], _WARP_NOTICE["at"] = str(detail), time.time()

    while True:
        try:
            _heartbeat()
            mode = "warp"
            try:
                from proxy_chain import get_egress_config
                mode = get_egress_config().get("mode", "warp")
            except Exception:
                pass


            if mode in ("warp", "clean"):
                if not warp_bin:
                    warp_bin = find_warp_cli()
                if warp_bin and not is_keeper_paused():
                    ensure_connected(warp_bin)
                    if is_admin() and (
                        os.environ.get("SPYHOP_FIREWALL_KILLSWITCH") == "1"
                        or is_killswitch_installed()
                    ):
                        if not is_killswitch_installed():
                            install_killswitch()
            elif mode == "tor":
                # Ensure Tor daemon is healthy if managed
                try:
                    from tor_manager import get_active_tor_target, is_portable_tor_running, start_portable_tor
                    if not get_active_tor_target() and is_portable_tor_running():
                        start_portable_tor()
                except Exception:
                    pass
        except Exception as exc:
            append_log(KEEPER_LOG_FILE, f"keeper error: {exc}")
        time.sleep(TICK_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
