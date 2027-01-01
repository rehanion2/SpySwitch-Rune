"""Per-session / per-agent WARP exits for standalone spyhop.

OpenCode can run several chats (sessions) and agents at the same time. Each one should
leave through its own Cloudflare WARP address instead of sharing one. This module keeps a
small pool of pinned wireproxy backends (one wgcf profile, random WARP endpoint per
backend), gives every session/agent a stable localhost gateway port, and lets the guard
rotate only the gateway whose chat hit a limit while the others keep working.

All data stays under %LOCALAPPDATA%/spyhop/exits (or $XDG_DATA_HOME/spyhop/exits); it
never reads or writes SpySwitch's internal data.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import ipaddress
import json
import os
import random
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

from spyhop_common import (
    CREATE_NO_WINDOW,
    DEST_DIR,
    IS_WINDOWS,
    append_log,
    ensure_dirs,
)

CREATE_NO_WINDOW = CREATE_NO_WINDOW if IS_WINDOWS else 0
DETACHED_PROCESS = 0x00000008 if IS_WINDOWS else 0
TRACE_HOST = "cloudflare.com"
TRACE_PATH = "/cdn-cgi/trace"
CONTROL_PORT = 41990

ENDPOINTS: list[str] = []
for _last in range(1, 9):
    ENDPOINTS.append(f"162.159.192.{_last}:2408")
for _last in range(1, 7):
    ENDPOINTS.append(f"162.159.195.{_last}:2408")
for _net in (96, 97, 98, 99):
    for _last in range(1, 7):
        ENDPOINTS.append(f"188.114.{_net}.{_last}:2408")

DEFAULT_CONFIG = {
    "enabled": True,
    "control_port": CONTROL_PORT,
    "gateway_port_start": 51200,
    "gateway_port_end": 51399,
    "backend_port_start": 59000,
    "backend_port_end": 61999,
    "spawn_batch": 2,
    "max_parallel_spawn": 2,
    "trace_timeout": 8,
    "proxy_start_timeout": 6,
    "register_timeout": 60,
    "burnt_ttl_minutes": 180,
    "agent_idle_minutes": 1440,
    "drain_seconds": 5,
    "maintain_interval_seconds": 8,
    "idle_exit_seconds": 0,
}

_SPAWN_LOCK = threading.Lock()
_CONTROL_LOCK = threading.Lock()
_DAEMON_PROC: subprocess.Popen | None = None


def data_root() -> Path:
    override = os.environ.get("SPYHOP_EXITS_DATA", "").strip()
    if override:
        return Path(override)
    return DEST_DIR / "exits"


def _paths() -> dict[str, Path]:
    root = data_root()
    return {
        "root": root,
        "backends": root / "backends",
        "logs": root / "logs",
        "profile": root / "profile",
        "bin": root / "bin",
        "state": root / "state.json",
        "config": root / "config.json",
        "lock": root / "state.lock",
        "profile_lock": root / "profile.lock",
        "daemon": root / "daemon.json",
        "heartbeat": root / "heartbeat.txt",
        "log": root / "logs" / "exits.log",
    }


def BIN_DIR() -> Path:
    return _paths()["bin"]


def _log(message: str) -> None:
    try:
        p = _paths()["log"]
        p.parent.mkdir(parents=True, exist_ok=True)
        append_log(p, message)
    except Exception:
        pass


def ensure_layout() -> dict[str, Path]:
    paths = _paths()
    for key in ("root", "backends", "logs", "profile", "bin"):
        paths[key].mkdir(parents=True, exist_ok=True)
    return paths


def _load_json(path: Path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def _save_json(path: Path, data) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def _config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        data = _load_json(_paths()["config"], {})
        if isinstance(data, dict):
            cfg.update(data)
    except Exception:
        pass
    env_port = os.environ.get("SPYHOP_EXITS_CONTROL_PORT", "").strip()
    if env_port.isdigit():
        cfg["control_port"] = int(env_port)
    if os.environ.get("SPYHOP_EXITS_DISABLE", "").strip().lower() in ("1", "true", "on", "yes"):
        cfg["enabled"] = False
    for key in (
        "control_port", "gateway_port_start", "gateway_port_end", "backend_port_start",
        "backend_port_end", "spawn_batch", "max_parallel_spawn", "trace_timeout",
        "proxy_start_timeout", "register_timeout", "burnt_ttl_minutes",
        "agent_idle_minutes", "drain_seconds", "maintain_interval_seconds", "idle_exit_seconds",
    ):
        try:
            cfg[key] = int(cfg[key])
        except Exception:
            cfg[key] = DEFAULT_CONFIG[key]
    return cfg


@contextlib.contextmanager
def _file_lock(path: Path, timeout: float = 60.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR)
    try:
        if os.name == "nt":
            import msvcrt
            deadline = time.time() + timeout
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.time() >= deadline:
                        raise TimeoutError(f"lock timeout: {path.name}")
                    time.sleep(0.05)
            try:
                yield
            finally:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _state_lock(timeout: float = 60.0):
    with _file_lock(_paths()["lock"], timeout=timeout):
        yield


def _default_state() -> dict:
    return {
        "version": 1,
        "agents": {},
        "backends": {},
        "burnt": {},
        "port_next": None,
        "stats": {"backends_started": 0, "rotations": 0, "walls": 0},
    }


def load_state() -> dict:
    data = _load_json(_paths()["state"], None)
    state = _default_state()
    if isinstance(data, dict):
        state.update(data)
        for key in ("agents", "backends", "burnt"):
            if not isinstance(state.get(key), dict):
                state[key] = {}
        stats = _default_state()["stats"]
        if isinstance(state.get("stats"), dict):
            stats.update(state["stats"])
        state["stats"] = stats
    return state


def save_state(state: dict) -> None:
    _save_json(_paths()["state"], state)


def _mutate(fn):
    with _state_lock():
        state = load_state()
        result = fn(state)
        save_state(state)
        return result


def port_open(port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def free_port(start: int = 0, end: int = 0) -> int:
    if start and end and end >= start:
        for _ in range(min(200, end - start + 1)):
            port = random.randint(start, end)
            if not port_open(port, timeout=0.05):
                return port
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def pid_alive(pid: int) -> bool:
    pid = int(pid or 0)
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong(0)
                if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == 259
            finally:
                k32.CloseHandle(handle)
        except Exception:
            pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def stop_pid(pid: int) -> None:
    pid = int(pid or 0)
    if pid <= 0 or pid == os.getpid():
        return
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(0x0001 | 0x1000, False, pid)
            if handle:
                try:
                    k32.TerminateProcess(handle, 1)
                finally:
                    k32.CloseHandle(handle)
            deadline = time.time() + 1.5
            while time.time() < deadline and pid_alive(pid):
                time.sleep(0.05)
            return
        except Exception:
            pass
    try:
        os.kill(pid, 15)
    except OSError:
        pass


# --------------------------------------------------------------------------- tools / profile

def wgcf_exe() -> Path:
    return _paths()["bin"] / ("wgcf.exe" if os.name == "nt" else "wgcf")


def wireproxy_exe() -> Path:
    return _paths()["bin"] / ("wireproxy.exe" if os.name == "nt" else "wireproxy")


def profile_conf_path() -> Path:
    return _paths()["profile"] / "wgcf-profile.conf"


def _ensure_tools() -> None:
    import deps
    ok, msg = deps.ensure_wgcf(_paths()["bin"])
    if not ok:
        raise RuntimeError(msg)
    ok, msg = deps.ensure_wireproxy(_paths()["bin"])
    if not ok:
        raise RuntimeError(msg)


def ensure_profile(timeout: float | None = None) -> Path:
    """Create the shared wgcf profile once; every backend reuses it with a fresh endpoint."""
    cfg = _config()
    timeout = float(timeout or cfg["register_timeout"])
    paths = ensure_layout()
    conf = profile_conf_path()
    if conf.is_file():
        try:
            text = conf.read_text(encoding="utf-8", errors="replace")
            if "PrivateKey" in text and "Endpoint" in text and "Address" in text:
                return conf
        except Exception:
            pass
    if not wgcf_exe().is_file() or not wireproxy_exe().is_file():
        _ensure_tools()
    wgcf = wgcf_exe()
    with _file_lock(paths["profile_lock"], timeout=max(30.0, timeout + 10)):
        if conf.is_file():
            try:
                text = conf.read_text(encoding="utf-8", errors="replace")
                if "PrivateKey" in text and "Endpoint" in text and "Address" in text:
                    return conf
            except Exception:
                pass
        folder = paths["profile"]
        folder.mkdir(parents=True, exist_ok=True)
        account = folder / "wgcf-account.toml"
        if not account.is_file():
            name = "spyhop-standalone-" + secrets.token_hex(3)
            try:
                r = subprocess.run(
                    [str(wgcf), "register", "--accept-tos", "--name", name, "--config", str(account)],
                    cwd=str(folder), capture_output=True, text=True, errors="replace",
                    timeout=timeout, creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
                )
            except subprocess.TimeoutExpired:
                raise RuntimeError("wgcf register timed out")
            if r.returncode != 0 or not account.is_file():
                tail = ((r.stdout or "") + (r.stderr or ""))[-240:].replace("\n", " ")
                raise RuntimeError(f"wgcf register failed ({r.returncode}): {tail}")
        try:
            r = subprocess.run(
                [str(wgcf), "generate", "--config", str(account), "--profile", str(conf)],
                cwd=str(folder), capture_output=True, text=True, errors="replace",
                timeout=min(30.0, timeout), creationflags=CREATE_NO_WINDOW,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("wgcf generate timed out")
        if r.returncode != 0 or not conf.is_file():
            tail = ((r.stdout or "") + (r.stderr or ""))[-240:].replace("\n", " ")
            raise RuntimeError(f"wgcf generate failed ({r.returncode}): {tail}")
        _log("wgcf profile ready")
        return conf


def _endpoint_profile(profile_text: str, endpoint: str, target: Path) -> None:
    lines = profile_text.splitlines()
    out = []
    replaced = False
    for line in lines:
        if re.match(r"\s*Endpoint\s*=", line):
            out.append(f"Endpoint = {endpoint}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"Endpoint = {endpoint}")
    target.write_text("\n".join(out) + "\n", encoding="utf-8")


def _write_wp_conf(path: Path, wg_conf: Path, port: int) -> None:
    path.write_text(
        f"WGConfig = {wg_conf.resolve()}\n\n[http]\nBindAddress = 127.0.0.1:{int(port)}\n",
        encoding="utf-8",
    )


def _tail(path: Path, limit: int = 240) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-limit:].replace("\n", " ")
    except Exception:
        return ""


def _spawn_wireproxy(wg_conf: Path, port: int, wp_conf: Path, timeout: float) -> int:
    wp = wireproxy_exe()
    if not wp.is_file():
        raise RuntimeError("wireproxy is not installed")
    log_path = wp_conf.with_suffix(".log")
    out = open(log_path, "ab")
    kwargs: dict = {
        "cwd": str(wp_conf.parent),
        "stdin": subprocess.DEVNULL,
        "stdout": out,
        "stderr": subprocess.STDOUT,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW | DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen([str(wp), "-c", str(wp_conf)], **kwargs)
    finally:
        out.close()
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"wireproxy exited ({proc.returncode}): {_tail(log_path)}")
        if port_open(port, timeout=0.15):
            return int(proc.pid)
        time.sleep(0.05)
    stop_pid(int(proc.pid))
    raise RuntimeError(f"wireproxy did not open port {port}: {_tail(log_path)}")


def http_connect_trace(port: int, timeout: float = 8.0) -> dict:
    """Fetch Cloudflare's trace through the HTTP CONNECT proxy on port."""
    sock = socket.create_connection(("127.0.0.1", int(port)), timeout=timeout)
    try:
        sock.settimeout(timeout)
        req = (f"CONNECT {TRACE_HOST}:443 HTTP/1.1\r\n"
               f"Host: {TRACE_HOST}:443\r\nProxy-Connection: Keep-Alive\r\n\r\n")
        sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
            if len(buf) > 65536:
                break
        head = buf.split(b"\r\n\r\n", 1)[0]
        status = head.split(b"\r\n", 1)[0] if head else b""
        if b" 200" not in status:
            raise RuntimeError(f"CONNECT failed: {status[:80]!r}")
        ctx = ssl.create_default_context()
        tls = ctx.wrap_socket(sock, server_hostname=TRACE_HOST)
        try:
            tls.settimeout(timeout)
            tls.sendall((f"GET {TRACE_PATH} HTTP/1.1\r\nHost: {TRACE_HOST}\r\n"
                         "User-Agent: spyhop\r\nAccept: */*\r\nConnection: close\r\n\r\n").encode("ascii"))
            data = b""
            while len(data) < 200_000:
                chunk = tls.recv(65536)
                if not chunk:
                    break
                data += chunk
        finally:
            try:
                tls.close()
            except Exception:
                pass
        body = data.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in data else b""
        out: dict = {}
        for line in body.decode("utf-8", "replace").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                out[key.strip()] = value.strip()
        return out
    finally:
        try:
            sock.close()
        except Exception:
            pass


