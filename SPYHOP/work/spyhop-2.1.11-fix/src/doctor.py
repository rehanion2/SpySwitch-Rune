"""Doctor: health check for WARP tunnel, background workers/tasks, helper tools and the lane shim."""

from __future__ import annotations

import json
import shutil
import socket
import sys
from pathlib import Path

from spyhop_common import (
    BIN_DIR,
    GUARD_STATE_FILE,
    IS_WINDOWS,
    MUTEX_GUARD,
    MUTEX_KEEPER,
    VERSION,
    SERVICE_PROXY_PORT,
    TASK_GUARD,
    TASK_KEEPER,
    find_opencode_cli,
    find_warp_cli,
    get_egress_v6,
    get_warp_local_v6,
    is_cloudflare_v6,
    is_mutex_held,
    normalize_v6_64,
    task_exists,
    warp_status,
)
from spyhop_firewall import is_killswitch_installed


_COUNTS = {"ok": 0, "warn": 0, "bad": 0}


def _ok(msg: str) -> None:
    _COUNTS["ok"] += 1
    print(f"  [OK] {msg}")


def _warn(msg: str) -> None:
    _COUNTS["warn"] += 1
    print(f"  [!]  {msg}")


def _bad(msg: str) -> None:
    _COUNTS["bad"] += 1
    print(f"  [X]  {msg}")


def _is_mutex_held(name: str) -> bool:
    try:
        return is_mutex_held(name)
    except Exception:
        return False


def _info(msg: str) -> None:
    print(f"  [i]  {msg}")


def _task_exists(task_name: str) -> bool:
    try:
        return task_exists(task_name)
    except Exception:
        return False


def _down_hint(worker: str, task_name: str) -> str:
    if IS_WINDOWS:
        return f"{worker} down (task installed) — run: schtasks /Run /TN {task_name}"
    return f"{worker} down (autostart entry installed) — run: {worker} or re-run Install / Repair in the app"


