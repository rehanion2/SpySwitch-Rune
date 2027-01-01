"""spyhop Lane for Windows: launches opencode through an ephemeral WARP IPv6-pinned proxy."""

from __future__ import annotations

import os
import subprocess
import sys
import time

from spyhop_common import (
    DEST_DIR,
    append_log,
    find_opencode_cli,
    find_opencode_desktop,
    find_warp_cli,
    get_warp_local_v6,
    opencode_cli_supports_standalone,
    run_warp,
)
from zen_proxy import start_proxy_server

LANE_LOG_FILE = DEST_DIR / "logs" / "lane.log"

_NO_TUNNEL_CMDS = {
    "service",
    "upgrade",
    "update",
    "uninstall",
    "debug",
}
# Subcommands that reject the root --standalone flag. They still need the proxy, so they
# stay out of _NO_TUNNEL_CMDS: Switch Console runs `opencode acp` (its OpenCode 2 adapter)
# and `opencode serve` (provider sign-in / health probes) through this wrapper.
_NO_STANDALONE_CMDS = {"acp", "serve"}
_INFO_FLAGS = {"--help", "-h", "--version", "-v", "--completions"}


def _needs_tunnel(args: list[str]) -> bool:
    if any(a in _INFO_FLAGS or a.startswith("--completions=") for a in args):
        return False
    for a in args:
        if not a.startswith("-"):
            return a not in _NO_TUNNEL_CMDS
    return True


def _should_add_standalone(args: list[str], cli: str | None = None) -> bool:
    if any(
        a in ("--standalone", "--server") or a.startswith("--server=")
        for a in args
    ):
        return False
    for a in args:
        if not a.startswith("-"):
            if a in _NO_STANDALONE_CMDS:
                return False
            break
    if not _needs_tunnel(args):
        return False
    if cli is not None and not opencode_cli_supports_standalone(cli):
        _lane_log(f"CLI does not advertise --standalone; launching without it: {cli}")
        return False
    return True


def _usable_stream(stream):
    try:
        if stream is not None and stream.fileno() >= 0:
            return stream
    except Exception:
        pass
    return None