def ip_prefix(ip: str) -> str:
    try:
        addr = ipaddress.ip_address(str(ip).strip())
        if isinstance(addr, ipaddress.IPv6Address):
            return str(ipaddress.IPv6Network(f"{addr}/64", strict=False))
        return str(ipaddress.IPv4Network(f"{addr}/24", strict=False))
    except Exception:
        return ""


def _is_our_backend_dir(folder: Path) -> bool:
    try:
        return _paths()["backends"].resolve() in folder.resolve().parents
    except Exception:
        return False


def _stop_backend_process(backend: dict) -> None:
    pid = int(backend.get("pid") or 0)
    if pid:
        stop_pid(pid)
    try:
        folder = Path(backend.get("dir") or "")
        if folder.is_dir() and _is_our_backend_dir(folder):
            for _ in range(20):
                shutil.rmtree(folder, ignore_errors=True)
                if not folder.exists():
                    break
                time.sleep(0.05)
    except Exception:
        pass


def create_backend(endpoint: str | None = None) -> dict:
    """Start a live wireproxy on an ephemeral port, trace its exit IP, return its record."""
    cfg = _config()
    paths = ensure_layout()
    profile = ensure_profile()
    profile_text = profile.read_text(encoding="utf-8", errors="replace")
    endpoint = endpoint or random.choice(ENDPOINTS)
    backend_id = f"b{int(time.time() * 1000):x}{secrets.token_hex(3)}"
    folder = paths["backends"] / backend_id
    folder.mkdir(parents=True, exist_ok=True)
    wg_conf = folder / "wg.conf"
    wp_conf = folder / "wireproxy.conf"
    try:
        _endpoint_profile(profile_text, endpoint, wg_conf)
        last_exc: Exception | None = None
        for _ in range(3):
            port = free_port(cfg["backend_port_start"], cfg["backend_port_end"])
            _write_wp_conf(wp_conf, wg_conf, port)
            try:
                pid = _spawn_wireproxy(wg_conf, port, wp_conf, float(cfg["proxy_start_timeout"]))
                break
            except Exception as exc:
                last_exc = exc
                continue
        else:
            raise last_exc or RuntimeError("could not start wireproxy")
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    try:
        info = http_connect_trace(port, timeout=float(cfg["trace_timeout"]))
        ip = str(info.get("ip") or "").strip()
        warp = str(info.get("warp") or "").strip().lower()
        if not ip or warp not in ("on", "plus"):
            raise RuntimeError(f"unexpected trace ip={ip or '?'} warp={warp or '?'}")
        prefix = ip_prefix(ip)
        if not prefix:
            raise RuntimeError("trace returned no usable prefix")
    except Exception as exc:
        stop_pid(pid)
        shutil.rmtree(folder, ignore_errors=True)
        raise RuntimeError(f"trace failed for {endpoint}: {exc}")
    return {
        "id": backend_id,
        "dir": str(folder),
        "port": int(port),
        "pid": int(pid),
        "endpoint": endpoint,
        "ip": ip,
        "prefix": prefix,
        "colo": str(info.get("colo") or ""),
        "loc": str(info.get("loc") or ""),
        "status": "verified",
        "owner": None,
        "created": time.time(),
    }