def main() -> int:
    # Force UTF-8 output safely on Windows consoles
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    print("")
    print("  ======================================")
    print(f"  spyhop {VERSION} - doctor")
    print("  ======================================")
    print("")

    # 1. Keeper status
    if _is_mutex_held(MUTEX_KEEPER):
        _ok("warp-keeper process: running")
    elif _task_exists(TASK_KEEPER):
        _bad(_down_hint("warp-keeper", TASK_KEEPER))
    else:
        _bad("warp-keeper not running & startup entry missing — press Install / Repair in the app")

    # 2. Egress Mode Check (WARP, Tor, or Custom Proxy)
    mode = "warp"
    from spyhop_common import current_warp_scope
    warp_scope = current_warp_scope()
    try:
        from proxy_chain import get_egress_config
        mode = get_egress_config().get("mode", "warp")
    except Exception:
        pass

    print(f"  [i]  active egress mode: {mode.upper()} (scope: {warp_scope})")

    if mode == "tor":
        try:
            from tor_manager import get_active_tor_target, is_portable_tor_running, test_socks5_alive
            tor_target = get_active_tor_target()
            if tor_target:
                alive = test_socks5_alive(tor_target[1], host=tor_target[0])
                if alive:
                    _ok(f"Tor SOCKS5 listening on {tor_target[0]}:{tor_target[1]}")
                else:
                    _warn(f"Tor process detected on {tor_target[0]}:{tor_target[1]}, but SOCKS5 probe failed")
            elif is_portable_tor_running():
                _warn("Tor is starting up — establishing circuit...")
            else:
                _bad("Tor daemon not running — click 'Start Portable Tor' in app")
        except Exception as exc:
            _bad(f"Tor check error: {exc}")

    elif mode == "vpn":
        try:
            from proxy_chain import get_egress_config
            from vpn_detect import get_vpn, vpn_bind_address, vpn_exit_ip
            vid = str(get_egress_config().get("vpn_id") or "")
            name = (get_vpn(vid) or {}).get("name", vid or "?")
            if vpn_bind_address(vid, max_age=0):
                _ok(f"VPN app: {name} connected (exit IP {vpn_exit_ip(vid) or '?'})")
            else:
                _bad(f"VPN app: {name} is not connected — connect it in its app")
        except Exception as exc:
            _bad(f"VPN check error: {exc}")

    elif mode == "custom":
        try:
            from proxy_chain import get_current_custom_proxy, parse_proxy_list
            phost, pport, idx, total = get_current_custom_proxy()
            _ok(f"custom proxy pool active: node #{idx+1}/{total} ({phost}:{pport})")
        except Exception as exc:
            _bad(f"custom proxy configuration error: {exc}")

    else:
        # WARP Mode Check
        warp_bin = find_warp_cli()
        if not warp_bin:
            _warn("warp-cli.exe not found — install Cloudflare WARP, or switch to Tor / Custom Proxy mode")
        else:
            connected, warp_m, raw = warp_status(warp_bin)
            if connected:
                mode_tag = f" (mode: {warp_m})" if warp_m else ""
                _ok(f"warp tunnel: connected{mode_tag}")
            else:
                _bad(f"warp not connected ({raw or 'unknown'}) — run: spyhop-hop, or press Fix everything in the app")

        if warp_scope == "isolated":
            try:
                from tor_manager import test_socks5_alive
                if test_socks5_alive(40000, host="127.0.0.1"):
                    _ok("WARP isolated SOCKS5 proxy: active on 127.0.0.1:40000 (app-only mode)")
                elif connected:
                    _ok("WARP running in Full TUN mode (adapter-bound IPv6 active) — port 40000 proxy bypassed")
                else:
                    _warn("WARP isolated port 40000 not responding — click Auto-Heal or Rotate in app")
            except Exception:
                pass
        else:
            local_v6 = get_warp_local_v6()
            if local_v6:
                _ok(f"WARP adapter IPv6: {local_v6}")
            else:
                _warn("CloudflareWARP adapter IPv6 missing — switch to App-Only (Isolated) mode or check WARP TUN adapter")

    # 4. External egress check
    egress = get_egress_v6(timeout=8.0)
    if egress:
        prefix = normalize_v6_64(egress)
        if is_cloudflare_v6(egress):
            _ok(f"egress is cloudflare (warp): {prefix}/64")
        else:
            _ok(f"egress IP verified: {egress}")
    else:
        _warn("no external egress check response (offline, tunnel still connecting, or IPv4 only)")

    # 5. Guard status
    if _is_mutex_held(MUTEX_GUARD):
        _ok("zen-guard process: running")
    elif _task_exists(TASK_GUARD):
        _bad(_down_hint("zen-guard", TASK_GUARD))
    else:
        _bad("zen-guard not running & startup entry missing — press Install / Repair in the app")

    if GUARD_STATE_FILE.is_file():
        try:
            data = json.loads(GUARD_STATE_FILE.read_text(encoding="utf-8"))
            hops = data.get("hops", 0)
            bl_count = len([x for x in data.get("blacklist", []) if x])
            print(f"       rotations so far: {hops} · blacklisted /64s: {bl_count}")
            import time
            if float(data.get("backoff_until", 0) or 0) > time.time():
                try:
                    from zen_guard import used_up_line
                    _warn(f"auto-rotation is paused for a few minutes: {used_up_line()}")
                except Exception:
                    _warn("auto-rotation is paused for a few minutes: every address tried today is used up")
        except Exception as exc:
            print(f"       guard state unreadable: {exc}")

    # 6. Firewall kill-switch (optional admin rule)
    if is_killswitch_installed():
        _ok("firewall kill-switch (leak blocker): installed")
    else:
        _warn("firewall kill-switch not installed (proxy still fails closed via WARP IPv6 bind; run install.bat as Admin to add firewall rule)")

    # 7. Real opencode binary + PATH shim check
    real_oc = find_opencode_cli()
    if real_oc:
        _ok(f"real opencode CLI: {real_oc}")
    else:
        _bad("real opencode CLI not found (it downloads automatically on first run / Install / Repair)")

    # 7b. Pinned helper tools (auto-downloaded when needed)
    try:
        import deps
        wg = deps.find_wgcf()
        wp = deps.find_wireproxy()
        if wg and wp:
            _ok(f"helper tools: wgcf + wireproxy ready ({deps.TOOLS_DIR})")
        else:
            _warn("helper tools wgcf/wireproxy aren't downloaded yet — they install automatically when needed")
    except Exception as exc:
        _warn(f"helper tools check failed: {exc}")

    # 7c. Per-session WARP exits daemon (in WARP/clean mode)
    try:
        import agent_exits
        if agent_exits.exits_active():
            if agent_exits.wgcf_exe().is_file() and agent_exits.wireproxy_exe().is_file():
                _ok(f"per-session exit tools ready: {agent_exits.BIN_DIR()}")
            else:
                _warn("per-session exit tools (wgcf/wireproxy) not downloaded yet — "
                      "they fetch automatically on first use")
            if agent_exits.daemon_healthy(1.0):
                st = agent_exits.status()
                agents = [a for a in (st.get("agents") or []) if isinstance(a, dict) and a.get("live")]
                _ok(f"per-session exits daemon: running (control port "
                    f"{st.get('control_port') or agent_exits._control_port()}, {len(agents)} live session exit(s), "
                    f"{int(st.get('backends') or 0)} tunnel backend(s))")
                for a in agents[:5]:
                    _info(f"  {str(a.get('key') or '?')[:34]} -> 127.0.0.1:{a.get('port')} "
                          f"({a.get('ip') or 'pending'})")
            else:
                _warn("per-session exits daemon isn't running — the keeper starts it automatically in WARP mode")
        else:
            _info("per-session exits inactive (not in WARP/clean mode or disabled)")
    except Exception as exc:
        _warn(f"per-session exits check failed: {exc}")

    # 8. OpenCode Desktop / background service proxy integration (read-only live verification)
    proxy_up = False
    try:
        with socket.create_connection(("127.0.0.1", SERVICE_PROXY_PORT), timeout=1.5):
            proxy_up = True
    except OSError:
        pass
    ocsvc = None
    try:
        import opencode_service
        ocsvc = opencode_service.snapshot(enable=True, proxy_port=SERVICE_PROXY_PORT)
    except Exception as exc:
        _warn(f"OpenCode service check failed: {exc}")
    if ocsvc is not None:
        cfg = ocsvc.get("config") or {}
        svc = ocsvc.get("service") or {}
        cli = ocsvc.get("cli") or {}
        desk = ocsvc.get("desktop") or {}
        issues = set(ocsvc.get("issues") or [])
        cfg_status = str(cfg.get("status") or "?")
        if cfg_status == "ok" and cfg.get("valid"):
            if cfg.get("desired_ok"):
                _ok(f"OpenCode service.json: valid and wired to 127.0.0.1:{SERVICE_PROXY_PORT}")
            else:
                _bad("OpenCode service.json: valid but NOT wired to spyhop ("
                     + ("; ".join(str(r) for r in (cfg.get("desired_reasons") or [])) or "proxy env missing")
                     + ") — press Fix everything in the app")
        elif cfg_status == "missing":
            _warn(f"OpenCode service.json is missing ({ocsvc.get('config_file')}) — press Install / Repair in the app")
        elif cfg_status in ("bad_json", "bad_schema", "empty"):
            _bad(f"OpenCode service.json is {cfg_status.replace('_', ' ')}: {cfg.get('issue') or 'invalid'} — "
                 "press Repair in the app (spyhop backs the file up first)")
        else:
            _bad(f"OpenCode service.json can't be read: {cfg.get('issue') or cfg_status}")
        if cfg.get("repairs_needed"):
            _warn("OpenCode service.json has invalid fields to rewrite: "
                  + ", ".join(str(x) for x in cfg["repairs_needed"][:4]))
        if cli.get("old_v1"):
            _bad(f"OpenCode CLI v{cli.get('version') or '1.x'} is v1: free models need OpenCode v2 — "
                 "install the current OpenCode from opencode.ai/download")
        elif cli.get("supports_service"):
            _ok(f"OpenCode CLI v{cli.get('version') or '?'}: v2 background service supported ({cli.get('path')})")
        else:
            _bad(f"OpenCode v2 CLI not found ({cli.get('error') or 'missing'})")
        if desk.get("installed"):
            _info(f"OpenCode Desktop: {desk.get('path')}")
        if svc.get("running"):
            ver = svc.get("version") or "?"
            pid_txt = svc.get("pid") or "?"
            if svc.get("healthy") and svc.get("live_env_ok") is True:
                _ok(f"OpenCode background service (PID {pid_txt}, v{ver}): healthy and live-verified using spyhop")
            elif svc.get("healthy") and svc.get("live_env_ok") is None:
                _warn(f"OpenCode background service (PID {pid_txt}, v{ver}): running, but its live environment "
                      f"couldn't be read ({'; '.join(svc.get('live_env_reasons') or []) or 'unavailable'})")
            elif svc.get("healthy"):
                _bad(f"OpenCode background service (PID {pid_txt}, v{ver}): running WITHOUT spyhop "
                     f"({'; '.join(svc.get('live_env_reasons') or []) or 'direct connection'}) — "
                     "press Restart service in the app")
            else:
                _bad(f"OpenCode background service (PID {pid_txt}, v{ver}): unhealthy "
                     f"({svc.get('error') or 'not answering'}) — press Restart service in the app")
            if "service_port_busy" in issues:
                holders = [f"{p.get('name') or 'program'} (PID {p.get('pid')})"
                           for p in (svc.get("port_pids") or []) if not p.get("is_opencode_service")]
                _warn(f"OpenCode service port {svc.get('port')} is also held by another program: "
                      + (", ".join(holders) or "unknown"))
        elif svc.get("registered_version") or "service_unhealthy" in issues:
            _warn(f"OpenCode background service isn't running (last version {svc.get('registered_version') or '?'}) "
                  "— it will start wired when OpenCode starts")
        else:
            _warn("OpenCode background service isn't running — it will start wired when OpenCode starts")
        if not proxy_up:
            _warn(f"Desktop/service proxy not listening on 127.0.0.1:{SERVICE_PROXY_PORT} — restart {TASK_KEEPER} "
                  "(or press Fix everything in the app)")
        elif ocsvc.get("wired"):
            _ok(f"OpenCode Desktop & background service -> protected lane (127.0.0.1:{SERVICE_PROXY_PORT})")
        elif ocsvc.get("config_wired") and not ocsvc.get("service_wired"):
            _warn(f"OpenCode service.json is wired, but the running service isn't verified using "
                  f"127.0.0.1:{SERVICE_PROXY_PORT} — press Restart service in the app")
        else:
            _warn(f"service proxy listening on 127.0.0.1:{SERVICE_PROXY_PORT}, but OpenCode isn't wired to it — "
                  "press Fix everything in the app")

    which_oc = shutil.which("opencode")
    shim_name = "opencode.cmd" if IS_WINDOWS else "opencode"
    expected_shim = str(BIN_DIR / shim_name).lower()
    if which_oc and which_oc.lower() == expected_shim:
        _ok(f"opencode on PATH -> lane ({which_oc})")
    elif which_oc:
        _warn(f"opencode on PATH resolves to {which_oc} instead of {BIN_DIR / shim_name} — "
              f"open a new terminal or move {BIN_DIR} earlier in PATH")
    else:
        _warn(f"opencode not on PATH — add {BIN_DIR} to {'User PATH' if IS_WINDOWS else 'PATH'}")

    print("")
    if _COUNTS["bad"]:
        print(f"  {_COUNTS['bad']} check(s) failed, {_COUNTS['warn']} warning(s). Fix the [X] lines above.")
        return 1
    if _COUNTS["warn"]:
        print(f"  ready, with {_COUNTS['warn']} warning(s). run `opencode` from a fresh terminal.")
    else:
        print("  all [OK] = ready. run `opencode` from a fresh terminal.")
    print("")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