def _is_interactive() -> bool:
    """True when standard output or error is a live terminal (TTY).

    stdin is deliberately not checked: PyInstaller's windowed bootloader reports a console
    stdin even when the wrapper was started with redirected pipes, while stdout/stderr
    correctly reflect the real destination.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and stream.fileno() >= 0 and stream.isatty():
                return True
        except Exception:
            pass
    return False


def _run_inherited(cmd: list[str], env: dict | None = None) -> int:
    """Run the real CLI with our own stdio streams wired through explicitly.

    A windowed (PyInstaller --noconsole) process on Windows does not pass its inherited
    stdout/stderr pipes to a child started with subprocess defaults. Switch Console and
    redirected shells start the wrapper with pipes, so OpenCode's output (`--version`,
    `serve` readiness, ACP JSON-RPC over stdio) has to be attached to the same streams.
    """
    kwargs: dict = {}
    stdin = _usable_stream(sys.stdin)
    stdout = _usable_stream(sys.stdout)
    stderr = _usable_stream(sys.stderr)
    if stdin is not None:
        kwargs["stdin"] = stdin
    if stdout is not None:
        kwargs["stdout"] = stdout
    if stderr is not None:
        kwargs["stderr"] = stderr
    # A windowed parent has no console: a console-subsystem child (opencode.exe, cmd.exe)
    # would allocate a brand-new visible terminal window unless we suppress it. Only do
    # so for non-interactive pipes/redirects; a real TTY keeps its console behaviour.
    if os.name == "nt" and not _is_interactive():
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.run(cmd, env=env, **kwargs).returncode


def _ensure_tunnel_up() -> bool:
    """Ensure upstream network lane (WARP, Tor, or Custom Proxy) is accessible."""
    try:
        from proxy_chain import get_egress_config
        cfg = get_egress_config()
        mode = cfg.get("mode", "warp")
        if mode in ("tor", "custom"):
            return True
        from spyhop_common import current_warp_scope
        scope = current_warp_scope()
        if scope == "isolated":
            import socket
            try:
                with socket.create_connection(("127.0.0.1", 40000), timeout=0.5):
                    return True
            except OSError:
                pass
    except Exception:
        pass

    v6 = get_warp_local_v6()
    if v6:
        return True

    warp = find_warp_cli()
    if not warp:
        return True  # zen-proxy provides seamless dual-stack fallback

    from spyhop_common import LANE_DIR
    is_strict = os.environ.get("SPYHOP_STRICT_PROXY") == "1" or (LANE_DIR / "strict_proxy.flag").is_file()
    if not is_strict:
        return True  # zen-proxy auto-routes with resilient direct fallback

    return False


def _lane_log(message: str) -> None:
    try:
        append_log(LANE_LOG_FILE, message)
    except Exception:
        pass


def _exit_identity(args: list[str], desktop_mode: bool) -> dict | None:
    """Per-session/per-agent identity for this launch, or None to use the shared lane."""
    try:
        import agent_exits
        if not agent_exits.exits_active():
            return None
        identity = agent_exits.resolve_launch_identity(args, desktop=desktop_mode)
        if not identity.get("key"):
            return None
        return identity
    except Exception as exc:
        _lane_log(f"exits identity check failed, using shared lane: {exc}")
        return None


def _start_lane_proxy(args: list[str], desktop_mode: bool):
    """Start the proxy this launch should use.

    Returns (cleanup, proxy_url, kind, identity). When the per-session exits daemon can
    provide a stable gateway for this session/agent, that gateway is used so every chat or
    agent leaves through its own WARP address. Otherwise the shared ephemeral proxy (or the
    daemon's shared lane) is used, matching the previous behavior.
    """
    identity = _exit_identity(args, desktop_mode)
    if identity:
        key = str(identity.get("key") or "")
        try:
            import agent_exits
            port, reply = agent_exits.ensure_for_launch(
                key,
                name=str(identity.get("name") or ""),
                session_id=str(identity.get("session_id") or ""),
                pid=os.getpid(),
                timeout=100.0,
            )
            if port:
                _lane_log(f"lane {identity.get('kind')}={key} -> per-exit gateway 127.0.0.1:{port}")
                return (lambda: None), f"http://127.0.0.1:{port}", "exits", identity
            _lane_log(f"per-session exit unavailable for {key}, using shared lane: {reply.get('error')}")
        except Exception as exc:
            _lane_log(f"per-session exit error for {key}, using shared lane: {exc}")

    srv, port, _edge = start_proxy_server(0)
    return (lambda: (srv.shutdown(), srv.server_close())), f"http://127.0.0.1:{port}", "zen_proxy", identity


def main() -> int:
    args = sys.argv[1:]

    desktop_mode = False
    if args and args[0] == "--spyhop-desktop":
        desktop_mode = True
        args = args[1:]

    if desktop_mode:
        target = find_opencode_desktop()
        if not target:
            print("OpenCode.exe desktop app not found.", file=sys.stderr)
            return 1
    else:
        target = find_opencode_cli()
        if not target:
            print(
                "opencode CLI binary not found — set SPYHOP_REAL_BIN or reinstall OpenCode.",
                file=sys.stderr,
            )
            return 1
    _lane_log(f"lane target={target} desktop={int(desktop_mode)} args={len(args)}")

    from spyhop_common import is_spyhop_off
    if is_spyhop_off():   # master switch off: plain OpenCode on the normal connection
        launch = [target, *args]
        if target.lower().endswith((".cmd", ".bat")):
            launch = [os.environ.get("COMSPEC", "cmd.exe"), "/c", *launch]
        rc = _run_inherited(launch)
        _lane_log(f"lane exit={rc}")
        return rc

    if not _needs_tunnel(args) and not desktop_mode:
        cmd = [target, *args]
        if target.lower().endswith((".cmd", ".bat")):
            cmd = [os.environ.get("COMSPEC", "cmd.exe"), "/c", *cmd]
        rc = _run_inherited(cmd)
        _lane_log(f"lane exit={rc}")
        return rc

    if not _ensure_tunnel_up():
        print(
            "[zen-lane] Network tunnel is not accessible (fail-closed strict mode is active).\n"
            "Disable Strict Mode or run: spyhop-doctor",
            file=sys.stderr,
        )
        return 1

    cleanup_proxy, proxy_url, _proxy_kind, _identity = _start_lane_proxy(args, desktop_mode)
    env = os.environ.copy()
    env["HTTPS_PROXY"] = proxy_url
    env["HTTP_PROXY"] = proxy_url
    env["https_proxy"] = proxy_url
    env["http_proxy"] = proxy_url
    env["NO_PROXY"] = "127.0.0.1,localhost,::1"
    env["no_proxy"] = "127.0.0.1,localhost,::1"

    launch_args = list(args)
    if desktop_mode:
        launch_args = [f"--proxy-server={proxy_url}", *launch_args]
    elif _should_add_standalone(launch_args, target):
        launch_args = ["--standalone", *launch_args]

    cmd = [target, *launch_args]
    if target.lower().endswith((".cmd", ".bat")):
        cmd = [os.environ.get("COMSPEC", "cmd.exe"), "/c", *cmd]

    try:
        rc = _run_inherited(cmd, env=env)
        _lane_log(f"lane exit={rc}")
        return rc
    except KeyboardInterrupt:
        _lane_log("lane exit=130")
        return 130
    finally:
        try:
            cleanup_proxy()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