def spawn_backend_batch(count: int = 2) -> tuple[list[dict], list[str]]:
    cfg = _config()
    count = max(1, int(count))
    endpoints = random.sample(ENDPOINTS, k=min(count, len(ENDPOINTS)))
    workers = max(1, min(int(cfg["max_parallel_spawn"]), count))
    results: list[dict] = []
    errors: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="exits-spawn") as pool:
        futures = [pool.submit(create_backend, ep) for ep in endpoints]
        for fut in concurrent.futures.as_completed(futures):
            try:
                results.append(fut.result())
            except Exception as exc:
                errors.append(str(exc)[:160])
    return results, errors


def _is_live_backend(backend: dict) -> bool:
    pid = int(backend.get("pid") or 0)
    port = int(backend.get("port") or 0)
    return bool(pid and port and pid_alive(pid) and port_open(port, timeout=0.25))


def _prune_burnt(state: dict, now: float | None = None) -> None:
    now = time.time() if now is None else now
    state["burnt"] = {k: v for k, v in (state.get("burnt") or {}).items() if float(v or 0) > now}


def _is_burnt(state: dict, prefix: str) -> bool:
    return bool(prefix) and float((state.get("burnt") or {}).get(prefix) or 0) > time.time()


def _mark_burnt(state: dict, prefix: str) -> None:
    if not prefix:
        return
    ttl = float(_config().get("burnt_ttl_minutes", 180)) * 60.0
    state.setdefault("burnt", {})[prefix] = time.time() + ttl


def _used_prefixes(state: dict, exclude_backend: str = "", exclude_key: str = "") -> set[str]:
    used: set[str] = set()
    for bid, backend in (state.get("backends") or {}).items():
        if bid == exclude_backend:
            continue
        if backend.get("status") in ("retired", "dead", "draining"):
            continue
        if exclude_key and backend.get("owner") == exclude_key:
            continue
        prefix = str(backend.get("prefix") or "")
        if prefix:
            used.add(prefix)
    return used


def _reserve_backend(state: dict, backend: dict, owner: str | None) -> dict:
    item = dict(backend)
    item["owner"] = owner
    item["status"] = "verified" if owner else "candidate"
    item["created"] = float(item.get("created") or time.time())
    state.setdefault("backends", {})[item["id"]] = item
    state["stats"]["backends_started"] = int(state["stats"].get("backends_started", 0)) + 1
    return item


def _retire_backend(backend: dict | None, drain: float = 0.0) -> None:
    if not backend:
        return
    bid = str(backend.get("id") or "")
    if bid:
        def _remove():
            if drain > 0:
                time.sleep(drain)
            _stop_backend_process(backend)
            with _state_lock():
                state = load_state()
                state.get("backends", {}).pop(bid, None)
                save_state(state)
        threading.Thread(target=_remove, name=f"retire-{bid}", daemon=True).start()
    else:
        _stop_backend_process(backend)


def _safe_key(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.:-]", "_", str(key or "").strip())[:160]


def session_key(session_id: str) -> str:
    return _safe_key(f"session:{session_id}") if session_id else ""


def agent_key(agent_id: str) -> str:
    return _safe_key(f"agent:{agent_id}") if agent_id else ""


def exits_active(env: dict | None = None) -> bool:
    """True when per-session exits should be used for WARP/clean egress."""
    env = os.environ if env is None else env
    for key in ("SPYHOP_EXITS_DISABLE",):
        if str(env.get(key, "")).strip().lower() in ("1", "true", "on", "yes"):
            return False
    if str(env.get("SPYHOP_EXITS", "")).strip().lower() in ("0", "false", "off", "no"):
        return False
    try:
        if not _config().get("enabled", True):
            return False
    except Exception:
        return False
    try:
        from proxy_chain import get_egress_config
        mode = str(get_egress_config().get("mode") or "warp").lower()
    except Exception:
        mode = "warp"
    return mode in ("warp", "clean")


def session_from_args(args: list[str] | tuple[str, ...]) -> str:
    """Session ID passed on an OpenCode CLI invocation (`--session ses_...`)."""
    args = list(args or [])
    for i, arg in enumerate(args):
        for flag in ("--session", "--session-id"):
            if arg == flag and i + 1 < len(args):
                nxt = str(args[i + 1] or "").strip()
                if nxt and not nxt.startswith("-"):
                    return nxt
            if arg.startswith(flag + "="):
                return str(arg.split("=", 1)[1]).strip()
    return ""


def resolve_launch_identity(args: list[str] | tuple[str, ...], *, desktop: bool = False,
                            env: dict | None = None) -> dict:
    """Stable exits key for one OpenCode launch.

    Priority: explicit agent/session identity (Switch Console or workspace env), then
    `--session`, then a per-process key for private CLI/TUI/ACP/serve invocations.
    The shared background service and Desktop default to the shared lane.
    """
    env = os.environ if env is None else env
    args = list(args or [])
    agent_id = str(env.get("SPYHOP_AGENT_ID") or "").strip()
    session_id = str(
        env.get("SPYHOP_SESSION_ID") or env.get("OPENCODE_SESSION_ID") or env.get("OPENCODE_SESSION") or ""
    ).strip()
    if not session_id:
        session_id = session_from_args(args)
    if agent_id:
        return {"key": agent_key(agent_id), "name": agent_id[:80], "session_id": session_id, "kind": "agent"}
    if session_id:
        return {"key": session_key(session_id), "name": session_id[:40], "session_id": session_id, "kind": "session"}
    if desktop:
        return {"key": "", "name": "desktop", "session_id": "", "kind": "shared"}
    subcmd = ""
    for arg in args:
        if not arg.startswith("-"):
            subcmd = arg.lower()
            break
    shared_flags = ("--service", "--server")
    is_shared_server = subcmd == "serve" and any(
        a in shared_flags or a.startswith("--service=") or a.startswith("--server=") for a in args
    )
    if subcmd in ("service", "upgrade", "update", "uninstall", "debug") or is_shared_server:
        return {"key": "", "name": f"{subcmd or 'opencode'}-shared", "session_id": "", "kind": "shared"}
    label = subcmd or "opencode"
    return {"key": _safe_key(f"pid:{os.getpid()}"), "name": f"{label}-{os.getpid()}",
            "session_id": "", "kind": "process"}


# --------------------------------------------------------------------------- stable gateway

class Gateway:
    """Stable localhost TCP proxy port forwarding to one key's current wireproxy backend."""

    def __init__(self, key: str, port: int):
        self.key = key
        self.port = int(port)
        self._lock = threading.Lock()
        self._backend_id = ""
        self._backend_port = 0
        self._active: dict[str, int] = {}
        self._stop = False
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name != "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        elif hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        listener.bind(("127.0.0.1", self.port))
        listener.listen(128)
        listener.settimeout(0.8)
        self._listener = listener
        self._thread = threading.Thread(target=self._accept_loop, name=f"exit-gw-{self.port}", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop = True
        try:
            if self._listener is not None:
                self._listener.close()
        except Exception:
            pass

    @property
    def alive(self) -> bool:
        return bool(self._listener is not None and not self._stop and self._thread and self._thread.is_alive())

    def backend(self) -> tuple[str, int]:
        with self._lock:
            return self._backend_id, self._backend_port

    def set_backend(self, backend_id: str, port: int) -> None:
        with self._lock:
            self._backend_id = str(backend_id or "")
            self._backend_port = int(port or 0)

    def active_count(self, backend_id: str) -> int:
        with self._lock:
            return int(self._active.get(str(backend_id), 0))

    def _accept_loop(self) -> None:
        while not self._stop:
            try:
                listener = self._listener
                if listener is None:
                    break
                client, _addr = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stop:
                    break
                time.sleep(0.05)
                continue
            try:
                threading.Thread(target=self._handle, args=(client,), daemon=True).start()
            except Exception:
                try:
                    client.close()
                except Exception:
                    pass

    def _handle(self, client: socket.socket) -> None:
        import select
        backend_id, backend_port = self.backend()
        upstream: socket.socket | None = None
        counted = False
        if backend_id and backend_port:
            with self._lock:
                self._active[backend_id] = self._active.get(backend_id, 0) + 1
                counted = True
        try:
            if not backend_port:
                return
            upstream = socket.create_connection(("127.0.0.1", int(backend_port)), timeout=10.0)
            client.setblocking(False)
            upstream.setblocking(False)
            client_open = upstream_open = True
            last_activity = time.time()
            while client_open or upstream_open:
                if self._stop:
                    break
                if time.time() - last_activity > 900.0:
                    break
                read_set = []
                if client_open:
                    read_set.append(client)
                if upstream_open:
                    read_set.append(upstream)
                if not read_set:
                    break
                try:
                    readable, _, _ = select.select(read_set, [], [], 1.0)
                except (OSError, ValueError):
                    break
                if not readable:
                    continue
                for sock in readable:
                    try:
                        data = sock.recv(65536)
                    except (BlockingIOError, InterruptedError):
                        continue
                    except OSError:
                        data = b""
                    other = upstream if sock is client else client
                    if not data:
                        if sock is client:
                            client_open = False
                        else:
                            upstream_open = False
                        try:
                            other.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        continue
                    last_activity = time.time()
                    try:
                        other.setblocking(True)
                        other.sendall(data)
                        other.setblocking(False)
                    except OSError:
                        client_open = upstream_open = False
                        break
        except Exception:
            pass
        finally:
            if counted:
                with self._lock:
                    value = int(self._active.get(backend_id, 0)) - 1
                    if value > 0:
                        self._active[backend_id] = value
                    else:
                        self._active.pop(backend_id, None)
            for sock in (client, upstream):
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass


# --------------------------------------------------------------------------- daemon

class ExitsDaemon:
    def __init__(self) -> None:
        self.cfg = _config()
        self.paths = ensure_layout()
        self.stop_event = threading.Event()
        self.gw_lock = threading.RLock()
        self.gateways: dict[str, Gateway] = {}
        self.key_locks: dict[str, threading.RLock] = {}
        self.key_locks_guard = threading.Lock()
        self.pid_lock = threading.Lock()
        self.pid_keys: dict[int, str] = {}
        self.httpd = None
        self.started_at = time.time()

    def _key_lock(self, key: str) -> threading.RLock:
        with self.key_locks_guard:
            lock = self.key_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self.key_locks[key] = lock
            return lock

    def _allocate_port(self, state: dict) -> int:
        cfg = self.cfg
        start, end = int(cfg["gateway_port_start"]), int(cfg["gateway_port_end"])
        nxt = int(state.get("port_next") or start)
        if nxt < start or nxt > end:
            nxt = start
        used = {int(a.get("port") or 0) for a in (state.get("agents") or {}).values()}
        with self.gw_lock:
            used.update(gw.port for gw in self.gateways.values())
        for _ in range(end - start + 1):
            port = nxt
            nxt = start if port >= end else port + 1
            if port in used or port_open(port, timeout=0.05):
                continue
            state["port_next"] = nxt
            return port
        raise RuntimeError("no free local gateway port")

    def _ensure_gateway(self, key: str) -> Gateway:
        with _state_lock():
            state = load_state()
            agent = state.setdefault("agents", {}).get(key)
            if not isinstance(agent, dict):
                raise RuntimeError("agent record missing")
            port = int(agent.get("port") or 0)
            if not port:
                port = self._allocate_port(state)
                agent["port"] = port
                save_state(state)
        with self.gw_lock:
            existing = self.gateways.get(key)
            if existing and existing.alive and existing.port == port:
                return existing
            if existing:
                existing.close()
                self.gateways.pop(key, None)
        last_exc: Exception | None = None
        for attempt in range(4):
            try:
                gw = Gateway(key, port)
                gw.start()
                with self.gw_lock:
                    self.gateways[key] = gw
                return gw
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.15)
                    continue

                def change(st):
                    rec = st.setdefault("agents", {}).get(key)
                    if not isinstance(rec, dict):
                        raise RuntimeError("agent record missing")
                    rec["port"] = self._allocate_port(st)
                    return rec["port"]
                try:
                    port = _mutate(change)
                except Exception:
                    break
        raise RuntimeError(f"could not bind gateway for {key}: {last_exc}")

    def _spawn_fresh_backend(self, owner: str, exclude_prefix: str = "",
                             deadline: float | None = None) -> dict:
        cfg = self.cfg
        deadline = deadline or (time.time() + 30.0)
        errors: list[str] = []
        while time.time() < deadline and not self.stop_event.is_set():
            batch, batch_errors = spawn_backend_batch(int(cfg.get("spawn_batch", 2)))
            errors.extend(batch_errors[:2])
            if not batch:
                time.sleep(0.4)
                continue
            reserved: dict | None = None
            rejected: list[dict] = []

            def reserve(state):
                nonlocal reserved
                _prune_burnt(state)
                used = _used_prefixes(state)
                for backend in sorted(batch, key=lambda b: b.get("created", 0)):
                    prefix = str(backend.get("prefix") or "")
                    if (not prefix or _is_burnt(state, prefix) or prefix in used
                            or (exclude_prefix and prefix == exclude_prefix)):
                        rejected.append(backend)
                        continue
                    reserved = _reserve_backend(state, backend, owner)
                    used.add(prefix)
                    break

            _mutate(reserve)
            for backend in rejected:
                _stop_backend_process(backend)
            if reserved:
                return reserved
            time.sleep(0.3)
        detail = "; ".join(errors[-2:]) if errors else "no fresh exit prefix found"
        raise RuntimeError(f"could not allocate a fresh tunnel ({detail})")

    def _rotate_locked(self, key: str, reason: str) -> dict:
        with _state_lock():
            state = load_state()
            agent = state.get("agents", {}).get(key)
            if not isinstance(agent, dict):
                raise RuntimeError("no exit for this session/agent")
            old_id = str(agent.get("backend_id") or "")
            old = (state.get("backends") or {}).get(old_id)
            old_prefix = str(agent.get("prefix") or "")
        fresh = self._spawn_fresh_backend(key, exclude_prefix=old_prefix)
        gw = self._ensure_gateway(key)
        gw.set_backend(fresh["id"], fresh["port"])

        def swap(state):
            _prune_burnt(state)
            rec = state.setdefault("agents", {}).get(key)
            if not isinstance(rec, dict):
                # The record disappeared while preparing the backend: keep the fresh one anyway.
                rec = {"key": key, "port": gw.port}
                state["agents"][key] = rec
            rec.update({
                "backend_id": fresh["id"], "ip": fresh["ip"], "prefix": fresh["prefix"],
                "status": "verified", "last_used": time.time(), "last_rotation": time.time(),
                "last_reason": reason,
            })
            # The first placement of an exit isn't a rotation: only count actual changes (a wall,
            # manual rotate, self-heal, or re-creating an exit whose backend died).
            if old_id or reason != "ensure":
                rec["rotations"] = int(rec.get("rotations", 0) or 0) + 1
                state["stats"]["rotations"] = int(state["stats"].get("rotations", 0) or 0) + 1
            if reason in ("wall", "wall-session"):
                state["stats"]["walls"] = int(state["stats"].get("walls", 0) or 0) + 1
            _mark_burnt(state, old_prefix or str((old or {}).get("prefix") or ""))
            if old_id and old:
                retired = dict(old)
                retired["status"] = "retired"
            else:
                retired = old
            return dict(rec), retired

        rec, old = _mutate(swap)
        if old:
            _retire_backend(old, drain=float(self.cfg.get("drain_seconds", 5)))
        _log(f"rotated {key} ({reason}) -> {fresh['ip']} [{fresh['prefix']}]")
        return rec

    def ensure(self, key: str, name: str = "", model: str = "",
               session_id: str = "", pid: int = 0) -> dict:
        key = _safe_key(key)
        if not key:
            raise RuntimeError("missing session/agent identity")
        with self._key_lock(key):
            with _state_lock():
                state = load_state()
                now = time.time()
                agent = state.setdefault("agents", {}).get(key)
                if not isinstance(agent, dict):
                    agent = {
                        "key": key, "name": name or key[:24], "model": model or "",
                        "session_id": session_id or "", "port": 0, "backend_id": "",
                        "ip": "", "prefix": "", "status": "new", "created": now,
                        "last_used": now, "rotations": 0, "last_rotation": 0.0,
                        "last_reason": "",
                    }
                    state["agents"][key] = agent
                else:
                    if name:
                        agent["name"] = name
                    if model:
                        agent["model"] = model
                    if session_id:
                        agent["session_id"] = session_id
                    agent["last_used"] = now
                if not agent.get("port"):
                    agent["port"] = self._allocate_port(state)
                backend = (state.get("backends") or {}).get(str(agent.get("backend_id") or ""))
                save_state(state)
            gw = self._ensure_gateway(key)
            if isinstance(backend, dict) and _is_live_backend(backend):
                prefix = str(backend.get("prefix") or "")
                backend_port = int(backend.get("port") or 0)
                if not _is_burnt(load_state(), prefix):
                    if not gw.backend()[1]:
                        # Daemon restarted: re-attach the live backend to its stable gateway.
                        gw.set_backend(str(backend.get("id") or ""), backend_port)
                    if gw.backend()[1] == backend_port:
                        if pid:
                            self.register_pid(pid, key)
                        return {
                            "ok": True, "key": key, "port": gw.port, "ip": str(agent.get("ip") or ""),
                            "prefix": prefix, "backend": str(backend.get("id") or ""),
                            "rotations": int(agent.get("rotations", 0) or 0),
                        }
            # No live backend yet (first use, expired, or crashed): allocate a fresh exit.
            try:
                rec = self._rotate_locked(key, "ensure")
            except Exception as exc:
                _log(f"ensure failed for {key}: {exc}")
                raise
            if pid:
                self.register_pid(pid, key)
            return {
                "ok": True, "key": key, "port": int(rec.get("port") or gw.port),
                "ip": str(rec.get("ip") or ""), "prefix": str(rec.get("prefix") or ""),
                "backend": str(rec.get("backend_id") or ""),
                "rotations": int(rec.get("rotations", 0) or 0),
            }

    def rotate(self, key: str, reason: str = "manual") -> dict:
        key = _safe_key(key)
        if not key:
            raise RuntimeError("missing session/agent identity")
        with self._key_lock(key):
            rec = self._rotate_locked(key, reason)
        gw = self._ensure_gateway(key)
        return {"ok": True, "key": key, "port": gw.port, "ip": str(rec.get("ip") or ""),
                "prefix": str(rec.get("prefix") or ""), "backend": str(rec.get("backend_id") or ""),
                "rotations": int(rec.get("rotations", 0) or 0)}

    def rotate_session(self, session_id: str, reason: str = "wall-session") -> dict:
        key = session_key(session_id)
        if not key:
            return {"ok": False, "error": "missing session id"}
        state = load_state()
        if key not in (state.get("agents") or {}):
            return {"ok": False, "error": "no per-session exit for this chat"}
        return self.rotate(key, reason)

    def rotate_all(self, reason: str = "manual-all") -> dict:
        state = load_state()
        keys = list((state.get("agents") or {}).keys())
        rotated, errors = [], []
        for key in keys:
            try:
                self.rotate(key, reason)
                rotated.append(key)
            except Exception as exc:
                errors.append(f"{key}: {exc}")
        return {"ok": not errors, "rotated": rotated, "errors": errors}

    def register_pid(self, pid: int, key: str) -> None:
        pid = int(pid or 0)
        if pid <= 0:
            return
        with self.pid_lock:
            self.pid_keys[pid] = _safe_key(key)
        _mutate(lambda st: st.setdefault("agents", {}).get(_safe_key(key), {}).update(
            {"last_used": time.time()}) if isinstance(st.get("agents", {}).get(_safe_key(key)), dict) else None)

    def unregister_pid(self, pid: int, key: str = "") -> None:
        with self.pid_lock:
            self.pid_keys.pop(int(pid or 0), None)

    def release(self, key: str) -> dict:
        key = _safe_key(key)
        with self._key_lock(key):
            with self.pid_lock:
                live_pids = [p for p, k in self.pid_keys.items() if k == key and pid_alive(p)]
                if live_pids:
                    return {"ok": False, "error": "still used by a running process"}
                for p in [p for p, k in self.pid_keys.items() if k == key]:
                    self.pid_keys.pop(p, None)
            with self.gw_lock:
                gw = self.gateways.pop(key, None)
            if gw:
                gw.close()
            old = None

            def drop(state):
                nonlocal old
                agent = (state.get("agents") or {}).pop(key, None)
                if isinstance(agent, dict):
                    old = (state.get("backends") or {}).get(str(agent.get("backend_id") or ""))
            _mutate(drop)
            if old:
                _retire_backend(dict(old), drain=0.0)
        return {"ok": True}

    def status(self) -> dict:
        state = load_state()
        with self.gw_lock:
            gateways = {k: {"port": gw.port, "alive": gw.alive, "backend": gw.backend()[0]}
                        for k, gw in self.gateways.items()}
        agents = []
        for key, a in (state.get("agents") or {}).items():
            if not isinstance(a, dict):
                continue
            backend = (state.get("backends") or {}).get(str(a.get("backend_id") or ""))
            agents.append({
                "key": key, "name": a.get("name", ""), "port": a.get("port", 0),
                "ip": a.get("ip", ""), "prefix": a.get("prefix", ""),
                "backend": a.get("backend_id", ""), "live": bool(backend and _is_live_backend(backend)),
                "rotations": a.get("rotations", 0), "last_used": a.get("last_used", 0),
            })
        return {
            "ok": True, "pid": os.getpid(), "started": self.started_at,
            "control_port": self.cfg["control_port"], "agents": agents,
            "gateways": gateways, "backends": len(state.get("backends") or {}),
            "burnt": len(state.get("burnt") or {}), "stats": state.get("stats") or {},
        }

    def maintain_once(self) -> None:
        cfg = self.cfg
        now = time.time()
        idle_after = float(cfg.get("agent_idle_minutes", 1440)) * 60.0
        with self.pid_lock:
            live_pids = {p for p in self.pid_keys if pid_alive(p)}
            for p in list(self.pid_keys):
                if p not in live_pids:
                    self.pid_keys.pop(p, None)
        state = load_state()
        dead_keys: list[str] = []
        idle_keys: list[str] = []
        for key, agent in (state.get("agents") or {}).items():
            if not isinstance(agent, dict):
                continue
            backend = (state.get("backends") or {}).get(str(agent.get("backend_id") or ""))
            if not backend or not _is_live_backend(backend):
                dead_keys.append(key)
            elif now - float(agent.get("last_used", 0) or 0) > idle_after:
                idle_keys.append(key)
        for key in idle_keys:
            if any(k == key for k in self.pid_keys.values()):
                continue
            self.release(key)
        healed = 0
        for key in dead_keys:
            if self.stop_event.is_set() or healed >= 1:
                break
            if key not in (load_state().get("agents") or {}):
                continue
            age = now - float(((load_state().get("agents") or {}).get(key) or {}).get("last_used", 0) or 0)
            if age > idle_after and key not in self.pid_keys.values():
                self.release(key)
                continue
            try:
                with self._key_lock(key):
                    if key not in (load_state().get("agents") or {}):
                        continue
                    self._rotate_locked(key, "self-heal")
                healed += 1
            except Exception as exc:
                _log(f"self-heal failed for {key}: {exc}")
        with _state_lock():
            state = load_state()
            _prune_burnt(state)
            for bid in list((state.get("backends") or {}).keys()):
                backend = state["backends"].get(bid)
                if not isinstance(backend, dict):
                    state["backends"].pop(bid, None)
                    continue
                owner = backend.get("owner")
                if owner and owner not in (state.get("agents") or {}):
                    state["backends"].pop(bid, None)
                    _stop_backend_process(backend)
            save_state(state)

    def handle(self, path: str, payload: dict) -> dict:
        if path == "/health":
            return {"ok": True, "pid": os.getpid(), "started": self.started_at}
        if path == "/ensure":
            return self.ensure(
                str(payload.get("key") or ""), str(payload.get("name") or ""),
                str(payload.get("model") or ""), str(payload.get("session_id") or ""),
                int(payload.get("pid") or 0),
            )
        if path == "/rotate":
            return self.rotate(str(payload.get("key") or ""), str(payload.get("reason") or "manual"))
        if path == "/rotate_session":
            return self.rotate_session(str(payload.get("session_id") or ""),
                                        str(payload.get("reason") or "wall-session"))
        if path == "/rotate_all":
            return self.rotate_all(str(payload.get("reason") or "manual-all"))
        if path == "/register_pid":
            self.register_pid(int(payload.get("pid") or 0), str(payload.get("key") or ""))
            return {"ok": True}
        if path == "/unregister_pid":
            self.unregister_pid(int(payload.get("pid") or 0), str(payload.get("key") or ""))
            return {"ok": True}
        if path == "/release":
            return self.release(str(payload.get("key") or ""))
        if path == "/status":
            return self.status()
        if path == "/shutdown":
            self.stop_event.set()
            return {"ok": True}
        return {"ok": False, "error": "unknown endpoint"}


def _make_handler(daemon: ExitsDaemon):
    from http.server import BaseHTTPRequestHandler

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def _read_json(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(min(length, 1_000_000)) if length > 0 else b"{}"
                data = json.loads(raw.decode("utf-8", errors="replace") or "{}")
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}

        def _reply(self, obj: dict) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def do_POST(self):
            payload = self._read_json()
            try:
                result = daemon.handle(self.path.split("?", 1)[0], payload)
            except Exception as exc:
                result = {"ok": False, "error": str(exc)}
            self._reply(result)

        def do_GET(self):
            if self.path.split("?", 1)[0] == "/health":
                self._reply({"ok": True, "pid": os.getpid()})
            else:
                self._reply(daemon.status())

    return Handler


def run_daemon() -> int:
    from http.server import ThreadingHTTPServer
    from spyhop_common import acquire_mutex

    cfg = _config()
    if not cfg.get("enabled", True):
        return 0
    ensure_layout()
    mutex = acquire_mutex("spyhop-Exits")
    if mutex is None:
        return 0
    daemon = ExitsDaemon()
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", int(cfg["control_port"])), _make_handler(daemon))
        httpd.daemon_threads = True
    except Exception as exc:
        _log(f"control port {cfg['control_port']} bind failed: {exc}")
        return 1
    daemon.httpd = httpd
    _save_json(daemon.paths["daemon"], {
        "pid": os.getpid(), "control_port": int(cfg["control_port"]), "started": time.time(),
    })
    _log(f"exits daemon up (pid {os.getpid()}, control {cfg['control_port']})")
    server_thread = threading.Thread(target=httpd.serve_forever, name="exits-control", daemon=True)
    server_thread.start()

    def _maintain_loop() -> None:
        interval = max(2, int(cfg.get("maintain_interval_seconds", 8)))
        while not daemon.stop_event.is_set():
            try:
                _save_json(daemon.paths["heartbeat"], {"pid": os.getpid(), "at": time.time()})
                daemon.maintain_once()
            except Exception as exc:
                _log(f"maintain error: {exc}")
            daemon.stop_event.wait(interval)

    threading.Thread(target=_maintain_loop, name="exits-maintain", daemon=True).start()
    try:
        while not daemon.stop_event.is_set():
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        daemon.stop_event.set()
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:
            pass
        with daemon.gw_lock:
            for gw in daemon.gateways.values():
                gw.close()
        try:
            state = load_state()
            for backend in (state.get("backends") or {}).values():
                if isinstance(backend, dict):
                    _stop_backend_process(backend)
        except Exception:
            pass
        try:
            daemon.paths["daemon"].unlink(missing_ok=True)
        except Exception:
            pass
        _log("exits daemon stopped")
    return 0


# --------------------------------------------------------------------------- client

def _control_port() -> int:
    return int(_config().get("control_port", CONTROL_PORT))


def control_request(path: str, payload: dict | None = None, timeout: float = 10.0,
                    port: int | None = None) -> dict:
    import http.client
    conn = http.client.HTTPConnection("127.0.0.1", int(port or _control_port()), timeout=timeout)
    try:
        body = json.dumps(payload or {}).encode("utf-8")
        conn.request("POST", path, body=body, headers={"Content-Type": "application/json",
                                                       "Content-Length": str(len(body))})
        resp = conn.getresponse()
        raw = resp.read(2_000_000)
        data = json.loads(raw.decode("utf-8", errors="replace") or "{}")
        return data if isinstance(data, dict) else {"ok": False, "error": "bad reply"}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def daemon_healthy(timeout: float = 1.2) -> bool:
    try:
        data = control_request("/health", {}, timeout=timeout)
        return bool(data.get("ok"))
    except Exception:
        return False


def _clean_child_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("_PYI_") and k != "_MEIPASS2"}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def _daemon_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--worker", "exits"]
    return [sys.executable, str(Path(__file__).resolve()), "--daemon"]


def ensure_daemon(wait: float = 15.0) -> bool:
    """Start the exits daemon when it isn't answering yet; True when the control API is up."""
    global _DAEMON_PROC
    if daemon_healthy():
        return True
    with _SPAWN_LOCK:
        if daemon_healthy():
            return True
        paths = ensure_layout()
        log_path = paths["logs"] / "daemon.log"
        log = open(log_path, "ab")
        kwargs: dict = {
            "stdin": subprocess.DEVNULL, "stdout": log, "stderr": subprocess.STDOUT,
            "close_fds": True, "env": _clean_child_env(),
        }
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW | DETACHED_PROCESS
        else:
            kwargs["start_new_session"] = True
        try:
            _DAEMON_PROC = subprocess.Popen(_daemon_command(), **kwargs)
        except Exception as exc:
            _log(f"couldn't start exits daemon: {exc}")
            return False
        finally:
            log.close()
        deadline = time.time() + max(0.5, wait)
        while time.time() < deadline:
            if _DAEMON_PROC.poll() is not None and not daemon_healthy(0.4):
                # Another process may have won the mutex; give its server a moment.
                time.sleep(0.2)
            if daemon_healthy(0.4):
                return True
            time.sleep(0.2)
    return daemon_healthy(0.5)


def prepare(timeout: float = 120.0) -> tuple[bool, str]:
    """Fetch pinned helper tools and create the shared wgcf profile (safe to call in background)."""
    try:
        ensure_layout()
        _ensure_tools()
        ensure_profile(timeout=timeout)
        return True, "per-session exits ready"
    except Exception as exc:
        _log(f"prepare failed: {exc}")
        return False, str(exc)


def has_agent(key: str) -> bool:
    """True when the exits daemon already has a live record for this key (read-only, no daemon start)."""
    key = _safe_key(key)
    if not key:
        return False
    state = load_state()
    return key in (state.get("agents") or {})


def has_session_exit(session_id: str) -> bool:
    return has_agent(session_key(session_id))


def ensure_for_launch(key: str, *, name: str = "", model: str = "", session_id: str = "",
                      pid: int = 0, timeout: float = 100.0) -> tuple[int, dict]:
    """Return (gateway_port, reply) for a session/agent key, starting the daemon if needed."""
    key = _safe_key(key)
    if not key:
        return 0, {"ok": False, "error": "missing identity"}
    if not ensure_daemon(20.0):
        return 0, {"ok": False, "error": "exits daemon did not start"}
    try:
        data = control_request("/ensure", {
            "key": key, "name": name, "model": model, "session_id": session_id, "pid": int(pid or 0),
        }, timeout=timeout)
    except Exception as exc:
        return 0, {"ok": False, "error": str(exc)}
    port = data.get("port")
    if data.get("ok") and isinstance(port, int) and 0 < port < 65536:
        return port, data
    return 0, data


def rotate_session(session_id: str, reason: str = "wall-session") -> dict:
    try:
        if not daemon_healthy(0.6):
            return {"ok": False, "error": "exits daemon not running"}
        return control_request("/rotate_session", {"session_id": session_id, "reason": reason}, timeout=60.0)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def rotate_key(key: str, reason: str = "manual") -> dict:
    try:
        if not daemon_healthy(0.6):
            return {"ok": False, "error": "exits daemon not running"}
        return control_request("/rotate", {"key": _safe_key(key), "reason": reason}, timeout=60.0)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def rotate_all(reason: str = "manual-all") -> dict:
    try:
        if not daemon_healthy(0.6):
            return {"ok": False, "error": "exits daemon not running"}
        return control_request("/rotate_all", {"reason": reason}, timeout=120.0)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def release_key(key: str) -> dict:
    try:
        return control_request("/release", {"key": _safe_key(key)}, timeout=15.0)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def register_pid(pid: int, key: str) -> dict:
    try:
        return control_request("/register_pid", {"pid": int(pid), "key": _safe_key(key)}, timeout=3.0)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def unregister_pid(pid: int, key: str = "") -> dict:
    try:
        return control_request("/unregister_pid", {"pid": int(pid), "key": _safe_key(key)}, timeout=3.0)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def shutdown_daemon(timeout: float = 5.0) -> dict:
    """Ask the exits daemon to stop and clean up its tunnels (used when spyhop turns off)."""
    try:
        if not daemon_healthy(0.5):
            return {"ok": True, "note": "not running"}
        return control_request("/shutdown", {}, timeout=timeout)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def status() -> dict:
    try:
        return control_request("/status", {}, timeout=5.0)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="agent_exits")
    parser.add_argument("--daemon", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--rotate-session", default="")
    parser.add_argument("--rotate-all", action="store_true")
    args = parser.parse_args(argv)
    if args.daemon:
        return run_daemon()
    if args.status:
        print(json.dumps(status(), indent=2))
        return 0
    if args.rotate_session:
        print(json.dumps(rotate_session(args.rotate_session), indent=2))
        return 0
    if args.rotate_all:
        print(json.dumps(rotate_all(), indent=2))
        return 0
    return run_daemon()


if __name__ == "__main__":
    raise SystemExit(main())
