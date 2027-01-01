"""spyhop — Control Center GUI.

Based on the original "Opencode Unlimited" by Avatar (ShadowySphinX).
"""

from __future__ import annotations

import ctypes
import hashlib
import html
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

# Support frozen PyInstaller bundle as well as direct execution from windows/
def _bundle_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent


_BUNDLE = _bundle_dir()
if str(_BUNDLE) not in sys.path:
    sys.path.insert(0, str(_BUNDLE))
if (_BUNDLE / "src").is_dir() and str(_BUNDLE / "src") not in sys.path:
    sys.path.insert(0, str(_BUNDLE / "src"))

# Startup log: when spyhop "opens and closes by itself" on someone's PC, this file says how far it got.
# If it doesn't exist at all, spyhop's own code never ran (antivirus or Windows blocked the exe).
_CLI_FLAGS = ("--worker", "--lane", "--hop", "--doctor", "--selftest", "--firewall", "--deploy")
_GUI_RUN = not (sys.argv[1:2] and sys.argv[1] in _CLI_FLAGS)
_STARTUP_LOG = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "spyhop" / "logs" / "startup.log"
_FAULT_FILE = None


def _startup_log(msg: str) -> None:
    if not _GUI_RUN:
        return
    try:
        _STARTUP_LOG.parent.mkdir(parents=True, exist_ok=True)
        if _STARTUP_LOG.is_file() and _STARTUP_LOG.stat().st_size > 256 * 1024:
            _STARTUP_LOG.write_text("", encoding="utf-8")
        with open(_STARTUP_LOG, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%m-%d %H:%M:%S')} [{os.getpid()}] {msg}\n")
    except Exception:
        pass


if _GUI_RUN:
    _startup_log(f"starting ({sys.executable}, args={sys.argv[1:]})")
    try:  # hard crashes (inside WebView2/.NET) leave a Python stack here instead of vanishing
        import faulthandler
        _STARTUP_LOG.parent.mkdir(parents=True, exist_ok=True)
        _FAULT_FILE = open(_STARTUP_LOG.with_name("crash.log"), "a", encoding="utf-8")
        faulthandler.enable(file=_FAULT_FILE)
    except Exception:
        pass

try:
    import psutil
    import webview
except Exception as _imp_exc:
    _startup_log(f"could not load a part of spyhop: {_imp_exc!r}")
    raise

from spyhop_common import (
    acquire_mutex,
    opencode_db_path,
    is_mutex_held,
    append_log,
    apply_warp_mode,
    current_warp_scope,
    ensure_warp_connection,
    ensure_warp_protocol,
    preferred_warp_protocol,
    BIN_DIR,
    CREATE_NO_WINDOW,
    DEST_DIR,
    load_json,
    save_json_atomic,
    MUTEX_GUARD,
    MUTEX_KEEPER,
    VERSION,
    is_own_path,
    L,
    LANGUAGES,
    ui_lang,
    GUARD_LOG_FILE,
    GUARD_STATE_FILE,
    KEEPER_LOG_FILE,
    LANE_DIR,
    OPENCODE_LOG_FILE,
    SCRIPTS_DIR,
    SERVICE_PROXY_PORT,
    TASK_GUARD,
    TASK_KEEPER,
    ensure_dirs,
    fetch_opencode_aaaa_pool,
    find_opencode_cli,
    find_opencode_desktop,
    find_warp_cli,
    get_egress_v6,
    get_warp_local_v6,
    hop_once,
    is_admin,
    is_cloudflare_v6,
    is_keeper_paused,
    keeper_pause_ctx,
    normalize_v6_64,
    register_logon_task,
    run_hidden,
    run_warp,
    scheduled_task_run_level,
    warp_proxy_ready,
    warp_status,
)
from spyhop_firewall import install_killswitch, is_killswitch_installed, remove_killswitch
import opencode_service

# Also how the app finds its own window: keep the UI <title> identical (the version is filled in there too).
WINDOW_TITLE = f"spyhop {VERSION}"
# Real end-to-end check: an actual request through the local proxy. Processes and ports can look fine
# while nothing gets in or out, which is what made the panel say "Everything is working" too often.
PROBE_URL = "https://opencode.ai/"
PROBE_DIRECT_URL = "https://cloudflare.com/cdn-cgi/trace"  # tiny, no-store; only to tell "offline" from "proxy broken"
PROBE_EVERY = 120.0
PROBE_TIMEOUT = 8.0
HEARTBEAT_STALE = 240.0
DETACHED_PROCESS = 0x00000008
_WORKER_FILES = (
    "netguard.py",     # every module: the outbound allowlist must be in place before any urllib import
    "spyhop_common.py",
    "spyhop_firewall.py",
    "zen_proxy.py",
    "zen_lane.py",
    "warp_keeper.py",
    "zen_guard.py",
    "zen_hop.py",
    "doctor.py",
    "tor_manager.py",
    "proxy_chain.py",
    "vpn_detect.py",    # proxy + guard: VPN apps the user has (Norton, Proton VPN, ...)
    "wg_manager.py",    # keeper + guard + proxy: WireGuard files through wireproxy (Proton VPN Free, ...)
    "chat_handoff.py",  # guard: a chat at the free limit continues in a new chat
    "ip_probe.py",      # guard: tests each new IP in its own hidden chat before sending 'continue'
    "clean_endpoint.py",
    "auto_resume.py",
    "subagent_guard.py",  # guard/auto-resume: keep parent chats from abandoning resumed subagents
    "opencode_service.py",  # shared OpenCode v2 service config/env verification + repair (app, keeper, guard, doctor)
    "desktop_brand.py",
    "opencode_extras.py",     # keeper: local helper for the extras inside OpenCode (voice typing, site icons)
    "opencode_extras_js.py",  # the script desktop_brand adds to OpenCode's window
    "pacing.py",        # spacing of extra shared addresses for the manual commands
    "deps.py",          # automatic download/install of missing pinned tools on a fresh PC
    "agent_exits.py",   # per-session/per-agent independent WARP exits daemon + client
)


def _enable_dark_titlebar() -> None:
    """Style the frameless window: dark mode, Windows 11 rounded corners, taskbar minimize."""
    try:
        hwnd = _find_hwnd(own=True)
        if not hwnd:
            return
        try:
            GWL_STYLE, WS_MINIMIZEBOX, WS_SYSMENU = -16, 0x00020000, 0x00080000
            style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_STYLE)
            ctypes.windll.user32.SetWindowLongW(hwnd, GWL_STYLE, style | WS_MINIMIZEBOX | WS_SYSMENU)
            corner = ctypes.c_int(2)  # DWMWCP_ROUND
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd), ctypes.c_uint(33), ctypes.byref(corner), ctypes.sizeof(corner)
            )
        except Exception:
            pass
        val = ctypes.c_int(1)
        for attr in (20, 19):
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_uint(attr),
                ctypes.byref(val),
                ctypes.sizeof(val),
            )
    except Exception:
        pass


def _is_mutex_held(name: str) -> bool:
    """True while the named cross-process worker lock is held (Windows mutex / POSIX flock)."""
    try:
        return is_mutex_held(name)
    except Exception:
        return False


def clear_opencode_free_limit() -> int:
    """Delete client-side free-limit and go-upsell lockout rows from drafts.sqlite."""
    candidates = [
        Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "ai.opencode.desktop" / "drafts.sqlite",
        Path.home() / ".config" / "ai.opencode.desktop" / "drafts.sqlite",
    ]
    deleted = 0
    import sqlite3
    for db_path in candidates:
        if not db_path.is_file():
            continue
        try:
            conn = sqlite3.connect(str(db_path), timeout=3.0)
            cur = conn.cursor()
            cur.execute("DELETE FROM state WHERE key IN ('free-limit', 'go-upsell')")
            deleted += cur.rowcount
            cur.execute("DELETE FROM state WHERE key LIKE '%free%limit%'")
            deleted += cur.rowcount
            conn.commit()
            conn.close()
        except Exception:
            pass
    return deleted


# ---- short-lived memo -------------------------------------------------------
# The 4 s status poll used to spawn schtasks twice, netsh once, a warp-cli lookup and rebuild an HTTPS
# opener (which loads the whole Windows certificate store) on every tick, and re-read the OpenCode log from
# disk. Profiled with py-spy: those lookups were ~60% of the process' busy time for numbers that change a
# few times an hour. Each one now keeps its answer for a few seconds; anything the user just changed calls
# _memo_clear() so the screen still shows what the action did.
_MEMO: dict[str, tuple[float, object]] = {}


def _memo(key: str, ttl: float, fn):
    now = time.monotonic()
    hit = _MEMO.get(key)
    if hit is not None and now - hit[0] < ttl:
        return hit[1]
    value = fn()
    _MEMO[key] = (now, value)
    return value


def _memo_clear(prefix: str = "") -> None:
    for key in [k for k in list(_MEMO) if k.startswith(prefix)]:
        _MEMO.pop(key, None)


def _task_exists(task_name: str) -> bool:
    if sys.platform != "win32":
        return False
    try:
        res = run_hidden(["schtasks", "/Query", "/TN", task_name], timeout=5.0)
        return res.returncode == 0
    except Exception:
        return False


def _task_action(task_name: str) -> tuple[str, str] | None:
    """(program, arguments) a scheduled task runs; None if there's no such task. ("", "") when Windows' answer
    can't be read (a path in another alphabet, in another code page): then the task is trusted as before."""
    if sys.platform != "win32":
        return None
    try:
        res = run_hidden(["schtasks", "/Query", "/TN", task_name, "/XML"], timeout=5.0)
    except Exception:
        return None
    if res.returncode != 0:
        return None
    xml = res.stdout or ""
    command = re.search(r"<Command>(.*?)</Command>", xml, re.S)
    if not command or "�" in xml:
        return "", ""
    arguments = re.search(r"<Arguments>(.*?)</Arguments>", xml, re.S)
    return html.unescape(command.group(1)).strip(), html.unescape(arguments.group(1)).strip() if arguments else ""


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.6):
            return True
    except OSError:
        return False


def _tail_lines(path: Path, count: int = 75) -> list[str]:
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        read_bytes = min(size, 131_072)
        with path.open("rb") as fh:
            if size > read_bytes:
                fh.seek(size - read_bytes)
            text = fh.read(read_bytes).decode("utf-8", errors="replace")
        lines = text.splitlines()
        return lines[-count:]
    except Exception:
        return []


_HISTORY_CACHE: dict = {"mtime": -1.0, "lang": "", "lines": []}


def _rotation_history_lines(limit: int = 40) -> list[str]:
    """Read guard/rotations.jsonl (capped at 300 lines by the guard) and turn it into readable rows.

    Cached on the file's mtime: the 4 s poll must not re-parse 45 KB that hasn't changed.
    """
    path = GUARD_LOG_FILE.parent / "rotations.jsonl"
    if not path.is_file():
        return []
    stats = _read_proxy_stats()
    stats_key = tuple(sorted(stats.items())) if stats else ()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return []
    cache = _HISTORY_CACHE
    if cache["mtime"] == mtime and cache["lang"] == ui_lang() and cache.get("stats") == stats_key:
        return cache["lines"]
    rows: list[dict] = []
    for line in _tail_lines(path, 300):
        try:
            row = json.loads(line)
        except Exception:
            continue
        if isinstance(row, dict) and row.get("to"):
            rows.append(row)
    if not rows:
        return []

    now = time.time()
    today = [r for r in rows if now - float(r.get("t", 0) or 0) < 24 * 3600]
    waits = [int(r.get("wait", 0) or 0) for r in today if int(r.get("wait", 0) or 0) > 0]
    head = L(f"{len(today)} rotation(s) in the last 24 h", f"{len(today)} cambio(s) en las últimas 24 h")
    if waits:
        head += L(f" · average {sum(waits) // len(waits)} s from limit to continue",
                  f" · media {sum(waits) // len(waits)} s del límite al 'continue'")
    out = [head]

    if stats:
        out.append(
            L(f"Proxy: {stats['tunnels']:,} tunnel(s) · {stats['down'] / 1e6:.1f} MB in / "
              f"{stats['up'] / 1e6:.1f} MB out · {stats['errors']} error(s)",
              f"Proxy: {stats['tunnels']:,} túnel(es) · {stats['down'] / 1e6:.1f} MB entrada / "
              f"{stats['up'] / 1e6:.1f} MB salida · {stats['errors']} error(es)"))
    out.append("")

    for row in reversed(rows[-limit:]):
        stamp = time.strftime("%m-%d %H:%M", time.localtime(float(row.get("t", 0) or 0)))
        mode = str(row.get("mode", "") or "warp")[:6]
        wait = int(row.get("wait", 0) or 0)
        chats = int(row.get("chats", 0) or 0)
        src = str(row.get("from", "") or "")
        move = f"{src or '?'} -> {row.get('to', '')}"
        out.append(f"{stamp}  {mode:<6} {wait:>4} s  {chats} chat{'s' if chats != 1 else ' '}  {move}")
    _HISTORY_CACHE.update({"mtime": mtime, "lang": ui_lang(), "stats": stats_key, "lines": out})
    return out


def _read_proxy_stats() -> dict | None:
    path = KEEPER_LOG_FILE.parent / "proxy_stats.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {k: int(data.get(k, 0) or 0) for k in ("tunnels", "up", "down", "errors")}
    except Exception:
        return None


def _read_db_stats() -> dict[str, int]:
    db_path = opencode_db_path()
    out = {"projects": 0, "sessions": 0, "messages": 0}
    if not db_path.is_file():
        return out
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        try:
            for key, table in (("projects", "project"), ("sessions", "session_v2"), ("messages", "session_message")):
                row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
                if row:
                    out[key] = int(row[0])
        finally:
            conn.close()
    except Exception:
        pass
    return out


# Token usage card. `total` counts every token the model processed: input + output + cache reads +
# cache writes. Reasoning tokens are already reported inside `output` by most providers, so they are
# shown on their own but never added to the total (that would count them twice). Child/subagent
# sessions (parent_id set) are included: their tokens were really processed too, and excluding them
# would make the total smaller than what OpenCode actually did.
TOKEN_STATS_CACHE_SECONDS = 60.0


def _read_token_stats(db_path: Path | str | None = None) -> dict:
    """Read-only token totals from OpenCode's own database. Never raises: a missing, locked or
    old-schema database just returns ok=False, so the app always keeps working."""
    empty = {"ok": False, "total": 0, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
             "reasoning": 0, "cost": 0.0, "sessions": 0, "projects": 0, "updated": 0}
    path = Path(db_path) if db_path else opencode_db_path()
    if not path.is_file():
        return empty
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
        try:
            conn.execute("PRAGMA query_only = ON")  # belt and braces: this connection can only read
            row = conn.execute(
                "SELECT COUNT(*), COUNT(DISTINCT project_id), "
                "COALESCE(SUM(tokens_input), 0), COALESCE(SUM(tokens_output), 0), "
                "COALESCE(SUM(tokens_cache_read), 0), COALESCE(SUM(tokens_cache_write), 0), "
                "COALESCE(SUM(tokens_reasoning), 0), COALESCE(SUM(cost), 0), MAX(time_updated) "
                "FROM session_v2"
            ).fetchone()
        finally:
            conn.close()
    except Exception:
        return empty
    if not row:
        return empty
    sessions, projects, t_in, t_out, c_read, c_write, reasoning, cost, updated = row
    sessions = int(sessions or 0)
    if sessions <= 0:  # nothing to show yet: better an empty card than a row of zeros
        return empty
    updated_s = int(updated or 0)
    if updated_s > 10_000_000_000:  # OpenCode stores milliseconds; the rest of the app uses seconds
        updated_s //= 1000
    t_in, t_out = int(t_in or 0), int(t_out or 0)
    c_read, c_write = int(c_read or 0), int(c_write or 0)
    return {
        "ok": True,
        "total": t_in + t_out + c_read + c_write,
        "input": t_in,
        "output": t_out,
        "cache_read": c_read,
        "cache_write": c_write,
        "reasoning": int(reasoning or 0),
        "cost": round(float(cost or 0), 4),
        "sessions": sessions,
        "projects": int(projects or 0),
        "updated": updated_s,
    }


def _find_pythonw() -> str | None:
    """The Python that runs the deployed worker scripts: only when spyhop itself runs from Python.
    The exe never hands its workers to a Python installed on the PC: it can be old, broken or missing modules,
    and then the workers die before writing a line (reports 20261129-0427, 20261129-1747, 20261130-1835).
    The exe runs them itself (--worker)."""
    if getattr(sys, "frozen", False):
        return None
    exe = Path(sys.executable)
    pw = exe.with_name("pythonw.exe")
    return str(pw if pw.is_file() else exe)


def _bundled_src_dir() -> Path:
    for candidate in (_BUNDLE / "src", _BUNDLE / "windows", _BUNDLE, Path(__file__).resolve().parent):
        if (candidate / "spyhop_common.py").is_file():
            return candidate
    return _BUNDLE


def _fresh_pyinstaller_env() -> dict:
    """Environment for children that may launch spyhop's own frozen exe again.

    A PyInstaller onefile app's children inherit _PYI_* bookkeeping that makes the
    bootloader treat the next launch as a subprocess of this app. If it is started
    through a terminal or UAC, that parent chain no longer exists and PyInstaller
    aborts with 'Security validation failure: invalid originating onefile parent
    process'. Strip the bookkeeping and ask the bootloader to reset its environment.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("_PYI_") and k != "_MEIPASS2"}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def _shell_execute_fresh(*args) -> int:
    """ShellExecuteW that asks a relaunched spyhop exe to reset its PyInstaller environment."""
    old = os.environ.get("PYINSTALLER_RESET_ENVIRONMENT")
    os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    try:
        return int(ctypes.windll.shell32.ShellExecuteW(None, *args))
    finally:
        if old is None:
            os.environ.pop("PYINSTALLER_RESET_ENVIRONMENT", None)
        else:
            os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = old


def _write_cmd(path: Path, content: str) -> None:
    """Write a .cmd shim that cmd.exe reads right. cmd.exe reads batch files in the console (OEM) code page, so a
    user name with accents or another alphabet in a path (C:\\Users\\José\\...) can't go as ASCII (report
    20261125-1659: "'ascii' codec can't encode", every fix failed). Try ASCII, then the OEM code page, and as a
    last resort UTF-8 with "chcp 65001" first."""
    try:
        path.write_bytes(content.encode("ascii"))
        return
    except UnicodeEncodeError:
        pass
    try:
        path.write_bytes(content.encode("oem"))
        return
    except (UnicodeEncodeError, LookupError):
        pass
    path.write_bytes(content.replace("@echo off\r\n", "@echo off\r\nchcp 65001 >nul\r\n", 1).encode("utf-8"))


def _write_posix_shim(path: Path, content: str) -> None:
    """Write an executable POSIX shell shim atomically (Linux)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8", newline="\n")
    try:
        tmp.chmod(0o755)
    except OSError:
        pass
    os.replace(tmp, path)


def _deploy_posix_shims(py_exe: str | None) -> None:
    """POSIX shell shims for the 'opencode', 'spyhop*' commands in BIN_DIR (enabled on PATH by _update_user_path)."""
    import shlex

    q = shlex.quote
    if py_exe:
        pyw_exe = Path(py_exe).with_name("pythonw")
        pyw = str(pyw_exe) if pyw_exe.is_file() else py_exe
        body = {
            "opencode": f"exec {q(py_exe)} {q(str(SCRIPTS_DIR / 'zen_lane.py'))} \"$@\"\n",
            "opencode-desktop": f"exec {q(pyw)} {q(str(SCRIPTS_DIR / 'zen_lane.py'))} --spyhop-desktop \"$@\"\n",
            "spyhop-hop": f"exec {q(py_exe)} {q(str(SCRIPTS_DIR / 'zen_hop.py'))} \"$@\"\n",
            "spyhop-doctor": f"exec {q(py_exe)} {q(str(SCRIPTS_DIR / 'doctor.py'))} \"$@\"\n",
            "spyhop-keeper": f"exec {q(py_exe)} {q(str(SCRIPTS_DIR / 'warp_keeper.py'))} \"$@\"\n",
            "spyhop-guard": f"exec {q(py_exe)} {q(str(SCRIPTS_DIR / 'zen_guard.py'))} \"$@\"\n",
            "spyhop": f"exec {q(py_exe)} {q(str(Path(__file__).resolve()))} \"$@\"\n",
        }
    else:
        exe = sys.executable
        reset = "export PYINSTALLER_RESET_ENVIRONMENT=1\n"
        body = {
            "opencode": f"{reset}exec {q(exe)} --lane \"$@\"\n",
            "opencode-desktop": f"{reset}exec {q(exe)} --lane --spyhop-desktop \"$@\"\n",
            "spyhop-hop": f"{reset}exec {q(exe)} --hop \"$@\"\n",
            "spyhop-doctor": f"{reset}exec {q(exe)} --doctor \"$@\"\n",
            "spyhop-keeper": f"{reset}exec {q(exe)} --worker keeper\n",
            "spyhop-guard": f"{reset}exec {q(exe)} --worker guard\n",
            "spyhop": f"{reset}exec {q(exe)} \"$@\"\n",
        }
    for name, content in body.items():
        _write_posix_shim(BIN_DIR / name, "#!/bin/sh\n" + content)


def _deploy_scripts_and_shims() -> dict[str, str]:
    ensure_dirs()
    src_dir = _bundled_src_dir()
    for fname in _WORKER_FILES:
        src = src_dir / fname
        if src.is_file():
            shutil.copy2(src, SCRIPTS_DIR / fname)

    # Frozen: the shims must call spyhop.exe (a user's PC may have no Python at all, and a shim pointing inside
    # PyInstaller's temp folder dies with the app). From source: the Python that is running this file.
    py_exe = None if getattr(sys, "frozen", False) else sys.executable

    if sys.platform != "win32":
        _deploy_posix_shims(py_exe)
        return {"scripts_dir": str(SCRIPTS_DIR), "bin_dir": str(BIN_DIR)}

    if py_exe:
        pyw_exe = str(Path(py_exe).with_name("pythonw.exe"))
        if not Path(pyw_exe).is_file():
            pyw_exe = py_exe
        wrappers = {
            "opencode.cmd": f'@echo off\r\n"{py_exe}" "{SCRIPTS_DIR / "zen_lane.py"}" %*\r\nexit /b %ERRORLEVEL%\r\n',
            "opencode-desktop.cmd": f'@echo off\r\nstart "" "{pyw_exe}" "{SCRIPTS_DIR / "zen_lane.py"}" --spyhop-desktop %*\r\n',
            "spyhop-hop.cmd": f'@echo off\r\n"{py_exe}" "{SCRIPTS_DIR / "zen_hop.py"}" %*\r\nexit /b %ERRORLEVEL%\r\n',
            "spyhop-doctor.cmd": f'@echo off\r\n"{py_exe}" "{SCRIPTS_DIR / "doctor.py"}" %*\r\nexit /b %ERRORLEVEL%\r\n',
            "spyhop-keeper.cmd": f'@echo off\r\n"{py_exe}" "{SCRIPTS_DIR / "warp_keeper.py"}" %*\r\nexit /b %ERRORLEVEL%\r\n',
            "spyhop-guard.cmd": f'@echo off\r\n"{py_exe}" "{SCRIPTS_DIR / "zen_guard.py"}" %*\r\nexit /b %ERRORLEVEL%\r\n',
            "spyhop.cmd": f'@echo off\r\nstart "" "{pyw_exe}" "{Path(__file__).resolve()}" %*\r\n',
        }
        for name, content in wrappers.items():
            _write_cmd(BIN_DIR / name, content)
    elif getattr(sys, "frozen", False):
        exe = sys.executable
        reset = '@echo off\r\nset "PYINSTALLER_RESET_ENVIRONMENT=1"\r\n'
        wrappers = {
            "opencode.cmd": f'{reset}"{exe}" --lane %*\r\nexit /b %ERRORLEVEL%\r\n',
            "opencode-desktop.cmd": f'{reset}start "" "{exe}" --lane --spyhop-desktop %*\r\n',
            "spyhop-hop.cmd": f'{reset}"{exe}" --hop %*\r\nexit /b %ERRORLEVEL%\r\n',
            "spyhop-doctor.cmd": f'{reset}"{exe}" --doctor %*\r\nexit /b %ERRORLEVEL%\r\n',
            "spyhop-keeper.cmd": f'{reset}"{exe}" --worker keeper\r\nexit /b %ERRORLEVEL%\r\n',
            "spyhop-guard.cmd": f'{reset}"{exe}" --worker guard\r\nexit /b %ERRORLEVEL%\r\n',
            "spyhop.cmd": f'{reset}start "" "{exe}" %*\r\n',
        }
        for name, content in wrappers.items():
            _write_cmd(BIN_DIR / name, content)

    return {"scripts_dir": str(SCRIPTS_DIR), "bin_dir": str(BIN_DIR)}


# ---------------------------------------------------------------------------
# Background worker lifecycle (keeper hosts the :41987 proxy, guard rotates on quota walls)
# ---------------------------------------------------------------------------
_WORKERS = {
    "keeper": ("warp_keeper.py", TASK_KEEPER, MUTEX_KEEPER),
    "guard": ("zen_guard.py", TASK_GUARD, MUTEX_GUARD),
}
_STAMP_FILE = DEST_DIR / "worker_version.txt"


def _disabled_flag(name: str) -> Path:
    return DEST_DIR / f"{name}.disabled"


def _bundle_fingerprint() -> str:
    """Hash of the worker code shipped with this build, used to detect stale deployed workers."""
    h = hashlib.sha256()
    src = _bundled_src_dir()
    for fname in _WORKER_FILES:
        fp = src / fname
        if fp.is_file():
            h.update(fname.encode())
            h.update(fp.read_bytes())
    if getattr(sys, "frozen", False):
        h.update(str(sys.executable).lower().encode())
    return h.hexdigest()[:20]


def _worker_procs(name: str) -> list:
    script = _WORKERS[name][0]
    me = os.getpid()
    found = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            if proc.info["pid"] == me:
                continue
            pname = (proc.info.get("name") or "").lower()
            cmd = " ".join(proc.info.get("cmdline") or []).lower()
            if ("python" in pname and script in cmd) or f"--worker {name}" in cmd:
                found.append(proc)
        except Exception:
            pass
    return found


_worker_start_lock = threading.Lock()
_worker_start_until: dict[str, float] = {}


def _stop_worker_processes(name: str) -> int:
    with _worker_start_lock:
        _worker_start_until.pop(name, None)
    killed = 0
    for proc in _worker_procs(name):
        try:
            proc.kill()
            killed += 1
        except Exception:
            pass
    for _ in range(20):
        if not _is_mutex_held(_WORKERS[name][2]):
            break
        time.sleep(0.15)
    return killed


def _worker_task_action(name: str) -> tuple[str, str]:
    """(program, arguments) the sign-in task of a worker should run with this build."""
    script = _WORKERS[name][0]
    pyw = _find_pythonw()
    if pyw and (SCRIPTS_DIR / script).is_file():
        return pyw, f'"{SCRIPTS_DIR / script}"'
    return sys.executable, f"--worker {name}"


def _task_run_level(task_name: str) -> str | None:
    """RunLevel of a scheduled task ('HighestAvailable' when it starts elevated), None if unreadable."""
    return scheduled_task_run_level(task_name)


def _task_is_current(name: str) -> bool | None:
    """None: no sign-in task. False: the task runs another program or does not run elevated: an exe that was
    moved, deleted or replaced by a download somewhere else, a Python installed on the PC, or an old task
    registered without highest privileges (which Windows won't let start a task that needs admin)."""
    task_name = _WORKERS[name][1]
    found = _task_action(task_name)
    if found is None:
        return None
    command, arguments = found
    if not command:
        level = _task_run_level(task_name)
        return level in (None, "HighestAvailable", "Highest")
    want_command, want_arguments = _worker_task_action(name)

    def same(a: str, b: str) -> bool:
        return " ".join(a.strip().strip('"').split()).lower() == " ".join(b.strip().strip('"').split()).lower()

    if not (same(command, want_command) and same(arguments, want_arguments)):
        return False
    return _task_run_level(task_name) in ("HighestAvailable", "Highest")


def _start_worker(name: str, wait: float = 5.0) -> tuple[bool, str]:
    """Return success when a worker is running, or 'starting' when its launch was accepted."""
    with _worker_start_lock:
        return _launch_worker(name, wait)


def _launch_worker(name: str, wait: float) -> tuple[bool, str]:
    script, task_name, mutex = _WORKERS[name]
    if _is_mutex_held(mutex):
        _worker_start_until.pop(name, None)
        return True, "already running"
    if time.monotonic() < _worker_start_until.get(name, 0):
        return True, "starting"
    _deploy_scripts_and_shims()

    def _wait_up(how: str, process=None) -> tuple[bool, str]:
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if _is_mutex_held(mutex):
                return True, how
            if process is not None and process.poll() is not None:
                return False, how
            time.sleep(0.25)
        if _is_mutex_held(mutex):
            return True, how
        if process is not None and process.poll() is not None:
            return False, how
        _worker_start_until[name] = time.monotonic() + 25
        return True, "starting"

    if sys.platform == "win32" and _task_is_current(name):   # a task for another program would "start" and run nothing
        res = run_hidden(["schtasks", "/Run", "/TN", task_name], timeout=8.0)
        if res.returncode == 0:
            return _wait_up("Scheduled Task")

    launch_flags: dict = {"close_fds": True}
    if sys.platform == "win32":
        launch_flags["creationflags"] = CREATE_NO_WINDOW | DETACHED_PROCESS
    else:
        launch_flags["start_new_session"] = True

    pyw = _find_pythonw()
    if pyw and (SCRIPTS_DIR / script).is_file():
        process = subprocess.Popen(
            [pyw, str(SCRIPTS_DIR / script)],
            **launch_flags,
        )
        result = _wait_up("background daemon", process)
        if result[0]:
            return result

    if getattr(sys, "frozen", False):
        process = subprocess.Popen(
            [sys.executable, "--worker", name],
            env=_fresh_pyinstaller_env(),
            **launch_flags,
        )
        return _wait_up("bundled daemon", process)
    return False, f"could not start {name}"


# ---------------------------------------------------------------------------
# Plain-language error explanations
# ---------------------------------------------------------------------------
# (needles, code, title, explanation, fix action or None). First match wins.
_ERROR_RULES: tuple = (
    (("aborterror", "operation was aborted", "the user aborted"), None, "", "", None),
    (("custom proxy authentication failed",), "custom_auth",
     "Your proxy rejected the login", "Copy the full proxy URL from your provider and save it in My own proxy.", None),
    (("custom proxy unavailable", "selected vpn unavailable"), "selected_route_down",
     "The selected connection is unavailable", "Check the selected connection in Advanced.", None),
    (("name 'sys' is not defined",), "proxy_bug",
     "Proxy crashed (old bug, fixed in this version)",
     "An older copy of the background proxy had a bug. This version fixes it and restarts the background service with the new code automatically.",
     "restart_workers"),
    (("econnrefused", "connection refused"), "proxy_down",
     "OpenCode couldn't reach the local proxy",
     "Nothing was listening on 127.0.0.1:41987, usually because the background service was stopped or restarting. It now restarts itself within a few seconds.",
     "start_keeper"),
    (("strict fail-closed",), "strict_block",
     "Blocked by Strict Fail-Closed mode",
     "WARP was down and Strict mode refuses to send traffic without it. Reconnect WARP, or turn Strict mode off.",
     "repair_warp"),
    (("freeusagelimit", "free usage", "quotaexceeded", "quota exceeded", "rate limit", "rate_limit",
      "ratelimit", "too many requests", "status=429", "status: 429", "status 429", "code=429"), "rate_limited",
     "Free usage limit reached",
     "OpenCode's free limit was hit for this IP. spyhop Guard rotates to a fresh IP automatically; press Fix to rotate right now.",
     "hop"),
    (("err_proxy_tunnel", "proxy refused to open a tunnel"), "tunnel_failed",
     "The proxy couldn't reach the AI server",
     "Your connection (WARP, custom proxy or internet) dropped while OpenCode was talking to the server. Press Fix to repair WARP, then send 'continue'.",
     "repair_warp"),
    (("enotfound", "getaddrinfo", "eai_again", "name or service not known"), "dns",
     "Couldn't look up the server address",
     "No internet connection, or DNS is blocked. Check your connection; press Fix to reconnect WARP.",
     "repair_warp"),
    (("eaddrinuse", "address already in use"), "port_busy",
     "OpenCode's service port is busy",
     "A stuck OpenCode background process is holding its port. Press Fix to clear it.",
     "fix_port"),
    (("econnreset", "socket hang up", "connection was closed", "other side closed", "connection reset"), "conn_dropped",
     "Connection dropped mid-reply",
     "The connection closed while the model was answering (often during an IP rotation). Just send 'continue' to resume.",
     None),
    (("etimedout", "timed out", "timeout"), "timeout",
     "The server took too long to respond",
     "The network is slow or WARP is reconnecting. Wait a few seconds and send 'continue'.",
     None),
)

# The same explanations in Spanish (code -> (title, explanation)).
_ERROR_RULES_ES = {
    "custom_auth": ("Tu proxy rechazó las credenciales",
                    "Copia la URL completa de tu proveedor y guárdala en Mi propio proxy."),
    "selected_route_down": ("La conexión elegida no responde", "Revisa la conexión elegida en Avanzado."),
    "proxy_bug": ("El proxy se cayó (fallo antiguo, ya arreglado)",
                  "Una copia antigua del proxy en segundo plano tenía un fallo. Esta versión lo arregla y reinicia "
                  "el servicio en segundo plano con el código nuevo automáticamente."),
    "proxy_down": ("OpenCode no pudo llegar al proxy local",
                   "No había nada escuchando en 127.0.0.1:41987, normalmente porque el servicio en segundo plano estaba "
                   "parado o reiniciándose. Ahora se vuelve a poner en marcha solo en unos segundos."),
    "strict_block": ("Bloqueado por el modo estricto",
                     "WARP estaba caído y el modo estricto no deja salir nada sin él. Vuelve a conectar WARP o "
                     "desactiva el modo estricto."),
    "rate_limited": ("Límite de uso gratis alcanzado",
                     "Se ha llegado al límite gratis de OpenCode con esta IP. spyhop Guard cambia a una IP nueva "
                     "automáticamente; pulsa Arreglar para cambiarla ahora mismo."),
    "tunnel_failed": ("El proxy no pudo llegar al servidor de IA",
                      "Tu conexión (WARP, tu proxy o internet) se cortó mientras OpenCode hablaba con el servidor. "
                      "Pulsa Arreglar para reparar WARP y luego envía 'continue'."),
    "dns": ("No se pudo encontrar la dirección del servidor",
            "No hay internet o el DNS está bloqueado. Revisa tu conexión; pulsa Arreglar para reconectar WARP."),
    "port_busy": ("El puerto del servicio de OpenCode está ocupado",
                  "Un proceso de OpenCode atascado en segundo plano tiene ocupado su puerto. Pulsa Arreglar para "
                  "liberarlo."),
    "conn_dropped": ("La conexión se cortó a mitad de respuesta",
                     "La conexión se cerró mientras el modelo respondía (a menudo durante un cambio de IP). "
                     "Envía 'continue' y seguirá."),
    "timeout": ("El servidor tardó demasiado en responder",
                "La red va lenta o WARP se está reconectando. Espera unos segundos y envía 'continue'."),
}
_WHERE_ES = {"chat": "chat", "model list refresh": "lista de modelos", "background": "segundo plano"}

_LOG_KV_RE = re.compile(r'(\w+)=("(?:[^"\\]|\\.)*"|\S+)')


def _explain_error(text: str) -> dict | None:
    low = text.lower()
    for needles, code, title, detail, fix in _ERROR_RULES:
        if any(n in low for n in needles):
            if code is None:
                return None
            if code in _ERROR_RULES_ES and ui_lang() == "es":
                title, detail = _ERROR_RULES_ES[code]
            return {"code": code, "title": title, "detail": detail, "fix": fix}
    first = text.split("\\n")[0].strip().strip('"')
    return {"code": "other", "title": L("OpenCode reported an error", "OpenCode avisó de un error"),
            "detail": first[:200], "fix": None}


def _error_for_connection(error: dict, egress: dict) -> dict:
    mode = egress.get("mode")
    code = error.get("code")
    if mode not in ("custom", "vpn"):
        return error
    vpn = mode == "vpn"
    name = (egress.get("vpn_name") or "VPN") if vpn else L("your proxy", "tu proxy")
    action = ("wg_manage" if egress.get("vpn_id") == "wireguard" else "open_vpn") if vpn else "hop"
    if code == "rate_limited":
        if action == "wg_manage":
            detail = L("OpenCode reached its free limit. Choose another WireGuard tunnel in spyhop, or wait for the reset.",
                       "OpenCode llegó al límite gratis. Elige otro túnel WireGuard en spyhop o espera al restablecimiento.")
        elif vpn:
            detail = L(f"OpenCode reached its free limit. Change servers in {name}, or wait for the limit to reset.",
                       f"OpenCode llegó al límite gratis. Cambia de servidor en {name} o espera a que se restablezca el límite.")
        else:
            detail = L("OpenCode reached its free limit. Reconnect your proxy to try another connection.",
                       "OpenCode llegó al límite gratis. Reconecta el proxy para probar otra conexión.")
        return {**error, "detail": detail, "fix": action}
    if code in ("strict_block", "tunnel_failed", "dns", "timeout", "selected_route_down") or (
            code == "other" and "warp" in str(error.get("detail", "")).lower()):
        detail = (L(f"Check that {name} is connected and try again in your OpenCode chat.",
                    f"Comprueba que {name} esté conectada y vuelve a intentarlo en tu chat de OpenCode.") if vpn else
                  L("Check your proxy address, protocol and balance, or reconnect the proxy and try again.",
                    "Comprueba la dirección, el tipo y el saldo del proxy, o reconéctalo y vuelve a intentarlo."))
        return {**error, "detail": detail, "fix": action}
    return error


def _recent_wall_times(window: float = 900.0) -> list[int]:
    """Timestamps of "free limit" errors in opencode.log during the last `window` seconds."""
    from datetime import datetime

    now = time.time()
    out: list[int] = []
    for line in _tail_lines(OPENCODE_LOG_FILE, 600):
        if "level=ERROR" not in line:
            continue
        kv = {k: v.strip('"') for k, v in _LOG_KV_RE.findall(line)}
        info = _explain_error(f"{kv.get('cause', '')} {kv.get('message', '')}")
        if not info or info.get("code") != "rate_limited":
            continue
        try:
            ts = int(datetime.fromisoformat(kv.get("timestamp", "").replace("Z", "+00:00")).timestamp())
        except Exception:
            continue
        if now - ts <= window:
            out.append(ts)
    return out


def _used_ips_summary(guard_state: dict, now: float | None = None) -> dict:
    """Numbers for the top of the "Used IPs" tab, from guard/state.json.

    tried_today: new addresses since the last daily reset (~01:05 UTC, when every address's free messages
    come back). used_up: addresses still marked used up. back_at: when the soonest of them comes back
    (epoch; the UI shows it in local time).
    """
    from spyhop_common import next_free_reset
    now = time.time() if now is None else now
    day = int(next_free_reset(now))
    until: list[float] = []
    for v in (guard_state.get("burnt_until") or {}).values():
        try:
            if float(v or 0) > now:
                until.append(float(v))
        except (TypeError, ValueError):
            continue
    tried = int(guard_state.get("day_hops", 0) or 0) if int(guard_state.get("day_key", 0) or 0) == day else 0
    # Older guards didn't count: every address used up today was tried today, at least.
    tried = max(tried, sum(1 for v in until if int(v) == day))
    return {"tried_today": tried, "used_up": len(until), "back_at": int(min(until)) if until else 0}


# One "limit incident" = from the moment OpenCode hits the free limit until a new IP really works.
INCIDENT_QUIET = 60      # a new IP with no limit error for this long = fixed (re-walls come 13-30 s after a hop)
INCIDENT_DONE_SHOW = 600 # how long the panel keeps saying "fixed"


def _latest_verified_exit_rotation(exits_state: dict) -> float:
    """Newest IP change recorded for a verified per-session exit (agent_exits)."""
    latest = 0.0
    agents = exits_state.get("agents") if isinstance(exits_state, dict) else None
    if not isinstance(agents, dict):
        return latest
    for rec in agents.values():
        if not isinstance(rec, dict) or rec.get("status") != "verified":
            continue
        if not rec.get("ip") and not rec.get("prefix"):
            continue
        try:
            at = max(float(rec.get("last_rotation") or 0), float(rec.get("created") or 0))
        except (TypeError, ValueError):
            continue
        if at > latest:
            latest = at
    return latest


def effective_last_hop(guard_state: dict, exits_state: dict | None = None) -> float:
    """Latest verified IP change, from the shared guard or a per-session exit.

    Newer guards rotate a per-session exit when OpenCode hits the free limit and
    record that change in exits/state.json instead of updating guard/state.json's
    last_hop. Ignoring it kept the health panel stuck on "Changing the
    connection..." long after a new exit had already been verified.
    """
    try:
        shared = float((guard_state or {}).get("last_hop") or 0)
    except (TypeError, ValueError):
        shared = 0.0
    return max(shared, _latest_verified_exit_rotation(exits_state or {}))


def step_incident(inc: dict, now: float, *, active: bool, rotating: bool, last_wall: float, last_hop: float,
                  guard_failed: int, backoff_until: float) -> dict:
    """Advance the limit-incident state. Pure function so it can be tested; returns the new state.

    phase: "none" | "fixing" | "checking" (new IP, waiting to see if it holds) | "paused" | "done".
    `active` is False when auto-rotation can't run anyway (guard off, direct mode); the health issues
    explain that case, so no incident is shown.
    """
    inc = dict(inc or {})
    phase = inc.get("phase", "none")
    ongoing = phase in ("fixing", "checking", "paused")
    limit_open = bool(last_wall) and last_wall >= (last_hop or 0) - 2 and now - last_wall < 180
    paused = bool(backoff_until and backoff_until > now)

    def start() -> None:
        inc.update(id=int(inc.get("id", 0) or 0) + 1, since=float(last_wall or now), tried=0, took=0, ended=0,
                   burnt_hop=0, resumed=0)

    if not active:
        if ongoing:
            inc["phase"] = "none"
        return inc
    new_ip = bool(last_hop) and last_hop >= float(inc.get("since", 0) or 0) - 2  # an IP taken during this incident
    if paused:
        if not ongoing:
            start()
        inc["phase"] = "paused"
        inc["retry_at"] = float(backoff_until)
    elif rotating or limit_open:
        if not ongoing:
            start()
            new_ip = False
        inc["phase"] = "fixing"
    elif phase == "paused":
        # The pause just ended: the guard takes its next address within a few seconds.
        inc.update(phase="fixing", resumed=now)
    elif ongoing:
        if new_ip and (not last_wall or last_wall < last_hop - 2):
            if now - last_hop < INCIDENT_QUIET:
                inc["phase"] = "checking"
            else:
                inc.update(phase="done", ended=now, took=max(0.0, last_hop - float(inc.get("since", last_hop))))
        elif now - float(inc.get("resumed", 0) or 0) < INCIDENT_QUIET:
            pass  # after a pause: give the guard a moment to rotate
        else:
            inc["phase"] = "none"  # the limit went quiet without a new IP (nothing was waiting): just drop it
    elif phase == "done" and now - float(inc.get("ended", 0) or 0) > INCIDENT_DONE_SHOW:
        inc["phase"] = "none"

    if inc.get("phase") in ("fixing", "checking", "paused"):
        # Count used-up addresses ourselves (a new IP followed by the limit again). The guard's own counter
        # still holds the previous incident's number at first, so it's only used for the pause (where it's
        # exact and we may have missed tries between polls).
        if new_ip and limit_open and last_hop != inc.get("burnt_hop"):
            inc["burnt_hop"] = last_hop
            inc["tried"] = int(inc.get("tried", 0) or 0) + 1
        if inc["phase"] == "paused":
            inc["tried"] = max(int(inc.get("tried", 0) or 0), int(guard_failed or 0))
    return inc


_OC_SERVICE_STATE = Path.home() / ".local" / "state" / "opencode" / "service.json"
_oc_service_cache: dict = {"at": 0.0, "failed": False}
_LOCAL_OPENER = None


def _local_opener():
    """One urllib opener for localhost, reused. Building it loads the whole Windows certificate store
    (SSLContext.load_default_certs), which took ~100 ms every time the status poll rebuilt it."""
    global _LOCAL_OPENER
    if _LOCAL_OPENER is None:
        import urllib.request
        _LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # local: never via a proxy
    return _LOCAL_OPENER


def _opencode_service_failed(max_age: float = 20.0) -> bool:
    """True when OpenCode's background service is up but reports itself broken (GET /api/info answers 500).
    That happens when it started while there was no way out (proxy down): it stays broken, and OpenCode
    Desktop then refuses to start with "Background service failed to start" until the service is restarted."""
    now = time.time()
    if now - _oc_service_cache["at"] < max_age:
        return bool(_oc_service_cache["failed"])
    failed = False
    try:
        info = json.loads(_OC_SERVICE_STATE.read_text(encoding="utf-8"))
        url = str(info.get("url") or "")
        if url.startswith("http://127.0.0.1:") or url.startswith("http://localhost:"):
            import base64
            import urllib.error
            import urllib.request
            req = urllib.request.Request(url.rstrip("/") + "/api/info")
            if info.get("password"):
                token = base64.b64encode(f"opencode:{info['password']}".encode("utf-8")).decode("ascii")
                req.add_header("Authorization", "Basic " + token)
            opener = _local_opener()
            try:
                opener.open(req, timeout=2.0).close()
            except urllib.error.HTTPError as exc:
                failed = exc.code == 500
    except Exception:
        failed = False
    _oc_service_cache.update(at=now, failed=failed)
    return failed


def _restart_opencode_service() -> bool:
    """Restart OpenCode's background service and verify it is wired when spyhop is on."""
    from spyhop_common import is_spyhop_off
    enable = not is_spyhop_off()
    if enable:
        try:
            res = opencode_service.ensure_wired(True, SERVICE_PROXY_PORT, start_if_stopped=True,
                                                reason="restart_oc_service")
            ok = bool(res.get("ok") and res.get("wired") and res.get("running") is not False)
        except Exception:
            ok = False
    else:
        cli = find_opencode_cli()
        if not cli:
            return False
        run_hidden([cli, "service", "restart"], timeout=20.0)
        ok = True
    _memo_clear("ocsvc")
    _oc_service_cache["at"] = 0.0
    return ok and not _opencode_service_failed(max_age=0)


def _ocsvc_watchdog(reason: str = "app") -> dict:
    """Verify the running OpenCode service really uses spyhop (and repair drift); never starts a stopped one."""
    try:
        res = opencode_service.watchdog_tick(SERVICE_PROXY_PORT, enable=True)
    except Exception as exc:
        return {"action": "failed", "ok": False, "error": str(exc)}
    if res.get("action") not in (None, "none", "skip"):
        _memo_clear("ocsvc")
        _oc_service_cache["at"] = 0.0
        try:
            append_log(DEST_DIR / "logs" / "opencode_service.log",
                       f"app({reason}): watchdog action={res.get('action')}"
                       + (f" error={res.get('error')}" if res.get("error") else ""))
        except Exception:
            pass
    return res


def _recent_opencode_errors(limit: int = 8) -> list[dict]:
    """Translate recent ERROR lines in opencode.log into short, deduplicated explanations."""
    from datetime import datetime

    events: list[dict] = []
    for line in _tail_lines(OPENCODE_LOG_FILE, 600):
        if "level=ERROR" not in line:
            continue
        kv = {k: v.strip('"') for k, v in _LOG_KV_RE.findall(line)}
        message = kv.get("message", "")
        info = _explain_error(f"{kv.get('cause', '')} {message}")
        if not info:
            continue
        ts = 0
        try:
            ts = int(datetime.fromisoformat(kv.get("timestamp", "").replace("Z", "+00:00")).timestamp())
        except Exception:
            pass
        low_msg = message.lower()
        where = "chat" if "session" in low_msg else ("model list refresh" if "models" in low_msg else "background")
        # merge repeats of the same error, but only when they're close together (a "×54" spanning hours misleads)
        if events and events[-1]["code"] == info["code"] and (not ts or not events[-1]["ts"] or ts - events[-1]["ts"] < 600):
            ev = events[-1]
            ev["count"] += 1
            ev["ts"] = ts or ev["ts"]
            if where == "chat":
                ev["where"] = "chat"
            continue
        events.append({**info, "ts": ts, "count": 1, "where": where})
    if ui_lang() == "es":
        for ev in events:
            ev["where"] = _WHERE_ES.get(ev["where"], ev["where"])
    return list(reversed(events))[:limit]


_POSIX_PATH_MARK = "# spyhop PATH"


def _posix_profile_files() -> list[Path]:
    home = Path.home()
    files = [home / ".profile"]
    for name in (".bashrc", ".bash_profile", ".zshrc"):
        p = home / name
        if p.is_file():
            files.append(p)
    return files


def _update_user_path(add: bool) -> bool:
    if sys.platform != "win32":
        target = str(BIN_DIR)
        line = f'export PATH="{target}:$PATH"  {_POSIX_PATH_MARK}'
        for profile in _posix_profile_files():
            try:
                cur = profile.read_text(encoding="utf-8", errors="replace") if profile.is_file() else ""
                lines = [ln for ln in cur.splitlines() if _POSIX_PATH_MARK not in ln]
                if add:
                    lines.append(line)
                new = "\n".join(lines) + ("\n" if lines else "")
                if new != cur:
                    profile.parent.mkdir(parents=True, exist_ok=True)
                    profile.write_text(new, encoding="utf-8")
            except Exception:
                pass
        target_abs = os.path.abspath(target)
        parts = [
            p for p in os.environ.get("PATH", "").split(os.pathsep)
            if p and os.path.abspath(p) != target_abs
        ]
        if add:
            parts.insert(0, target)
        os.environ["PATH"] = os.pathsep.join(parts)
        return True

    import winreg

    target = str(BIN_DIR).rstrip("\\")
    drop = {target.lower()}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
            try:
                cur, reg_type = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                cur, reg_type = "", winreg.REG_EXPAND_SZ
            parts = [p for p in str(cur).split(";") if p and p.rstrip("\\").lower() not in drop]
            if add:
                new_parts = [target, *parts]
            else:
                new_parts = parts
            winreg.SetValueEx(key, "Path", 0, reg_type, ";".join(new_parts))
        return True
    except Exception:
        return False


def _user_path_has_bin() -> bool:
    if sys.platform != "win32":
        target_abs = os.path.abspath(str(BIN_DIR))
        parts = [os.path.abspath(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p]
        if parts and parts[0] == target_abs:
            return True
        for profile in _posix_profile_files():
            try:
                if _POSIX_PATH_MARK in profile.read_text(encoding="utf-8", errors="replace"):
                    return True
            except Exception:
                pass
        return False

    import winreg

    target = str(BIN_DIR).rstrip("\\").lower()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_READ) as key:
            cur, _ = winreg.QueryValueEx(key, "Path")
            parts = [p.rstrip("\\").lower() for p in str(cur).split(";") if p]
            return bool(parts and parts[0] == target)
    except Exception:
        return False


def _xdg_autostart_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "autostart"


def _xdg_desktop_entry(name: str, command: str) -> str:
    return ("[Desktop Entry]\n"
            "Type=Application\n"
            f"Name={name}\n"
            f"Exec={command}\n"
            "Terminal=false\n"
            "X-GNOME-Autostart-enabled=true\n")


def _ensure_dependencies(*, include_webview2: bool = False, include_opencode: bool = True,
                         include_warp: bool = True) -> dict[str, tuple[bool, str]]:
    """Download/install any missing pinned helper tools; never raises (results are (ok, plain message))."""
    try:
        import deps
        return deps.ensure_all(include_opencode=include_opencode, include_warp=include_warp,
                               include_webview2=include_webview2)
    except Exception as exc:
        try:
            append_log(DEST_DIR / "logs" / "deps.log", f"dependency setup failed: {exc}")
        except Exception:
            pass
        return {"deps": (False, str(exc))}


def _open_folder_path(path: Path) -> None:
    """Open a folder in the system file manager (Windows Explorer, macOS Finder, Linux xdg-open)."""
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(str(path))  # type: ignore[attr-defined]
        return
    opener = shutil.which("xdg-open") or (shutil.which("open") if sys.platform == "darwin" else None)
    if opener:
        subprocess.Popen([opener, str(path)], close_fds=True, start_new_session=True)
    else:
        webbrowser.open(path.as_uri())


def _clipboard_copy(text: str) -> None:
    """Copy text to the system clipboard on Windows (clip.exe) and Linux/macOS without extra Python deps."""
    if sys.platform == "win32":
        subprocess.run(["clip.exe"], input=text, text=True, creationflags=CREATE_NO_WINDOW, timeout=3.0)
        return
    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"],
                ["pbcopy"]):
        exe = shutil.which(cmd[0])
        if exe:
            subprocess.run([exe, *cmd[1:]], input=text, text=True, timeout=3.0)
            return
    try:
        import tkinter
        root = tkinter.Tk()
        root.withdraw()
        root.clipboard_clear()
        root.clipboard_append(text)
        root.update()
        root.destroy()
        return
    except Exception:
        pass
    raise RuntimeError("no clipboard helper found (install wl-clipboard, xclip, or xsel)")


def _heartbeat_age(path: Path) -> float | None:
    """Seconds since the worker last wrote its heartbeat, or None if it never did."""
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return None


class _NoProbeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _probe_http(url: str, proxy: str | None, timeout: float = PROBE_TIMEOUT) -> tuple[bool, str]:
    """Make one real HTTPS request. Returns (reached, stage).

    Any HTTP answer (even 403/429) proves DNS, TCP, TLS and the tunnel work; only transport errors
    count as failures. `stage` is one of: ok, proxy, timeout, upstream.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoProbeRedirect())
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"spyhop-probe/{VERSION}",
            "Cache-Control": "no-cache",
            "Accept": "*/*",
        },
    )
    if proxy:
        # These HTTPS probes must use the local proxy even when Windows or NO_PROXY bypasses it.
        req.set_proxy(urllib.parse.urlsplit(proxy).netloc, "http")
    try:
        with opener.open(req, timeout=timeout) as resp:
            resp.read(64)
        return True, "ok"
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:
            pass
        # 407/502/503/504 come from the proxy or its upstream, not from the far end.
        return (False, "upstream") if exc.code in (407, 502, 503, 504) else (True, "ok")
    except Exception as exc:
        text = str(getattr(exc, "reason", exc)).lower()
        if "custom proxy authentication failed" in text:
            return False, "custom_auth"
        if "custom proxy unavailable" in text:
            return False, "custom_down"
        if "selected vpn unavailable" in text:
            return False, "vpn_down"
        if "connection refused" in text or "errno 10061" in text or "actively refused" in text:
            return False, "proxy"
        if "timed out" in text or "timeout" in text:
            return False, "timeout"
        return False, "upstream"


# ---------------------------------------------------------------------------
# Custom window frame (frameless window + HTML title bar). The native move/resize loop can't
# be used because WebView2 owns the mouse, so the page drives it and we read the real cursor.
# ---------------------------------------------------------------------------
class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", _RECT), ("rcWork", _RECT), ("dwFlags", ctypes.c_ulong)]


# Private user32 instance: setting argtypes on the shared ctypes.windll.user32 broke the tray menu
# (other modules pass their own RECT class to GetWindowRect).
_user32 = ctypes.WinDLL("user32") if sys.platform == "win32" else None
if _user32 is not None:
    _user32.MonitorFromWindow.restype = ctypes.c_void_p
    _user32.MonitorFromWindow.argtypes = (ctypes.c_void_p, ctypes.c_ulong)
    _user32.GetMonitorInfoW.argtypes = (ctypes.c_void_p, ctypes.POINTER(_MONITORINFO))
    _user32.SetWindowPos.argtypes = (
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    )
    _user32.GetWindowRect.argtypes = (ctypes.c_void_p, ctypes.POINTER(_RECT))
_MIN_W, _MIN_H = 980, 680


def _find_hwnd(*, own: bool = False) -> int:
    windows = _spyhop_windows(title=WINDOW_TITLE, owner_pid=os.getpid() if own else None)
    return windows[0][0] if windows else 0


def _win_rect(hwnd: int) -> tuple[int, int, int, int]:
    r = _RECT()
    _user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def _cursor_pos() -> tuple[int, int]:
    p = _POINT()
    _user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def _work_area(hwnd: int) -> tuple[int, int, int, int]:
    mon = _user32.MonitorFromWindow(ctypes.c_void_p(hwnd), 2)  # MONITOR_DEFAULTTONEAREST
    mi = _MONITORINFO()
    mi.cbSize = ctypes.sizeof(_MONITORINFO)
    _user32.GetMonitorInfoW(mon, ctypes.byref(mi))
    w = mi.rcWork
    return w.left, w.top, w.right, w.bottom


def _dpi_scale(hwnd: int) -> float:
    try:
        return max(1.0, _user32.GetDpiForWindow(ctypes.c_void_p(hwnd)) / 96.0)
    except Exception:
        return 1.0


def _set_bounds(hwnd: int, x: int, y: int, w: int, h: int) -> None:
    _user32.SetWindowPos(ctypes.c_void_p(hwnd), None, int(x), int(y), int(w), int(h), 0x0004 | 0x0010)


def _set_corners(hwnd: int, rounded: bool) -> None:
    try:
        val = ctypes.c_int(2 if rounded else 1)  # DWMWCP_ROUND / DWMWCP_DONOTROUND (Windows 11)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), ctypes.c_uint(33), ctypes.byref(val), ctypes.sizeof(val))
    except Exception:
        pass


class _WindowFrame:
    """Window controls exposed to the HTML title bar (minimize / maximize / close / move / resize)."""

    def __init__(self) -> None:
        self._hwnd = 0
        self._maximized = False
        self._restore_rect: tuple[int, int, int, int] | None = None
        self._drag: dict | None = None
        self._lock = threading.Lock()

    def hwnd(self) -> int:
        if _user32 is None:
            return 0
        if not self._hwnd or not _user32.IsWindow(ctypes.c_void_p(self._hwnd)):
            self._hwnd = _find_hwnd(own=True)
        return self._hwnd

    # -- geometry: remember position and size like a regular desktop app ------
    def _geometry_file(self) -> Path:
        return DEST_DIR / "window.json"

    def save_geometry(self) -> None:
        hwnd = self.hwnd()
        if not hwnd or _user32.IsIconic(ctypes.c_void_p(hwnd)) or _user32.IsZoomed(ctypes.c_void_p(hwnd)):
            return  # never overwrite the restored box with the maximized one
        l, t, r, b = _win_rect(hwnd)
        if l <= -30000 or t <= -30000:
            return
        try:
            self._geometry_file().write_text(
                json.dumps({"x": l, "y": t, "w": r - l, "h": b - t}), encoding="utf-8")
        except Exception:
            pass

    def restore_geometry(self) -> None:
        hwnd = self.hwnd()
        if not hwnd:
            return
        try:
            data = json.loads(self._geometry_file().read_text(encoding="utf-8"))
            w, h = int(data["w"]), int(data["h"])
            x, y = int(data["x"]), int(data["y"])
        except Exception:
            return
        wl, wt_, wr, wb = _work_area(hwnd)
        w = max(_MIN_W, min(w, wr - wl))
        h = max(_MIN_H, min(h, wb - wt_))
        x = max(wl, min(x, wr - w))
        y = max(wt_, min(y, wb - h))
        _set_bounds(hwnd, x, y, w, h)

    def minimize(self) -> dict:
        hwnd = self.hwnd()
        if hwnd:
            _user32.ShowWindow(ctypes.c_void_p(hwnd), 6)  # SW_MINIMIZE
        return {"maximized": self._maximized}

    def _maximize(self, hwnd: int) -> None:
        self._restore_rect = _win_rect(hwnd)
        l, t, r, b = _work_area(hwnd)
        _set_corners(hwnd, False)
        _set_bounds(hwnd, l, t, r - l, b - t)
        self._maximized = True

    def _restore(self, hwnd: int) -> None:
        if self._restore_rect:
            l, t, r, b = self._restore_rect
            _set_bounds(hwnd, l, t, r - l, b - t)
        _set_corners(hwnd, True)
        self._maximized = False

    def toggle_maximize(self) -> dict:
        hwnd = self.hwnd()
        if not hwnd:
            return {"maximized": self._maximized}
        with self._lock:
            if self._maximized:
                self._restore(hwnd)
            else:
                self._maximize(hwnd)
        return {"maximized": self._maximized}

    def begin(self, kind: str) -> dict:
        hwnd = self.hwnd()
        if not hwnd:
            return {"maximized": self._maximized}
        with self._lock:
            cx, cy = _cursor_pos()
            rect = _win_rect(hwnd)
            if kind == "move" and self._maximized:
                # Dragging a maximized window restores it under the cursor (like native windows).
                rl, rt, rr, rb = self._restore_rect or (rect[0], rect[1], rect[0] + 1180, rect[1] + 790)
                w, h = rr - rl, rb - rt
                frac = (cx - rect[0]) / max(1, rect[2] - rect[0])
                nx, ny = cx - int(w * frac), cy - int(20 * _dpi_scale(hwnd))
                _set_corners(hwnd, True)
                _set_bounds(hwnd, nx, ny, w, h)
                self._maximized = False
                rect = (nx, ny, nx + w, ny + h)
            elif self._maximized:
                return {"maximized": True}
            self._drag = {"kind": kind, "cursor": (cx, cy), "rect": rect}
        return {"maximized": self._maximized}

    def step(self) -> None:
        d = self._drag
        if not d:
            return
        hwnd = self.hwnd()
        if not hwnd:
            return
        cx, cy = _cursor_pos()
        dx, dy = cx - d["cursor"][0], cy - d["cursor"][1]
        l, t, r, b = d["rect"]
        kind = d["kind"]
        if kind == "move":
            _set_bounds(hwnd, l + dx, t + dy, r - l, b - t)
            return
        s = _dpi_scale(hwnd)
        min_w, min_h = int(_MIN_W * s), int(_MIN_H * s)
        nl, nt, nr, nb = l, t, r, b
        if "e" in kind:
            nr = max(r + dx, l + min_w)
        if "w" in kind:
            nl = min(l + dx, r - min_w)
        if "s" in kind:
            nb = max(b + dy, t + min_h)
        if "n" in kind:
            nt = min(t + dy, b - min_h)
        _set_bounds(hwnd, nl, nt, nr - nl, nb - nt)

    def end(self) -> dict:
        d, self._drag = self._drag, None
        if d and d["kind"] == "move":
            hwnd = self.hwnd()
            if not hwnd:
                return {"maximized": self._maximized}
            _, cy = _cursor_pos()
            if cy <= _work_area(hwnd)[1] + 2:  # dropped on the top edge: snap to maximized
                with self._lock:
                    self._maximize(hwnd)
        return {"maximized": self._maximized}


class AvatarControlApi:
    """Backend controller exposed to the Avatar WebView2 UI."""

    def __init__(self) -> None:
        ensure_dirs()
        self._egress_lock = threading.Lock()
        self._egress_v6 = ""
        self._egress_checking = False
        self._egress_failed = False
        self._last_egress_ts = 0.0
        self._probe_lock = threading.Lock()
        self._probe: dict = {"ok": None, "code": "unknown", "ms": 0, "ts": 0}
        self._probe_checking = False
        self._probe_ts = 0.0
        self._last_local_v6 = ""
        self._edge_pool: list[str] = []
        self._action_lock = threading.Lock()
        self._startup_note = ""
        self._incident: dict = {"phase": "none", "id": 0}
        self._incident_lock = threading.Lock()
        self._fallback_proxy = None
        self._frame = _WindowFrame()
        self._window = None          # set by main()
        self._tray = None            # spyhop_tray.Tray, set by main()
        self._quitting = False
        self._state_cache: tuple[float, dict] | None = None
        self._state_lock = threading.Lock()
        self._token_cache: tuple[float, dict] | None = None
        self._token_lock = threading.Lock()
        # warp-cli status costs a process spawn (~50-220 ms measured on this PC). The 4 s UI poll
        # only needs to know when WARP changed, so it reads a short-lived answer instead.
        self._warp_cache: tuple[float, str, tuple[bool, str, str]] | None = None
        threading.Thread(target=self._startup_sync, daemon=True).start()
        self._refresh_egress_async(force=True)
        self._refresh_probe_async(force=True)
        self._refresh_pool_async()
        self._auto_heal_warp_startup()

    # ---- custom title bar (called from the HTML frame) ----
    def win_minimize(self) -> dict:
        return self._frame.minimize()

    def win_toggle_maximize(self) -> dict:
        return self._frame.toggle_maximize()

    def win_close(self) -> dict:
        if self.hide_to_tray():
            return {"ok": True, "hidden": True}
        self.quit_app()
        return {"ok": True}

    # ---- tray / window lifetime ----
    def hide_to_tray(self) -> bool:
        """Hide the window instead of closing it (when the tray is running and the user wants that)."""
        from spyhop_tray import load_settings, save_setting
        if self._quitting or not (self._tray and self._tray.alive) or not self._window:
            return False
        if not load_settings()["close_to_tray"]:
            return False
        try:
            self._frame.save_geometry()  # hiding is a normal "closed" state: keep the box for next launch
        except Exception:
            pass
        try:
            self._window.hide()
        except Exception:
            return False
        if not load_settings()["tray_tip_shown"]:
            save_setting("tray_tip_shown", True)
            self._tray.notify("info", L("spyhop is still running", "spyhop sigue funcionando"),
                              L("It keeps OpenCode working from the tray (by the clock). "
                                "Right-click the icon to quit.",
                                "Mantiene OpenCode funcionando desde la bandeja (junto al reloj). "
                                "Haz clic derecho en el icono para salir."), force=True)
        return True

    def show_window(self) -> None:
        w = self._window
        if not w:
            return
        try:
            w.show()
            w.restore()
        except Exception:
            pass
        try:
            hwnd = _find_hwnd(own=True)
            if hwnd:
                ctypes.windll.user32.ShowWindow(ctypes.c_void_p(hwnd), 9)  # SW_RESTORE
                ctypes.windll.user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
        except Exception:
            pass

    def quit_app(self) -> None:
        """Really close spyhop (window + tray). Background protection keeps running."""
        self._quitting = True
        self._frame.save_geometry()
        if self._tray:
            self._tray.stop()
        for w in list(webview.windows):
            try:
                w.destroy()
            except Exception:
                pass

    def _on_closing(self) -> bool:
        """Alt+F4 / taskbar close: hide to tray instead (returning False cancels the close)."""
        if self._quitting:
            return True
        return not self.hide_to_tray()

    # ---- app settings (tray, notifications, start with Windows) ----
    def get_app_settings(self) -> dict:
        from spyhop_tray import autostart_enabled, load_settings
        data = load_settings()
        data["start_with_windows"] = autostart_enabled()
        data["tray_available"] = bool(self._tray and self._tray.alive)
        data["ui_lang"] = ui_lang()
        return data

    def _chat_moves_state(self) -> list:
        """Chats spyhop moved to a new chat in the last 30 min (OpenCode limits each chat): for the tray notice."""
        try:
            import chat_handoff
            return chat_handoff.recent_moves()
        except Exception:
            return []

    def set_app_setting(self, key: str, value) -> dict:
        from spyhop_tray import save_setting, set_autostart
        try:
            if key == "start_with_windows":
                ok = set_autostart(bool(value))
                return {"ok": ok, "message": (L("spyhop will start with Windows (in the tray).",
                                                "spyhop se abrirá con Windows (en la bandeja).") if value
                                              else L("spyhop won't start with Windows.",
                                                     "spyhop ya no se abrirá con Windows.")) if ok
                        else L("Couldn't change the Windows startup setting.",
                               "No se pudo cambiar el inicio con Windows.")}
            if key == "language":
                if value not in LANGUAGES:
                    raise KeyError(key)
                save_setting(key, value)
                self._state_cache = None  # the next poll builds every text in the new language
                return {"ok": True, "language": value, "ui_lang": ui_lang(),
                        "message": L("Language changed.", "Idioma cambiado.")}
            save_setting(key, value)
            if key == "hide_limit_banner":
                return self._sync_limit_banner()
            if key == "opencode_extras":
                return self._sync_extras()
            return {"ok": True, "message": L("Saved.", "Guardado.")}
        except KeyError:
            return {"ok": False, "message": L(f"Unknown setting: {key}", f"Ajuste desconocido: {key}")}

    def _sync_extras(self) -> dict:
        """Add or take out the extras script in OpenCode Desktop now if it's closed (else the keeper does it later)."""
        try:
            import desktop_brand
            st = desktop_brand.status()
            if not st.get("installed"):
                return {"ok": True, "message": L("Saved. OpenCode Desktop isn't installed, so there's nothing to change.",
                                                 "Guardado. OpenCode Desktop no está instalado, así que no hay nada que cambiar.")}
            if st.get("running"):
                return {"ok": True, "message": L("Saved. Close OpenCode Desktop and spyhop will change it within "
                                                 "a couple of minutes.",
                                                 "Guardado. Cierra OpenCode Desktop y spyhop lo cambiará en un par "
                                                 "de minutos.")}
            desktop_brand.sync()
            return {"ok": True, "message": L("Saved. It applies the next time OpenCode Desktop opens.",
                                             "Guardado. Se aplica la próxima vez que abras OpenCode Desktop.")}
        except Exception:
            return {"ok": True, "message": L("Saved. spyhop will update OpenCode in the background.",
                                             "Guardado. spyhop actualizará OpenCode en segundo plano.")}

    def _voice_call(self, path: str, method: str = "GET") -> dict:
        try:
            import opencode_extras
            return opencode_extras.call(path, method)
        except Exception:
            return {"ok": False, "error": "no_keeper"}

    def voice_status(self) -> dict:
        return self._voice_call("/voice/status")

    def voice_install(self) -> dict:
        return self._voice_call("/voice/install", "POST")

    def voice_remove(self) -> dict:
        return self._voice_call("/voice/remove", "POST")

    def _sync_limit_banner(self) -> dict:
        """Hide or bring back OpenCode Desktop's free-limit card now, not in the keeper's next pass."""
        try:
            import desktop_brand
            st = desktop_brand.status()
            if not st.get("installed"):
                return {"ok": True, "message": L("Saved. OpenCode Desktop isn't installed, so there's nothing to change.",
                                                 "Guardado. OpenCode Desktop no está instalado, así que no hay nada que cambiar.")}
            if not st.get("banner_supported"):
                return {"ok": True, "message": L("Saved. This OpenCode version doesn't show that card.",
                                                 "Guardado. Esta versión de OpenCode no muestra ese aviso.")}
            if st.get("running"):
                return {"ok": True, "message": L("Saved. Close OpenCode Desktop and spyhop will change it within "
                                                 "a couple of minutes.",
                                                 "Guardado. Cierra OpenCode Desktop y spyhop lo cambiará en un par "
                                                 "de minutos.")}
            desktop_brand.sync()
            return {"ok": True, "message": L("Saved. It applies the next time OpenCode Desktop opens.",
                                             "Guardado. Se aplica la próxima vez que abras OpenCode Desktop.")}
        except Exception:
            return {"ok": True, "message": L("Saved. spyhop will update OpenCode in the background.",
                                             "Guardado. spyhop actualizará OpenCode en segundo plano.")}

    def _watch_open_requests(self) -> None:
        """spyhop.exe started again while this one runs in the background: treat it as 'window opened'."""
        flag = DEST_DIR / "run" / "open_request"

        def loop() -> None:
            try:
                seen = flag.stat().st_mtime if flag.is_file() else 0.0
            except OSError:
                seen = 0.0
            while not self._quitting:
                time.sleep(2.0)   # 1 s was ~8% of this process' busy time for a flag that rarely appears
                try:
                    m = flag.stat().st_mtime if flag.is_file() else 0.0
                except OSError:
                    continue
                if m > seen:
                    seen = m
                    self.show_window()

        threading.Thread(target=loop, daemon=True, name="spyhop-open-requests").start()

    def open_link(self, url: str) -> dict:
        """Open an https link from the window (the app is the only trusted caller, but keep it strict)."""
        url = str(url or "")
        if not url.startswith("https://") or len(url) > 300 or any(c in url for c in " \"'<>\\`"):
            return {"ok": False, "message": L("That link isn't allowed.", "Ese enlace no está permitido.")}
        webbrowser.open(url)
        return {"ok": True}

    def test_notification(self, kind: str = "info") -> dict:
        if not (self._tray and self._tray.alive):
            return {"ok": False, "message": L("The tray icon isn't running.", "El icono de la bandeja no está funcionando.")}
        samples = {
            "problem": (L("OpenCode can't connect right now", "OpenCode no puede conectarse ahora"),
                        L("The local proxy isn't running.", "El proxy local no está funcionando."), L("Fix", "Arreglar")),
            "hop": (L("Limit hit: switched to a new IP", "Límite alcanzado: IP nueva"),
                    L("OpenCode can keep going. spyhop sent 'continue' for you.",
                      "OpenCode puede seguir. spyhop ha enviado 'continue' por ti."), ""),
            "info": (L("This is a test notification", "Esto es una notificación de prueba"),
                     L("Notifications are working.", "Las notificaciones funcionan."), ""),
        }
        title, body, label = samples.get(kind, samples["info"])
        self._tray.notify(kind, title, body, action_label=label, action="open", force=True)
        return {"ok": True, "message": L("Notification sent.", "Notificación enviada.")}

    def win_begin(self, kind: str) -> dict:
        return self._frame.begin(str(kind))

    def win_step(self) -> None:
        self._frame.step()

    def win_end(self) -> dict:
        return self._frame.end()

    def _startup_sync(self) -> None:
        """Make sure the background workers run the code shipped with this build and are alive.

        The keeper (not this window) owns the :41987 proxy, so closing the window never breaks
        OpenCode. Workers running stale code (e.g. the old 'sys' proxy bug) are restarted once.
        """
        installed = (SCRIPTS_DIR / "warp_keeper.py").is_file()
        if installed:
            self._repair_sign_in_tasks()
            try:
                fp = _bundle_fingerprint()
                old = _STAMP_FILE.read_text(encoding="utf-8").strip() if _STAMP_FILE.is_file() else ""
                if fp != old:
                    _deploy_scripts_and_shims()
                    restarted = []
                    for name in _WORKERS:
                        if _worker_procs(name):
                            _stop_worker_processes(name)
                            ok, _ = _start_worker(name)
                            if ok:
                                restarted.append(name)
                    _STAMP_FILE.write_text(fp, encoding="utf-8")
                    if restarted:
                        names = ", ".join(restarted)
                        self._startup_note = lambda: L(
                            f"Updated background service ({names}) to this version.",
                            f"Servicio en segundo plano ({names}) actualizado a esta versión.")
            except Exception:
                pass
            for name in _WORKERS:
                if not _disabled_flag(name).is_file() and not _is_mutex_held(_WORKERS[name][2]):
                    try:
                        _start_worker(name)
                    except Exception:
                        pass
        from spyhop_common import is_spyhop_off
        if not is_spyhop_off():
            self._ensure_proxy_active(wait=8.0)
            threading.Thread(target=_ocsvc_watchdog, args=("startup",), daemon=True).start()

    def _watch_workers_loop(self) -> None:
        """Every 30 s: if a background worker died while the window was closed, start it again.

        Without this the guard can be gone for hours and the window still says PROTECTED, because the
        status only ever checked "is the mutex held" and never "did it come back".
        """
        last_try: dict[str, float] = {}
        while not self._quitting:
            time.sleep(30.0)
            try:
                from spyhop_common import is_spyhop_off
                if is_spyhop_off():
                    continue
                for name in _WORKERS:
                    if _disabled_flag(name).is_file() or _is_mutex_held(_WORKERS[name][2]):
                        continue
                    if time.monotonic() - last_try.get(name, 0.0) < 120.0:
                        continue  # one attempt per two minutes, never a spawn loop
                    last_try[name] = time.monotonic()
                    ok, how = _start_worker(name)
                    append_log(DEST_DIR / "logs" / "workers.log",
                               f"watchdog: {name} was down, {how}" + ("" if ok else " — not back yet"))
                if not is_spyhop_off():
                    _ocsvc_watchdog("watch")
            except Exception as exc:
                append_log(DEST_DIR / "logs" / "workers.log", f"watchdog: {exc}")

    def _repair_sign_in_tasks(self) -> None:
        """Point the sign-in tasks at this exe when they run another program (see _task_is_current). Only the exe
        does it: running from source must not rewrite the tasks of the installed app."""
        if not getattr(sys, "frozen", False):
            return
        try:
            stale = [name for name in _WORKERS if _task_is_current(name) is False]
            if not stale:
                return
            result = self.toggle_autostart(True)
            append_log(DEST_DIR / "logs" / "workers.log",
                       f"sign-in tasks of {', '.join(stale)} ran another program; set up again for {sys.executable}"
                       + ("" if result.get("ok") else f" (failed: {result.get('message')})"))
        except Exception as exc:
            append_log(DEST_DIR / "logs" / "workers.log", f"couldn't check the sign-in tasks: {exc}")

    def _ensure_proxy_active(self, wait: float = 4.0) -> bool:
        """Last-resort fallback: host the :41987 proxy in this window only if no keeper serves it."""
        deadline = time.time() + wait
        while time.time() < deadline:
            if _port_open(SERVICE_PROXY_PORT):
                return True
            time.sleep(0.4)
        if _port_open(SERVICE_PROXY_PORT):
            return True
        try:
            from zen_proxy import start_proxy_server
            self._fallback_proxy = start_proxy_server(SERVICE_PROXY_PORT)[0]
            return True
        except Exception:
            return _port_open(SERVICE_PROXY_PORT)

    def _auto_heal_warp_startup(self) -> None:
        def _check_and_heal() -> None:
            time.sleep(3.0)
            log_path = DEST_DIR / "logs" / "warp_startup.log"
            try:
                from spyhop_common import is_spyhop_off
                if is_spyhop_off():
                    return
                try:
                    from proxy_chain import get_egress_config
                    mode = str(get_egress_config().get("mode", "warp")).lower()
                except Exception:
                    mode = "warp"
                if mode not in ("warp", "clean"):
                    return
                wb = find_warp_cli()
                if not wb:
                    return
                scope = current_warp_scope()
                connected, _mode, raw = warp_status(wb)
                raw_lower = (raw or "").lower()
                # Startup checks: disconnected, or "Connected" in isolated scope without its local proxy
                # (port 40000) answering, or a handshake MITM/crypto failure seen in the status text.
                if connected and (scope != "isolated" or warp_proxy_ready(1.0)) \
                        and "mitm" not in raw_lower and "cf_happy_eyeballs" not in raw_lower:
                    return
                force = ("mitm" in raw_lower) or ("cf_happy_eyeballs" in raw_lower)
                ok, detail = ensure_warp_connection(wb, scope, timeout=30.0, force_repair=force)
                append_log(log_path,
                           f"auto-heal: {'ok' if ok else 'failed'} ({scope}/{mode}) — {detail}")
                if ok:
                    self._refresh_egress_async(force=True)
            except Exception as exc:
                try:
                    append_log(log_path, f"auto-heal error: {exc}")
                except Exception:
                    pass

        threading.Thread(target=_check_and_heal, daemon=True).start()

    def _refresh_pool_async(self) -> None:
        def _run() -> None:
            pool = fetch_opencode_aaaa_pool()
            if pool:
                self._edge_pool = pool

        threading.Thread(target=_run, daemon=True).start()

    def _refresh_egress_async(self, force: bool = False) -> None:
        with self._egress_lock:
            if self._egress_checking:
                return
            if not force and (time.time() - self._last_egress_ts) < 25.0:
                return
            self._egress_checking = True

        def _run() -> None:
            try:
                v6 = get_egress_v6(timeout=6.0)
                with self._egress_lock:
                    self._egress_v6 = v6
                    self._egress_failed = not v6
                    self._last_egress_ts = time.time()
            finally:
                with self._egress_lock:
                    self._egress_checking = False

        threading.Thread(target=_run, daemon=True).start()

    def _refresh_probe_async(self, force: bool = False) -> None:
        """Ask opencode.ai through the local proxy whether traffic really gets in and out."""
        with self._probe_lock:
            if self._probe_checking:
                return
            # After a failure retry sooner (30 s), but don't hammer while the tunnel is fine (120 s).
            limit = 30.0 if self._probe.get("ok") is False else PROBE_EVERY
            if not force and (time.time() - self._probe_ts) < limit:
                return
            self._probe_checking = True

        def _run() -> None:
            from proxy_chain import get_egress_config

            started = time.time()
            mode = get_egress_config().get("mode", "warp")
            code = "unknown"
            try:
                # On startup the keeper may still be binding the port: give it a few seconds.
                for _ in range(24):
                    if _port_open(SERVICE_PROXY_PORT):
                        break
                    time.sleep(0.25)
                proxy = f"http://127.0.0.1:{SERVICE_PROXY_PORT}"
                if not _port_open(SERVICE_PROXY_PORT):
                    code = "proxy_down"
                else:
                    reached, stage = _probe_http(PROBE_URL, proxy)
                    if reached:
                        code = "ok"
                    elif stage in ("custom_auth", "custom_down", "vpn_down"):
                        code = stage
                    else:
                        direct_ok, _ = _probe_http(PROBE_DIRECT_URL, None, timeout=5.0)
                        code = stage if direct_ok else "offline"
            except Exception:
                code = "upstream"
            finally:
                with self._probe_lock:
                    self._probe = {
                        "ok": code == "ok",
                        "code": code,
                        "ms": int((time.time() - started) * 1000),
                        "ts": int(time.time()),
                        "mode": mode,
                    }
                    self._probe_ts = time.time()
                    self._probe_checking = False

        threading.Thread(target=_run, daemon=True).start()

    def get_state(self, force_egress: bool = False, fresh: bool = False) -> dict:
        state = self._compute_state(force_egress, fresh)
        self._state_cache = (time.time(), state)
        return state

    def _warp_status_cached(self, warp_bin: str, fresh: bool = False) -> tuple[bool, str, str]:
        """warp_status() behind a 10 s cache: a poll, not a button press, may reuse the last answer.

        A UI action passes fresh=True so the screen shows what the action just did. Rotation changes
        the public address, never the WARP connection state, so a 10 s old answer can't mislead.
        """
        now = time.monotonic()
        cache = self._warp_cache
        if not fresh and cache and cache[1] == warp_bin and now - cache[0] < 10.0:
            return cache[2]
        result = warp_status(warp_bin)
        self._warp_cache = (now, warp_bin, result)
        return result

    def get_state_cached(self, max_age: float = 10.0) -> dict:
        """Recent state without hammering warp-cli (used by the tray watcher while the UI also polls)."""
        cached = self._state_cache
        if cached and time.time() - cached[0] <= max_age:
            return cached[1]
        with self._state_lock:
            cached = self._state_cache
            if cached and time.time() - cached[0] <= max_age:
                return cached[1]
            return self.get_state()

    def get_token_stats(self) -> dict:
        """Token usage totals from OpenCode's database, cached for a minute.

        The UI asks for this on load and every ~45 s. It stays out of get_state() on purpose: the
        3-second status poll must never touch SQLite.
        """
        with self._token_lock:
            cached = self._token_cache
            if cached and time.time() - cached[0] < TOKEN_STATS_CACHE_SECONDS:
                return cached[1]
        stats = _read_token_stats()
        with self._token_lock:
            self._token_cache = (time.time(), stats)
        return stats

    def fix_everything(self) -> dict:
        """Run every one-click fix the health check suggests, most serious first; plain summary back."""
        order = ["install", "connect_opencode", "start_keeper", "restart_workers", "connect_warp", "start_torch",
                 "start_guard", "fix_port"]
        order[order.index("start_torch")] = "start_tor"
        done: list[str] = []
        failed: list[str] = []
        manual: list[str] = []
        tried: set[str] = set()
        # Fresh PC: fetch missing pinned tools first so the fixes below have something to work with.
        _ensure_dependencies(include_webview2=False)
        for _round in range(2):
            health = self.get_state().get("health") or {}
            issues = sorted(health.get("issues", []), key=lambda i: 0 if i.get("level") == "bad" else 1)
            todo = [i for i in issues if i.get("fix") and i["fix"] not in tried]
            if not todo:
                break
            for issue in sorted(todo, key=lambda i: order.index(i["fix"]) if i["fix"] in order else 99):
                fix = issue["fix"]
                tried.add(fix)
                if fix in ("restart_opencode", "open_vpn", "wg_manage"):
                    continue  # it would cut off a chat that's answering: only from its own button
                if fix == "install_warp":
                    if find_warp_cli():
                        continue
                    manual.append(L(
                        "Cloudflare WARP still couldn't be installed automatically. Install it from "
                        "https://1.1.1.1/ and press Fix everything again.",
                        "Cloudflare WARP sigue sin poder instalarse automáticamente. Instálalo desde "
                        "https://1.1.1.1/ y vuelve a pulsar Arreglarlo todo."))
                    continue
                try:
                    res = self.fix_issue(fix)
                except Exception as exc:
                    res = {"ok": False, "message": str(exc)}
                (done if res.get("ok") else failed).append(issue.get("title", fix))
        final = self.get_state().get("health") or {}
        left = [i.get("title", "") for i in final.get("issues", []) if i.get("level") == "bad"]
        if not left and not manual:
            msg = (L("Everything is working.", "Todo funciona.") if not done
                   else L(f"Fixed: {', '.join(done)}. Everything is working.",
                          f"Arreglado: {', '.join(done)}. Todo funciona."))
            return {"ok": True, "message": msg, "fixed": done, "remaining": []}
        parts = []
        if done:
            parts.append(L(f"Fixed: {', '.join(done)}.", f"Arreglado: {', '.join(done)}."))
        if left:
            parts.append(L(f"Still not working: {', '.join(left)}.", f"Sigue sin funcionar: {', '.join(left)}."))
        parts += manual
        return {"ok": False, "message": " ".join(parts), "fixed": done, "remaining": left + manual}

    def _compute_state(self, force_egress: bool = False, fresh: bool = False) -> dict:
        if fresh:
            _memo_clear()  # a button was pressed: read everything again, never show a cached answer
        warp_bin = _memo("warp:bin", 60.0, find_warp_cli)
        connected, mode, status_text = self._warp_status_cached(warp_bin, fresh) if warp_bin else (False, "", "Not Installed")
        local_v6 = _memo("warp:local_v6", 30.0, lambda: get_warp_local_v6() or "")

        scope = current_warp_scope()

        if scope == "isolated":
            if connected and not self._egress_v6:
                # after a failed check, retry every ~25 s instead of on every poll (it looked stuck on "checking")
                self._refresh_egress_async(force=not self._egress_failed)
            elif not connected:
                with self._egress_lock:
                    self._egress_v6 = ""
            elif force_egress:
                self._refresh_egress_async(force=True)
        else:
            if local_v6 != self._last_local_v6:
                self._last_local_v6 = local_v6
                if local_v6:
                    self._refresh_egress_async(force=True)
                else:
                    with self._egress_lock:
                        self._egress_v6 = ""
            elif force_egress:
                self._refresh_egress_async(force=True)

        with self._egress_lock:
            egress_v6 = self._egress_v6
            checking_egress = self._egress_checking

        guard_state = {"blacklist": [], "hops": 0, "last_hop": 0, "current": ""}
        if GUARD_STATE_FILE.is_file():
            try:
                guard_state.update(json.loads(GUARD_STATE_FILE.read_text(encoding="utf-8")))
            except Exception:
                pass
        exits_state = {}
        exits_state_file = DEST_DIR / "exits" / "state.json"
        if exits_state_file.is_file():
            try:
                exits_state = json.loads(exits_state_file.read_text(encoding="utf-8"))
            except Exception:
                exits_state = {}
        last_hop = effective_last_hop(guard_state, exits_state)

        blacklist = [x for x in guard_state.get("blacklist", []) if x]
        pinned_edge = ""
        last_edge_file = LANE_DIR / "last_edge.txt"
        if last_edge_file.is_file():
            pinned_edge = last_edge_file.read_text(encoding="utf-8").strip()

        edge_override = "auto"
        override_file = LANE_DIR / "edge_override.txt"
        if override_file.is_file():
            val = override_file.read_text(encoding="utf-8").strip()
            if val:
                edge_override = val

        cli_path = _memo("opencode:cli", 60.0, find_opencode_cli) or ""
        desktop_path = _memo("opencode:desktop", 60.0, find_opencode_desktop) or ""
        log_size = OPENCODE_LOG_FILE.stat().st_size if OPENCODE_LOG_FILE.is_file() else 0

        egress_state = self._get_egress_state()
        keeper_running = _is_mutex_held(MUTEX_KEEPER)
        guard_running = _is_mutex_held(MUTEX_GUARD)
        proxy_listening = _port_open(SERVICE_PROXY_PORT)
        path_wired = _user_path_has_bin()
        recent_errors = [_error_for_connection(error, egress_state)
                         for error in _memo(f"errors:{ui_lang()}", 10.0, _recent_opencode_errors)]
        from spyhop_common import is_spyhop_off
        switched_off = is_spyhop_off()
        try:
            ocsvc = _memo(f"ocsvc:{'off' if switched_off else 'on'}", 4.0,
                          lambda: opencode_service.snapshot(enable=not switched_off, proxy_port=SERVICE_PROXY_PORT,
                                                            desktop_path=desktop_path or None))
        except Exception as exc:
            ocsvc = {"enabled": not switched_off, "proxy_port": SERVICE_PROXY_PORT,
                     "proxy_url": f"http://127.0.0.1:{SERVICE_PROXY_PORT}", "proxy_listening": proxy_listening,
                     "wired": False, "config_wired": False, "service_wired": False, "needs_repair": True,
                     "config": {"status": "unreadable", "error": str(exc)}, "registration": {}, "service": {},
                     "cli": {}, "desktop": {"installed": bool(desktop_path), "path": desktop_path},
                     "issues": [], "error": str(exc)}
        svc_wired = bool(ocsvc.get("config_wired")) if not switched_off else False
        svc_live_wired = bool(ocsvc.get("wired")) if not switched_off else False
        if not cli_path:
            cli_path = str((ocsvc.get("cli") or {}).get("path") or "")
        if not desktop_path:
            desktop_path = str((ocsvc.get("desktop") or {}).get("path") or "")
        rotating = egress_state.get("mode") in ("warp", "clean", "tor") and is_keeper_paused()
        if not rotating and not switched_off:
            self._refresh_probe_async(force=force_egress)
        with self._probe_lock:
            probe = dict(self._probe)
            probe["checking"] = self._probe_checking
        if probe.get("mode") and probe["mode"] != egress_state.get("mode"):
            probe = {"ok": None, "checking": True}
        health = self._build_health(
            warp_installed=bool(warp_bin),
            warp_connected=connected,
            rotating=rotating,
            egress=egress_state,
            keeper_running=keeper_running,
            guard_running=guard_running,
            proxy_listening=proxy_listening,
            svc_wired=svc_wired,
            svc_live_wired=svc_live_wired,
            ocsvc=ocsvc,
            installed=(SCRIPTS_DIR / "warp_keeper.py").is_file(),
            recent_errors=recent_errors,
            custom_reconnect=guard_state.get("custom_reconnect"),
            last_hop=int(last_hop),
            probe=probe,
            guard_backoff=int(guard_state.get("backoff_until", 0) or 0),
            guard_failed=int(guard_state.get("failed_hops", 0) or 0),
            guard_last_ok=float(guard_state.get("last_ok_hop", 0) or 0),
            guard_hops_max=int(guard_state.get("hops_max", 0) or 0),
            keeper_heartbeat=_heartbeat_age(KEEPER_LOG_FILE.parent / "heartbeat.txt"),
            guard_heartbeat=_heartbeat_age(GUARD_LOG_FILE.parent / "heartbeat.txt"),
            desktop_installed=bool(desktop_path),
            cli_installed=bool(cli_path),
            path_wired=path_wired,
            brand_pending=self._brand_pending_cached(),
        ) if not switched_off else {
            # Turned off on purpose: nothing is broken, so no problems and no "needs attention".
            "status": "off",
            "title": L("spyhop is off", "spyhop está apagado"),
            "sub": L("OpenCode uses your normal connection, with your own IP: no IP changes and no automatic "
                     "'continue'. Turn it on with the switch at the top.",
                     "OpenCode usa tu conexión normal, con tu propia IP: sin cambios de IP ni 'continue' "
                     "automático. Enciéndelo con el interruptor de arriba."),
            "issues": [],
        }

        return {
            "version": VERSION,
            "off": switched_off,
            "health": health,
            "recent_errors": recent_errors,
            "probe": probe,
            "opencode_service": ocsvc,
            "warp": {
                "installed": bool(warp_bin),
                "bin": warp_bin or "",
                "connected": connected,
                "mode": mode or "unknown",
                "status_text": status_text or ("Connected" if connected else "Disconnected"),
                "adapter_v6": local_v6,
                "egress_v6": egress_v6,
                "egress_prefix": normalize_v6_64(egress_v6) if egress_v6 else "",
                "is_cf": is_cloudflare_v6(egress_v6) if egress_v6 else False,
                "checking_egress": checking_egress,
                "egress_failed": bool(self._egress_failed and not checking_egress),
                "rotating": rotating,
            },
            "services": {
                "keeper_running": keeper_running,
                "guard_running": guard_running,
                "keeper_task": _memo("task:" + TASK_KEEPER, 120.0, lambda: _task_exists(TASK_KEEPER)),
                "guard_task": _memo("task:" + TASK_GUARD, 120.0, lambda: _task_exists(TASK_GUARD)),
                "keeper_heartbeat": _heartbeat_age(KEEPER_LOG_FILE.parent / "heartbeat.txt"),
                "guard_heartbeat": _heartbeat_age(GUARD_LOG_FILE.parent / "heartbeat.txt"),
                "proxy_listening": proxy_listening,
                "proxy_port": SERVICE_PROXY_PORT,
                "firewall_installed": _memo("firewall", 120.0, is_killswitch_installed),
                "is_admin": is_admin(),
                "auto_resume": self._is_auto_resume_active(),
                "chat_moves": self._chat_moves_state(),
            },
            "lane": {
                "pinned_edge": pinned_edge,
                "edge_override": edge_override,
                "edge_pool": self._edge_pool,
                "strict_mode": (LANE_DIR / "strict_proxy.flag").is_file(),
                "cli_path": cli_path,
                "desktop_path": desktop_path,
                "path_wired": path_wired,
                "desktop_service_wired": svc_wired,
                "desktop_service_verified": svc_live_wired,
                "scripts_installed": (SCRIPTS_DIR / "warp_keeper.py").is_file(),
            },
            "stats": {
                # addresses that really worked (older guards: every address tried)
                "hops": int(guard_state.get("good_hops", guard_state.get("hops", 0)) or 0),
                "blacklist_count": len(blacklist),
                "blacklist": list(reversed(blacklist)),
                "used_ips": _used_ips_summary(guard_state),
                "last_hop": int(last_hop),
                "db": _memo("db", 60.0, _read_db_stats),
                "log_size_bytes": log_size,
            },
            "logs": {
                "guard": _tail_lines(GUARD_LOG_FILE, 75),
                "keeper": _tail_lines(KEEPER_LOG_FILE, 75),
                "opencode": _tail_lines(OPENCODE_LOG_FILE, 55),
                "history": _rotation_history_lines(),
            },
            "egress": egress_state,
        }

    def _build_health(
        self,
        *,
        warp_installed: bool,
        warp_connected: bool,
        rotating: bool,
        egress: dict,
        keeper_running: bool,
        guard_running: bool,
        proxy_listening: bool,
        svc_wired: bool,
        svc_live_wired: bool | None = None,
        ocsvc: dict | None = None,
        installed: bool,
        recent_errors: list[dict],
        custom_reconnect: dict | None = None,
        last_hop: int = 0,
        probe: dict | None = None,
        guard_backoff: int = 0,
        guard_failed: int = 0,
        guard_last_ok: float = 0.0,
        guard_hops_max: int = 0,
        keeper_heartbeat: float | None = None,
        guard_heartbeat: float | None = None,
        desktop_installed: bool = False,
        cli_installed: bool = False,
        path_wired: bool = False,
        brand_pending: bool = False,
    ) -> dict:
        """Summarise the live state as a short list of plain-language problems with one-click fixes."""
        issues: list[dict] = []

        def add(level: str, title: str, detail: str, fix: str | None = None, fix_label: str = "") -> None:
            issues.append({"level": level, "title": title, "detail": detail, "fix": fix,
                           "fix_label": fix_label or L("Fix it", "Arreglar")})

        mode = egress.get("mode", "warp")
        # While the free limit is being fixed, spyhop Guard disconnects WARP on purpose for every new IP, and
        # a repair can take a minute or two. Showing "WARP is disconnected" with a Connect button then is
        # wrong (and pressing it fights the guard), so only report it if it lasts longer than that.
        now0 = time.time()
        if warp_connected or rotating:
            self._warp_down_since = 0.0
        elif not getattr(self, "_warp_down_since", 0.0):
            self._warp_down_since = now0
        warp_down_for = now0 - self._warp_down_since if getattr(self, "_warp_down_since", 0.0) else 0.0
        hunting_now = str((getattr(self, "_incident", None) or {}).get("phase", "none")) in ("fixing", "checking")
        warp_blip = hunting_now and warp_down_for < 150
        if not installed:
            add("warn", L("Setup isn't finished", "La instalación no está terminada"),
                L("The background service isn't installed yet, so OpenCode isn't protected or auto-rotated.",
                  "El servicio en segundo plano aún no está instalado, así que OpenCode no está protegido ni cambia "
                  "de IP solo."),
                "install", L("Install", "Instalar"))
        if installed and not desktop_installed and not cli_installed:
            add("warn", L("OpenCode isn't installed on this PC", "OpenCode no está instalado en este PC"),
                L("spyhop works with OpenCode: install the free app first, then press Install / Repair here.",
                  "spyhop trabaja con OpenCode: instala primero la app gratuita y luego pulsa Instalar / Reparar aquí."),
                "install_opencode", L("Download OpenCode", "Descargar OpenCode"))
        oc_issues = set((ocsvc or {}).get("issues") or [])
        oc_service = (ocsvc or {}).get("service") or {}
        cfg_broken = bool(oc_issues & {"config_bad_json", "config_invalid", "config_unreadable"})
        svc_enabled = True if ocsvc is None else bool(ocsvc.get("enabled", True))
        if svc_live_wired is None:
            svc_live_wired = bool(svc_wired)
        if installed and (desktop_installed or cli_installed):
            if "opencode_v1" in oc_issues:
                add("bad", L("OpenCode needs an update", "OpenCode necesita una actualización"),
                    L("This PC has OpenCode 1.x, which no longer works with free models. Install the current "
                      "OpenCode (v2) from opencode.ai/download, then press Install / Repair.",
                      "Este PC tiene OpenCode 1.x, que ya no funciona con los modelos gratis. Instala la versión "
                      "actual de OpenCode (v2) desde opencode.ai/download y pulsa Instalar / Reparar."),
                    "install_opencode", L("Download OpenCode", "Descargar OpenCode"))
            if cfg_broken:
                add("bad", L("OpenCode's service settings are damaged", "Los ajustes del servicio de OpenCode están dañados"),
                    L("OpenCode's service.json can't be read by OpenCode, so its background service and CLI fail. "
                      "Press Repair: spyhop keeps a backup and writes a clean file, then restarts the service.",
                      "OpenCode no puede leer su service.json, así que su servicio de fondo y su CLI fallan. "
                      "Pulsa Reparar: spyhop guarda una copia y escribe un archivo limpio, luego reinicia el servicio."),
                    "connect_opencode", L("Repair", "Reparar"))
            elif svc_enabled and ocsvc is not None and not svc_wired:
                add("warn", L("OpenCode isn't using spyhop", "OpenCode no está usando spyhop"),
                    L("OpenCode is installed but it's connecting directly, so it will hit the free limit and nothing "
                      "will rotate. Press Connect, then reopen OpenCode.",
                      "OpenCode está instalado pero se conecta directamente, así que llegará al límite gratis y no "
                      "cambiará de IP. Pulsa Conectar y vuelve a abrir OpenCode."),
                    "connect_opencode", L("Connect", "Conectar"))
            elif svc_enabled and ocsvc is not None and svc_wired and not svc_live_wired:
                running = bool(oc_service.get("running"))
                if running and "service_env_unreadable" in oc_issues:
                    add("warn", L("Couldn't verify OpenCode's background service",
                                  "No se pudo verificar el servicio de fondo de OpenCode"),
                        L("spyhop couldn't read the environment of OpenCode's running service, so it can't prove it "
                          "uses the protected connection. Press Restart service to restart it cleanly.",
                          "spyhop no pudo leer el entorno del servicio de OpenCode en marcha, así que no puede "
                          "confirmar que use la conexión protegida. Pulsa Reiniciar servicio para reiniciarlo."),
                        "fix_port", L("Restart service", "Reiniciar servicio"))
                elif running and "service_unhealthy" in oc_issues:
                    add("bad", L("OpenCode's background service is broken", "El servicio de fondo de OpenCode está roto"),
                        L("OpenCode's background service is running but not answering properly, so chats and the CLI "
                          "can't use it. Press Restart service.",
                          "El servicio de fondo de OpenCode está en marcha pero no responde bien, así que los chats y "
                          "la CLI no pueden usarlo. Pulsa Reiniciar servicio."),
                        "fix_port", L("Restart service", "Reiniciar servicio"))
                else:
                    add("bad", L("OpenCode's background service isn't using spyhop",
                                 "El servicio de fondo de OpenCode no usa spyhop"),
                        L("OpenCode is running a background service that connects directly (it ignores spyhop), so "
                          "chats still hit the free limit and changing IP won't help. Press Restart service to restart "
                          "it through spyhop.",
                          "OpenCode tiene un servicio de fondo que se conecta directamente (ignora spyhop), así que los "
                          "chats siguen llegando al límite gratis y cambiar de IP no ayuda. Pulsa Reiniciar servicio "
                          "para reiniciarlo a través de spyhop."),
                        "fix_port", L("Restart service", "Reiniciar servicio"))
        if brand_pending:
            # spyhop can only change OpenCode Desktop's files while it's closed. Someone who never closes it
            # never gets the hidden limit card or the extras, and nothing said why.
            add("warn", L("Close OpenCode once to finish", "Cierra OpenCode una vez para terminar"),
                L("spyhop can only add its changes to OpenCode (the extras, hiding the limit card) while OpenCode "
                  "is closed. Press the button: it closes OpenCode, finishes and opens it again. Your chats are "
                  "kept; if one is answering right now, wait until it's done.",
                  "spyhop solo puede poner sus cambios en OpenCode (los extras, quitar el aviso del límite) con "
                  "OpenCode cerrado. Pulsa el botón: lo cierra, termina y lo vuelve a abrir. Tus chats se "
                  "conservan; si uno está respondiendo ahora, espera a que acabe."),
                "restart_opencode", L("Close and reopen", "Cerrar y volver a abrir"))
        if (svc_wired or path_wired) and not proxy_listening:
            add("bad", L("OpenCode can't connect right now", "OpenCode no puede conectarse ahora"),
                L("OpenCode is set to go through the local proxy (port 41987), but it isn't running. "
                  "Messages fail with ECONNREFUSED until it's back.",
                  "OpenCode está configurado para pasar por el proxy local (puerto 41987), pero no está funcionando. "
                  "Los mensajes fallan con ECONNREFUSED hasta que vuelva."),
                "start_keeper", L("Start it", "Iniciarlo"))
        elif installed and not keeper_running:
            add("warn", L("Background protection is off", "La protección en segundo plano está desactivada"),
                L("The local proxy service isn't running. This window is covering for it, but OpenCode will lose "
                  "its connection when you close the app.",
                  "El servicio de proxy local no está funcionando. Esta ventana lo está supliendo, pero OpenCode perderá "
                  "la conexión cuando cierres la app."),
                "start_keeper", L("Turn on", "Activar"))
        if keeper_running and keeper_heartbeat is not None and keeper_heartbeat > HEARTBEAT_STALE:
            add("bad", L("Background protection stopped responding", "La protección en segundo plano no responde"),
                L(f"The local proxy service hasn't checked in for {int(keeper_heartbeat // 60)} minutes, "
                  "so OpenCode may lose its connection. Press Restart.",
                  f"El servicio de proxy local lleva {int(keeper_heartbeat // 60)} minutos sin dar señales, "
                  "así que OpenCode puede perder la conexión. Pulsa Reiniciar."),
                "restart_workers", L("Restart", "Reiniciar"))
        if mode != "vpn" and guard_running and guard_heartbeat is not None and guard_heartbeat > HEARTBEAT_STALE:
            add("warn", L("Auto-rotation stopped responding", "El cambio automático de IP no responde"),
                L(f"spyhop Guard is still running but hasn't checked in for {int(guard_heartbeat // 60)} minutes, "
                  "so the free limit won't rotate. Press Restart.",
                  f"spyhop Guard sigue en marcha pero lleva {int(guard_heartbeat // 60)} minutos sin dar señales, "
                  "así que no cambiará de IP al llegar al límite gratis. Pulsa Reiniciar."),
                "restart_workers", L("Restart", "Reiniciar"))
        if mode in ("warp", "clean"):
            if not warp_installed:
                add("bad", L("Cloudflare WARP isn't installed", "Cloudflare WARP no está instalado"),
                    L("WARP mode needs the free Cloudflare WARP app (1.1.1.1).",
                      "El modo WARP necesita la app gratuita Cloudflare WARP (1.1.1.1)."),
                    "install_warp", L("Download WARP", "Descargar WARP"))
            elif not warp_connected and not rotating and not warp_blip:
                add("bad", L("WARP is disconnected", "WARP está desconectado"),
                    L("Traffic can't go through Cloudflare right now.",
                      "Ahora mismo el tráfico no puede pasar por Cloudflare."),
                    "connect_warp", L("Connect", "Conectar"))
            elif not rotating and warp_connected:
                try:
                    from spyhop_common import warp_path_leaking
                    leaking = warp_path_leaking()
                except Exception:
                    leaking = False
                if leaking:
                    # WARP's own status says Connected, but a real request went out with the user's IP.
                    add("bad", L("WARP is connected but isn't protecting you", "WARP está conectado pero no te protege"),
                        L("Cloudflare WARP says it's connected, but traffic is leaving with your own IP. spyhop "
                          "is blocking OpenCode so your IP isn't used, and is reconnecting WARP. "
                          "Press Repair to do it now.",
                          "Cloudflare WARP dice que está conectado, pero el tráfico sale con tu propia IP. spyhop "
                          "está bloqueando OpenCode para que no se use tu IP y está reconectando WARP. "
                          "Pulsa Reparar para hacerlo ya."),
                        "repair_warp", L("Repair", "Reparar"))
        elif mode == "vpn":
            vname = egress.get("vpn_name") or "VPN"
            is_wg = egress.get("vpn_id") == "wireguard"
            if not egress.get("vpn_connected") and is_wg:
                add("bad", L("The WireGuard tunnel isn't running", "El túnel WireGuard no está en marcha"),
                    L("OpenCode is set to go through your WireGuard files, but the tunnel isn't up. spyhop holds "
                      "OpenCode back so your own IP isn't used. Press Start, or add a WireGuard file.",
                      "OpenCode está configurado para salir por tus archivos WireGuard, pero el túnel no está en "
                      "marcha. spyhop frena OpenCode para que no se use tu propia IP. Pulsa Iniciar o añade un "
                      "archivo WireGuard."),
                    "wg_start", L("Start", "Iniciar"))
            elif not egress.get("vpn_connected"):
                add("bad", L(f"{vname} isn't connected", f"{vname} no está conectada"),
                    L(f"OpenCode is set to go through {vname}, but it's off. spyhop holds OpenCode back so your "
                      f"own IP isn't used. Connect it in its app.",
                      f"OpenCode está configurado para salir por {vname}, pero está apagada. spyhop frena "
                      f"OpenCode para que no se use tu propia IP. Conéctala en su app."),
                    "open_vpn", L(f"Open {vname}", f"Abrir {vname}"))
        elif mode == "tor" and not egress.get("tor_active"):
            add("bad", L("Tor isn't running", "Tor no está funcionando"),
                L("Tor mode is selected but no Tor proxy is reachable.",
                  "Has elegido el modo Tor, pero no se encuentra ningún proxy de Tor."),
                "start_tor", L("Start Tor", "Iniciar Tor"))
        if mode == "custom" and installed and not guard_running:
            add("warn", L("Automatic proxy reconnect is off", "La reconexión automática del proxy está desactivada"),
                L("Turn it on to reconnect through your proxy when OpenCode reaches its free limit.",
                  "Actívala para reconectar a través de tu proxy cuando OpenCode llegue al límite gratis."),
                "start_guard", L("Turn on", "Activar"))
        elif mode != "vpn" and installed and not guard_running:
            add("warn", L("Auto-rotation is off", "El cambio automático de IP está desactivado"),
                L("spyhop Guard isn't running, so when you hit the free limit you'll have to rotate manually.",
                  "spyhop Guard no está funcionando, así que cuando llegues al límite gratis tendrás que cambiar "
                  "de IP a mano."),
                "start_guard", L("Turn on", "Activar"))

        # A real request through the proxy: the only check that proves traffic gets in and out.
        code = (probe or {}).get("code", "")
        custom_list_broken = mode == "custom" and not egress.get("custom_valid")
        if custom_list_broken:
            add("bad", L("Your proxy list has no proxy in it", "Tu lista de proxies no tiene ningún proxy"),
                L("Paste the full proxy URL in Advanced → My own proxy and press Use these proxies.",
                  "Pega la URL completa en Avanzado → Mi propio proxy y pulsa Usar estos proxies."))
        elif mode == "custom" and proxy_listening and code in ("custom_auth", "custom_down", "upstream", "timeout"):
            if code == "custom_auth":
                add("bad", L("Your proxy rejected the login", "Tu proxy rechazó las credenciales"),
                    L("Copy the full URL from your provider and save it again in My own proxy.",
                      "Copia la URL completa de tu proveedor y guárdala de nuevo en Mi propio proxy."))
            else:
                add("bad", L("Your proxy couldn't connect", "Tu proxy no pudo conectarse"),
                    L("Check the address, protocol and balance with your provider, then reconnect the proxy.",
                      "Revisa la dirección, el tipo y el saldo con tu proveedor y vuelve a conectar el proxy."),
                    "hop", L("Reconnect proxy", "Reconectar proxy"))
        if mode != "vpn" and _opencode_service_failed():
            add("bad", L("OpenCode's background service is stuck", "El servicio de fondo de OpenCode se ha atascado"),
                L("It started while OpenCode had no way out, and it stays broken until it's restarted (OpenCode "
                  "Desktop shows \"Background service failed to start\"). Press Restart, then Restart in OpenCode too.",
                  "Arrancó cuando OpenCode no tenía salida y se queda roto hasta que se reinicia (OpenCode Desktop "
                  "muestra \"Background service failed to start\"). Pulsa Reiniciar y luego Reiniciar también en OpenCode."),
                "restart_oc_service", L("Restart", "Reiniciar"))
        if not custom_list_broken and proxy_listening and (code == "offline" or
                (mode != "custom" and code in ("upstream", "timeout", "vpn_down"))):
            if code == "offline":
                add("bad", L("This PC has no internet", "Este PC no tiene internet"),
                    L("Neither the direct connection nor spyhop could reach the internet. Check Wi-Fi or the "
                      "network cable, then press Refresh.",
                      "Ni la conexión directa ni spyhop han podido llegar a internet. Revisa el wifi o el "
                      "cable de red y pulsa Recargar."), None)
            elif (
                (mode in ("warp", "clean") and warp_connected)
                or (mode == "tor" and egress.get("tor_active"))
                or (mode == "vpn" and egress.get("vpn_connected") and not egress.get("vpn_wait"))
            ):
                # Don't repeat what the WARP/Tor rows already say when that connection is down.
                hint = {
                    "vpn": L(f"Pick another server in {egress.get('vpn_name') or 'the VPN'}, or another connection "
                             f"type in Advanced.",
                             f"Elige otro servidor en {egress.get('vpn_name') or 'la VPN'} u otro tipo de conexión "
                             f"en Avanzado."),
                    "tor": L("Press Start Tor, or pick another connection type in Advanced.",
                             "Pulsa Iniciar Tor o elige otro tipo de conexión en Avanzado."),
                }.get(mode, L("Press Repair to reconnect WARP, or pick another connection type in Advanced.",
                              "Pulsa Reparar para reconectar WARP o elige otro tipo de conexión en Avanzado."))
                add("bad", L("OpenCode can't get through spyhop", "OpenCode no consigue salir a través de spyhop"),
                    L("The local proxy is running, but nothing comes back from opencode.ai. ",
                      "El proxy local está funcionando, pero opencode.ai no devuelve nada. ") + hint,
                    ("start_tor" if mode == "tor" else "open_vpn" if mode == "vpn" else "repair_warp"),
                    (L("Open the VPN", "Abrir la VPN") if mode == "vpn"
                     else L("Repair", "Reparar") if mode not in ("tor", "custom") else L("Try", "Probar")))

        if mode != "vpn" and guard_backoff and guard_backoff > time.time():
            at = time.strftime("%H:%M", time.localtime(guard_backoff))
            if mode in ("warp", "clean"):
                add("warn", L("Every address tried was already used up",
                              "Todas las direcciones probadas ya estaban gastadas"),
                    L(f"Other people already used up the free messages on WARP's shared addresses today. spyhop "
                      f"tries again by itself at {at}. Or switch to Tor now: different addresses, a bit slower.",
                      f"Otras personas ya han gastado hoy los mensajes gratis de las direcciones compartidas de WARP. "
                      f"spyhop lo vuelve a intentar solo a las {at}. O cambia a Tor ahora: otras direcciones, "
                      f"un poco más lento."),
                    "use_tor", L("Try Tor", "Probar Tor"))
            elif mode == "custom":
                add("warn", L("OpenCode still refuses the proxy requests", "OpenCode sigue rechazando las peticiones por tu proxy"),
                    L(f"Automatic reconnect is paused until {at}. You can reconnect now.",
                      f"La reconexión automática está en pausa hasta las {at}. Puedes reconectar ahora."),
                    "hop", L("Reconnect proxy", "Reconectar proxy"))
            else:
                add("warn", L("Every address tried was already used up",
                              "Todas las direcciones probadas ya estaban gastadas"),
                    L(f"spyhop tries again by itself at {at}, or press \"Try now\".",
                      f"spyhop lo vuelve a intentar solo a las {at}, o pulsa \"Probar ya\"."),
                    "kick_guard", L("Try now", "Probar ya"))

        # The limit keeps coming back even after new IPs: don't claim "everything is working".
        limit_back_title = L("The free limit keeps coming back", "El límite gratis no deja de volver")
        if mode in ("warp", "clean", "tor", "custom") and not rotating:
            walls = _memo("walls:900", 10.0, lambda: _recent_wall_times(900.0))
            after_hop = [t for t in walls if not last_hop or t - last_hop > 90]
            if len(after_hop) >= 3 and time.time() - max(after_hop) < 300:
                hint = (L("WARP's shared IPs in your area may be used up right now. Try again, "
                          "or switch to Tor in Advanced > Connection type.",
                          "Puede que las IPs compartidas de WARP en tu zona estén gastadas ahora mismo. Vuelve a "
                          "intentarlo o cambia a Tor en Avanzado > Tipo de conexión.") if mode in ("warp", "clean")
                        else L("This connection's IPs may be used up. Try again, or pick another connection type in Advanced.",
                               "Puede que las IPs de esta conexión estén gastadas. Vuelve a intentarlo o elige otro "
                               "tipo de conexión en Avanzado."))
                add("warn", limit_back_title,
                    L(f"OpenCode hit the limit {len(walls)} times in the last 15 minutes. {hint}",
                      f"OpenCode ha llegado al límite {len(walls)} veces en los últimos 15 minutos. {hint}"),
                    "hop", L("Reconnect proxy", "Reconectar proxy") if mode == "custom" else L("New IP", "IP nueva"))

        last = recent_errors[0] if recent_errors else None
        last_recent = bool(last and last.get("ts") and time.time() - last["ts"] < 15 * 60)

        # The free-limit incident: from the limit error until a new IP really holds. Right after a new IP
        # everything looks green and 15 s later the limit can be back, so only call it fixed once a new
        # IP has gone a full minute without the limit.
        now = time.time()
        try:
            from zen_guard import FAILED_HOPS_MAX as max_tries
        except Exception:
            max_tries = 15
        if guard_hops_max > 0:   # the guard switches to Tor sooner when it can (zen_guard._hops_max)
            max_tries = guard_hops_max
        walls_recent = _memo("walls:300", 10.0, lambda: _recent_wall_times(300.0))
        last_wall = max(walls_recent) if walls_recent else 0
        since = int(egress.get("configured_at", 0) or 0)
        route_limit = None
        if mode in ("custom", "vpn") and last_wall < since:
            last_wall = 0
        if last_wall and (mode == "vpn" or (mode == "custom" and not guard_running)):
            fix = _error_for_connection({"code": "rate_limited"}, egress)
            label = {"hop": L("Reconnect proxy", "Reconectar proxy"),
                     "wg_manage": L("Choose tunnel", "Elegir túnel")}.get(fix["fix"], L("Open VPN", "Abrir VPN"))
            route_limit = {"level": "warn", "title": L("OpenCode's free limit is still active",
                                                        "El límite gratis de OpenCode sigue activo"),
                           "detail": fix["detail"], "fix": fix["fix"], "fix_label": label}
            issues.append(route_limit)
        with self._incident_lock:
            self._incident = step_incident(
                self._incident, now,
                active=guard_running and mode in ("warp", "clean", "tor", "custom"),
                rotating=rotating, last_wall=last_wall, last_hop=last_hop,
                guard_failed=guard_failed, backoff_until=guard_backoff)
            inc = dict(self._incident)
        phase = inc.get("phase", "none")
        tried = int(inc.get("tried", 0) or 0)
        inc_view = {
            "phase": phase, "id": int(inc.get("id", 0) or 0), "since": inc.get("since", 0),
            "tried": tried, "attempt": min(tried + 1, max_tries), "max": max_tries,
            "retry_at": inc.get("retry_at", 0) if phase == "paused" else 0,
            "took": inc.get("took", 0), "ended": inc.get("ended", 0), "mode": mode,
        }
        if mode == "custom" and isinstance(custom_reconnect, dict) and custom_reconnect.get("at", 0) >= since:
            inc_view["reconnect"] = custom_reconnect
        # Paused = every address tried is used up: say when OpenCode refills them (from its retryAfterMs).
        back_en = back_es = ""
        if phase == "paused":
            try:
                from zen_guard import free_limit_back
                back = free_limit_back(now)
                inc_view.update(back_at=back["at"], back_to=back["to"])
                a = time.strftime("%H:%M", time.localtime(back["at"]))
                b = time.strftime("%H:%M", time.localtime(back["to"])) if back["to"] else ""
                back_en = f"between {a} and {b}" if b else f"around {a}"
                back_es = f"entre las {a} y las {b}" if b else f"sobre las {a}"
            except Exception:
                pass
        if phase != "none":  # the incident lines below already explain it, with the right advice
            issues[:] = [i for i in issues if i["title"] != limit_back_title]
        used_up = L(f" {tried} address{'es were' if tried != 1 else ' was'} already used up by other people, "
                    f"so spyhop keeps trying (up to {max_tries}).",
                    f" {tried} direcci{'ones ya estaban gastadas' if tried != 1 else 'ón ya estaba gastada'} por "
                    f"otras personas, así que spyhop sigue probando (hasta {max_tries}).") if tried and mode != "custom" else ""

        # Chats that ended on the free limit with nothing fixing them (e.g. spyhop started after the limit
        # hit): don't say "Everything is working" then. Only when no incident explains it already.
        failed_cont = self._failed_continues() if mode != "vpn" and not rotating else {}
        continue_issue = None
        if failed_cont:
            n_fc = len(failed_cont)
            continue_issue = {
                "code": "continue_failed", "level": "warn",
                "title": L(f"The 'continue' didn't reach {'your chat' if n_fc == 1 else f'{n_fc} chats'}",
                           f"El 'continue' no llegó a {'tu chat' if n_fc == 1 else f'{n_fc} chats'}"),
                "detail": L("Send 'continue' in OpenCode when the chat is available again.",
                            "Envía 'continue' en OpenCode cuando el chat vuelva a estar disponible."),
                "fix": None,
            }
            issues.append(continue_issue)
        stuck = 0
        if mode != "vpn" and phase == "none" and not rotating:
            stuck = len([s for s in self._stuck_chats() if s not in failed_cont])
        stuck_title = (L(f"{stuck} chat{'s are' if stuck != 1 else ' is'} stopped at the free limit",
                         f"{stuck} chat{'s están parados' if stuck != 1 else ' está parado'} en el límite gratis")
                       if stuck else "")
        if stuck and mode == "custom":
            add("warn", L("Stopped chats can retry through your proxy", "Los chats parados pueden reintentar por tu proxy"),
                L("spyhop can reconnect the proxy and ask OpenCode to retry those chats.",
                  "spyhop puede reconectar el proxy y pedirle a OpenCode que reintente esos chats."),
                "rescue_stuck", L("Reconnect and retry", "Reconectar y reintentar"))
        elif stuck:
            add("warn", L("Stopped chats need a new IP", "Los chats parados necesitan una IP nueva"),
                L(f"spyhop gets a new IP and sends 'continue' to {'them' if stuck != 1 else 'it'}.",
                  f"spyhop consigue una IP nueva y {'les' if stuck != 1 else 'le'} envía 'continue'."),
                "rescue_stuck", L("New IP", "IP nueva"))

        # spyhop Guard switched to Tor by itself because WARP's addresses were used up: say so while it lasts.
        auto_tor_until = float(egress.get("auto_tor_until", 0) or 0) if mode == "tor" else 0.0
        auto_tor_line = ""
        if auto_tor_until > now:
            back = time.strftime("%H:%M", time.localtime(auto_tor_until))
            auto_tor_line = L(f"WARP's addresses were used up, so spyhop switched to Tor by itself. "
                              f"It goes back to WARP after {back}.",
                              f"Las direcciones de WARP estaban gastadas, así que spyhop ha cambiado a Tor solo. "
                              f"Vuelve a WARP después de las {back}.")

        bad = any(i["level"] == "bad" for i in issues)
        wired = svc_wired or path_wired
        needs_attention = (L("OpenCode needs attention", "OpenCode necesita atención"),
                           L("Fix the problem below and OpenCode will work again.",
                             "Arregla el problema de abajo y OpenCode volverá a funcionar."))
        if mode == "custom" and phase == "paused":
            status, title = "warn", L("OpenCode is still limiting requests", "OpenCode sigue limitando las peticiones")
            sub = L("Automatic retries are paused. Use Reconnect proxy to try again.",
                    "Los reintentos automáticos están en pausa. Pulsa Reconectar proxy para probar de nuevo.")
        elif phase == "paused":
            # The issue row below says when it retries and offers Tor; keep the headline honest.
            if back_en:
                status, title = "warn", L(f"Free messages come back {back_en}",
                                          f"Los mensajes gratis vuelven {back_es}")
                sub = L(f"OpenCode expects free messages to be available {back_en} (your time).",
                        f"OpenCode prevé que los mensajes gratis vuelvan {back_es} (tu hora).")
            else:
                status, title = "warn", L("Waiting for a free address", "Esperando una dirección libre")
                sub = L("OpenCode ran out of free messages. Check your chat when the quota resets.",
                        "OpenCode ha agotado los mensajes gratis. Comprueba tu chat cuando se restablezca la cuota.")
        elif bad and not rotating:
            status, (title, sub) = "bad", needs_attention
        elif mode == "custom" and (rotating or phase in ("fixing", "checking")):
            status, title = "busy", L("Retrying through your proxy…", "Reintentando por tu proxy…")
            stage = (inc_view.get("reconnect") or {}).get("status")
            sub = {
                "chat_retry": L("OpenCode is retrying your chat. Check it for a reply.",
                                "OpenCode está reintentando tu chat. Mira si ha recibido una respuesta."),
                "limited": L("OpenCode still reports the free limit after reconnecting.",
                             "OpenCode sigue indicando el límite gratis después de reconectar."),
                "ready": L("The reconnect was requested. Retry in your OpenCode chat.",
                           "Se ha solicitado reconectar. Reintenta en tu chat de OpenCode."),
                "resume_failed": L("Retry directly in your OpenCode chat.", "Reintenta desde tu chat de OpenCode."),
                "failed": L("The reconnect couldn't be requested. Check your proxy settings.",
                             "No se pudo solicitar la reconexión. Revisa los ajustes del proxy."),
            }.get(stage, L("OpenCode hit its free limit. Check your chat for a reply.",
                            "OpenCode llegó al límite gratis. Mira si tu chat ha recibido una respuesta."))
            if stage in ("failed", "resume_failed"):
                status, title = "warn", L("The chat needs your attention", "El chat necesita tu atención")
        elif phase == "fixing" or (rotating and phase != "checking"):
            status, title = "busy", L("Changing the connection…", "Cambiando la conexión…")
            sub = L("Check your chat in OpenCode once the connection is back.",
                    "Comprueba tu chat en OpenCode cuando vuelva la conexión.") + used_up
        elif phase == "checking":
            status, title = "busy", L("Checking the new IP…", "Comprobando la IP nueva…")
            sub = L("spyhop is checking the connection. Check your chat for a reply.",
                    "spyhop está comprobando la conexión. Mira si tu chat ha recibido una respuesta.") + used_up
        elif bad:
            status, (title, sub) = "bad", needs_attention
        elif continue_issue:
            status, title, sub = "warn", continue_issue["title"], continue_issue["detail"]
        elif route_limit:
            status, title, sub = "warn", route_limit["title"], route_limit["detail"]
        elif stuck:
            status, title = "warn", stuck_title
            sub = (L("Reconnect your proxy and retry directly in your OpenCode chat.",
                     "Reconecta el proxy y vuelve a intentarlo desde tu chat de OpenCode.") if mode == "custom" else
                   L("They hit OpenCode's free limit and nothing has fixed it yet (for example, spyhop wasn't "
                    "running then). Press New IP below: spyhop gets a fresh address and continues them for you.",
                    "Llegaron al límite gratis de OpenCode y nada lo ha arreglado todavía (por ejemplo, spyhop no "
                    "estaba en marcha). Pulsa IP nueva abajo: spyhop consigue una dirección nueva y los sigue por ti."))
        elif issues:
            status, title, sub = "warn", L("Working, with warnings", "Funciona, con avisos"), L(
                "OpenCode works, but something below should be turned on.",
                "OpenCode funciona, pero deberías activar algo de lo que hay abajo.")
        elif wired and probe is not None and probe.get("ok") is not True:
            # Never claim "everything is working" before a real request has gone through the proxy.
            if probe.get("ok") is None:
                status, title, sub = "warn", L("Checking the connection…", "Comprobando la conexión…"), L(
                    "Making sure traffic really gets through spyhop. This takes a few seconds.",
                    "Comprobando que el tráfico pasa de verdad por spyhop. Tarda unos segundos.")
            else:
                status, title, sub = "warn", L("Couldn't confirm the connection", "No se pudo confirmar la conexión"), L(
                    "The last real test didn't finish. Press Refresh to try again.",
                    "La última prueba real no terminó. Pulsa Recargar para volver a probar.")
        else:
            status, title = "ok", L("Everything is working", "Todo funciona")
            sub = {
                "tor": L("OpenCode is connected through the Tor network.", "OpenCode está conectado a través de la red Tor."),
                "custom": L("OpenCode is connected through your custom proxy.", "OpenCode está conectado a través de tu proxy."),
                "vpn": L(f"OpenCode is connected through {egress.get('vpn_name') or 'your VPN'}.",
                         f"OpenCode está conectado a través de {egress.get('vpn_name') or 'tu VPN'}."),
            }.get(mode, L("OpenCode is connected through Cloudflare WARP and auto-rotates when you hit the limit.",
                          "OpenCode está conectado a través de Cloudflare WARP y cambia de IP solo cuando llegas al límite."))
            if mode == "custom":
                title = L("Proxy connection checked", "Conexión por el proxy comprobada")
            elif mode == "vpn":
                title = L("VPN connection checked", "Conexión por la VPN comprobada")
            if auto_tor_line:
                sub = f"{auto_tor_line} {sub}"
            if phase == "done":
                title = L("Check your chat", "Comprueba tu chat")
                sub = L("The connection changed. Check your chat in OpenCode for a reply.",
                        "La conexión ha cambiado. Mira en OpenCode si tu chat ha recibido una respuesta.")
            elif last_recent and (not last_wall or now - last_wall > 180):
                sub += L(f" The last OpenCode error ({last['title'].lower()}) looks resolved now.",
                         f" El último error de OpenCode ({last['title'].lower()}) parece resuelto.")
        if auto_tor_line and status == "warn" and auto_tor_line not in sub:
            sub = f"{sub} {auto_tor_line}"
        if self._startup_note and status in ("ok", "warn"):
            sub = f"{self._startup_note()} {sub}"
        return {"status": status, "title": title, "sub": sub, "issues": issues, "incident": inc_view,
                "route_limit": route_limit,
                "hunting": phase in ("fixing", "checking") and status == "busy"}

    STUCK_CHECK_EVERY = 30.0

    def _stuck_chats(self) -> list[str]:
        """Chats whose last run ended on the free limit (zen_guard._stuck_sessions), read at most every 30 s.

        get_state() is polled every few seconds; the SQLite query is cheap (~0.03 s) but needn't run that often.
        """
        cached = getattr(self, "_stuck_cache", None)
        if cached and time.time() - cached[0] < self.STUCK_CHECK_EVERY:
            return cached[1]
        try:
            from auto_resume import is_auto_resume_enabled
            from zen_guard import _stuck_sessions
            # Auto-continue off: the user continues by hand, and the fix couldn't continue them anyway.
            # min_age: a limit hit seconds ago is the guard's to fix (it checks every 10 s); don't flash a warning.
            stuck = list(_stuck_sessions(min_age=90)) if is_auto_resume_enabled() else []
        except Exception:
            stuck = []
        self._stuck_cache = (time.time(), stuck)
        return stuck

    def _failed_continues(self) -> dict:
        """Chats where spyhop's 'continue' didn't arrive (auto_resume.failed_resumes), read at most every 10 s."""
        cached = getattr(self, "_failed_cont_cache", None)
        if cached and time.time() - cached[0] < 10:
            return cached[1]
        try:
            from auto_resume import failed_resumes
            failed = failed_resumes()
        except Exception:
            failed = {}
        self._failed_cont_cache = (time.time(), failed)
        return failed

    @staticmethod
    def _kick_guard() -> None:
        """Ask spyhop Guard to end its rotation pause now (it checks every 10 s)."""
        try:
            (GUARD_LOG_FILE.parent / "kick").write_text(str(time.time()), encoding="utf-8")
        except Exception:
            pass

    def fix_issue(self, action: str) -> dict:
        """One-click fixes for the problems listed in the health panel."""
        if action in ("kick_guard", "resend_continue", "rescue_stuck"):
            from proxy_chain import get_egress_config
            if get_egress_config().get("mode") == "vpn":
                return {"ok": False, "message": L("This action is unavailable with Your VPN.",
                                                  "Esta acción no está disponible con Tu VPN.")}
        if action == "start_keeper":
            res = self.toggle_worker("keeper", True)
            if self._ensure_proxy_active(wait=6.0):
                return {"ok": True, "message": L("Background service is running. OpenCode can connect again — send 'continue'.",
                                                 "El servicio en segundo plano está en marcha. OpenCode ya puede conectarse: envía 'continue'.")}
            return res
        if action == "start_guard":
            return self.toggle_worker("guard", True)
        if action == "restart_opencode":
            return self.restart_opencode_desktop()
        if action == "restart_workers":
            for name in _WORKERS:
                _stop_worker_processes(name)
                _disabled_flag(name).unlink(missing_ok=True)
                _start_worker(name)
            self._ensure_proxy_active(wait=6.0)
            return {"ok": True, "message": L("Background service restarted with the latest code.",
                                             "Servicio en segundo plano reiniciado con el código más reciente.")}
        if action == "open_vpn":
            return self.open_vpn_app()
        if action == "wg_manage":
            self.show_window()
            if self._window:
                self._window.evaluate_js("window.openVpnSettings && window.openVpnSettings()")
            return {"ok": True}
        if action == "wg_import":
            return self.wg_import()
        if action == "wg_start":
            return self.wg_start()
        if action == "connect_warp":
            return self.warp_connect()
        if action == "repair_warp":
            return self.repair_warp_connection()
        if action == "hop":
            return self.hop_now()
        if action == "kick_guard":
            self._kick_guard()
            return {"ok": True, "message": L("spyhop is trying a new address now. The chat continues by itself if it works.",
                                             "spyhop está probando una dirección nueva. Si funciona, el chat sigue solo.")}
        if action == "resend_continue":
            self._failed_cont_cache = None
            try:
                from auto_resume import resend_failed
                sent, note = resend_failed()
            except Exception as exc:
                sent, note = 0, str(exc)
            if sent:
                return {"ok": True, "message": L("Request started. Check your chat in OpenCode.",
                                                 "Solicitud iniciada. Comprueba tu chat en OpenCode.")}
            return {"ok": False, "message": L("Couldn't send it. Type 'continue' in the chat yourself.",
                                              "No se pudo enviar. Escribe 'continue' en el chat tú mismo.")}
        if action == "rescue_stuck":
            # Chats stopped at the free limit with nothing fixing them: spyhop Guard gets a new IP (in any
            # connection type) and sends them 'continue'. A guard that wasn't running does this when it starts.
            self._stuck_cache = None
            if not _is_mutex_held(MUTEX_GUARD):
                res = self.toggle_worker("guard", True)
                if not res.get("ok"):
                    return res
            else:
                try:
                    (GUARD_LOG_FILE.parent / "rescue").write_text(str(time.time()), encoding="utf-8")
                except Exception as exc:
                    return {"ok": False, "message": L(f"Couldn't ask auto-rotation to help: {exc}",
                                                      f"No se pudo pedir ayuda al cambio automático de IP: {exc}")}
            return {"ok": True, "message": L("spyhop is getting a new IP and will send 'continue' to the stopped "
                                             "chats. This takes about 15 seconds.",
                                             "spyhop está consiguiendo una IP nueva y enviará 'continue' a los chats "
                                             "parados. Tarda unos 15 segundos.")}
        if action == "turn_on":
            return self.set_spyhop_on(True)
        if action == "restart_oc_service":
            if _restart_opencode_service():
                return {"ok": True, "message": L("OpenCode's background service was restarted. If OpenCode Desktop still "
                                                 "shows the error, press Restart there.",
                                                 "El servicio de fondo de OpenCode se ha reiniciado. Si OpenCode Desktop "
                                                 "aún muestra el error, pulsa Reiniciar ahí.")}
            return {"ok": False, "message": L("The service is still stuck. Close OpenCode completely and open it again.",
                                              "El servicio sigue atascado. Cierra OpenCode del todo y vuelve a abrirlo.")}
        if action == "use_warp":
            res = self.set_egress_mode("warp")
            try:
                from spyhop_common import bump_egress_epoch
                bump_egress_epoch()   # drop connections stuck on the old route
            except Exception:
                pass
            return {"ok": bool(res.get("ok")), "message": L("Back on WARP.", "De vuelta en WARP.")}
        if action == "use_tor":
            try:
                from proxy_chain import switch_to_tor
                switch_to_tor(wait=False)   # same path spyhop Guard uses for its automatic switch
            except Exception as exc:
                return {"ok": False, "message": L(f"Couldn't switch to Tor: {exc}", f"No se pudo cambiar a Tor: {exc}")}
            self._kick_guard()
            return {"ok": True, "message": L("Switched to Tor. spyhop is getting a Tor address and will continue "
                                             "the chat by itself. To go back later: Advanced > Connection type > WARP.",
                                             "Cambiado a Tor. spyhop está consiguiendo una dirección de Tor y seguirá "
                                             "el chat solo. Para volver más tarde: Avanzado > Tipo de conexión > WARP.")}
        if action == "fix_port":
            return self.fix_opencode_service()
        if action == "start_tor":
            return self.toggle_tor_service(True)
        if action == "install":
            return self.install_or_repair()
        if action == "connect_opencode":
            res = self.toggle_desktop_service_proxy(True)
            try:
                _deploy_scripts_and_shims()
                _update_user_path(True)
            except Exception:
                pass
            if res.get("ok"):
                svc = res.get("service") or {}
                if res.get("running") and res.get("verified"):
                    res["message"] = L(
                        f"OpenCode is connected to spyhop. Its background service (PID {svc.get('pid')}) was verified using the proxy.",
                        f"OpenCode está conectado a spyhop. Se ha verificado que su servicio de fondo (PID {svc.get('pid')}) usa el proxy.",
                    )
                else:
                    res["message"] = L(
                        "OpenCode is connected to spyhop: its service settings are wired. It will use the proxy when "
                        "its background service starts.",
                        "OpenCode está conectado a spyhop: sus ajustes de servicio están configurados. Usará el proxy "
                        "cuando arranque su servicio de fondo.",
                    )
            return res
        if action == "install_warp":
            webbrowser.open("https://one.one.one.one/")
            return {"ok": True, "message": L("Opened the Cloudflare WARP download page. Install it, then press Refresh.",
                                             "Se ha abierto la página de descarga de Cloudflare WARP. Instálalo y pulsa Recargar.")}
        if action == "install_opencode":
            webbrowser.open("https://opencode.ai/download")
            return {"ok": True, "message": L("Opened the OpenCode download page. Install it, then press Install / Repair.",
                                             "Se ha abierto la página de descarga de OpenCode. Instálalo y pulsa Instalar / Reparar.")}
        return {"ok": False, "message": L("Unknown fix.", "Arreglo desconocido.")}

    def _get_egress_state(self) -> dict:
        try:
            from proxy_chain import EGRESS_CONFIG_FILE, get_egress_config, has_valid_proxy
            from tor_manager import get_active_tor_target, is_portable_tor_running
            from clean_endpoint import KNOWN_CLEAN_ENDPOINTS
            cfg = get_egress_config()
            target = get_active_tor_target()
            from proxy_chain import get_current_custom_entry, proxy_label
            cur_entry, cur_i, cur_total = get_current_custom_entry()
            # spyhop Guard switched to Tor by itself (WARP's addresses were used up): when it goes back.
            auto_until = float(cfg.get("auto_tor_until", 0) or 0) if cfg.get("mode") == "tor" else 0.0
            vpn_info = self._vpn_state(cfg)
            try:
                configured_at = int(EGRESS_CONFIG_FILE.stat().st_mtime)
            except OSError:
                configured_at = 0
            return {
                **vpn_info,
                "mode": cfg.get("mode", "warp"),
                "configured_at": configured_at,
                "auto_tor_until": int(auto_until),
                "auto_tor_since": int(float(cfg.get("auto_tor_since", 0) or 0)) if auto_until else 0,
                "warp_scope": current_warp_scope(),
                "custom_proxy": cfg.get("custom_proxy", "127.0.0.1:10808"),
                "custom_type": cfg.get("custom_type", "socks5"),
                "custom_protocol": cur_entry["scheme"] or cfg.get("custom_type", "socks5"),
                "custom_valid": has_valid_proxy(str(cfg.get("custom_proxy") or "")),
                "custom_pool_count": cur_total,
                "custom_current_node": f"{proxy_label(cur_entry)} (#{cur_i + 1}/{cur_total})",
                "custom_node": proxy_label(cur_entry),        # for the cards: never shows a password
                "custom_auth": bool(cur_entry.get("user")),
                "tor_active": bool(target),
                "tor_target": f"{target[0]}:{target[1]}" if target else L("Not running", "Apagado"),
                "tor_running": is_portable_tor_running(),
                "clean_endpoints": list(KNOWN_CLEAN_ENDPOINTS),
            }
        except Exception as exc:
            return {"mode": "warp", "warp_scope": "isolated", "error": str(exc), "clean_endpoints": []}

    # --- VPN apps the user already has (Norton, Proton VPN, ...) -------------------------------------------------

    def _vpn_state(self, cfg: dict) -> dict:
        """Report the chosen VPN and whether its adapter or tunnel is up."""
        vpn_id = str(cfg.get("vpn_id") or "")
        if not vpn_id:
            return {"vpn_id": "", "vpn_name": "", "vpn_connected": False, "vpn_ip": ""}
        try:
            from vpn_detect import get_vpn, vpn_bind_address
            vpn = get_vpn(vpn_id) or {}
            bind = vpn_bind_address(vpn_id)
        except Exception:
            vpn, bind = {}, None
        ip = bind[0] if bind else ""
        if vpn_id == "wireguard" and bind:
            try:
                import wg_manager
                cur = wg_manager.current_conf()
                ip = wg_manager._label(cur) if cur else ""
            except OSError:
                ip = ""
        return {"vpn_id": vpn_id, "vpn_name": vpn.get("name") or vpn_id, "vpn_connected": bool(bind),
                "vpn_ip": ip}

    def detect_vpns(self) -> dict:
        """Look for VPN apps on this PC (the "Detect" button). Real icons come from each app's own .exe."""
        try:
            from vpn_detect import catalog_names, detect, tunnel_adapters
            found = detect(with_icons=True)
            adapters = [{"name": a["name"], "desc": a["desc"], "connected": bool(a["up"] and (a["v4"] or a["v6"]))}
                        for a in tunnel_adapters()]
            self._vpn_cache = found
            n = len(found)
            msg = (L("No VPN app found on this PC.", "No se ha encontrado ninguna app de VPN en este PC.") if not n
                   else L(f"Found {n} VPN app{'s' if n != 1 else ''}.",
                          f"Encontrada{'s' if n != 1 else ''} {n} app{'s' if n != 1 else ''} de VPN."))
            return {"ok": True, "vpns": found, "known": catalog_names(), "adapters": adapters, "message": msg}
        except Exception as exc:
            return {"ok": False, "vpns": [], "known": [], "adapters": [],
                    "message": L(f"Couldn't look for VPN apps: {exc}", f"No se pudieron buscar apps de VPN: {exc}")}

    def set_vpn(self, vpn_id: str) -> dict:
        """Send OpenCode through this VPN app (connection type "vpn")."""
        from spyhop_common import bump_egress_epoch
        from proxy_chain import get_egress_config, set_egress_config
        from vpn_detect import get_vpn, vpn_bind_address
        vpn = get_vpn(vpn_id)
        if not vpn:
            return {"ok": False, "message": L("That VPN isn't on the list any more. Press Detect.",
                                              "Esa VPN ya no está en la lista. Pulsa Detectar.")}
        if vpn_id == "wireguard":
            import wg_manager
            if not wg_manager.list_confs():
                return {"ok": False, "message": L("Add a WireGuard file first (Add files).",
                                                  "Añade antes un archivo WireGuard (Añadir archivos).")}
            ok, why = wg_manager.ensure_running(download_if_missing=True)
            if not ok:
                return {"ok": False, "message": L(f"The WireGuard tunnel didn't start: {why}.",
                                                  f"El túnel WireGuard no arrancó: {why}.")}
        old = get_egress_config()
        cfg = set_egress_config("vpn", str(old.get("custom_proxy") or "127.0.0.1:10808"),
                                str(old.get("custom_type") or "socks5"), old.get("warp_scope"),
                                extra={"vpn_id": vpn_id})
        bump_egress_epoch()   # open OpenCode connections reconnect through the VPN
        name = vpn["name"]
        if vpn_bind_address(vpn_id, max_age=0):
            msg = L(f"OpenCode now goes through {name}.", f"OpenCode ahora sale por {name}.")
        else:
            launched = self.open_vpn_app(vpn_id).get("ok")
            msg = L(f"OpenCode will go through {name}. Connect it in its app"
                    + (" (it's opening now)." if launched else "."),
                    f"OpenCode saldrá por {name}. Conéctala en su app"
                    + (" (se está abriendo)." if launched else "."))
        return {"ok": True, "config": cfg, "message": msg}

    def open_vpn_app(self, vpn_id: str = "") -> dict:
        from proxy_chain import get_egress_config
        from vpn_detect import get_vpn, launch_app
        vpn_id = vpn_id or str(get_egress_config().get("vpn_id") or "")
        if vpn_id == "wireguard":
            return self.wg_import()
        name = (get_vpn(vpn_id) or {}).get("name", "VPN")
        if launch_app(vpn_id):
            return {"ok": True, "message": L(f"Opening {name}.", f"Abriendo {name}.")}
        return {"ok": False, "message": L(f"Couldn't open {name}. Open it from the Start menu.",
                                          f"No se pudo abrir {name}. Ábrela desde el menú Inicio.")}

    def pick_vpn_exe(self) -> dict:
        """File picker for "Add by hand": the VPN's program, so we can show its real icon and open it."""
        try:
            import webview
            win = webview.windows[0] if webview.windows else None
            if not win:
                return {"ok": False, "path": ""}
            res = win.create_file_dialog(webview.FileDialog.OPEN, directory=os.environ.get("ProgramFiles", ""),
                                         file_types=(L("Programs (*.exe)", "Programas (*.exe)"),))
            path = (res[0] if isinstance(res, (list, tuple)) and res else res) or ""
            icon = ""
            if path:
                from vpn_detect import icon_data_uri
                icon = icon_data_uri("preview-" + Path(path).stem, str(path))
            return {"ok": bool(path), "path": str(path), "icon": icon}
        except Exception as exc:
            return {"ok": False, "path": "", "message": str(exc)}

    def add_manual_vpn(self, name: str, exe: str = "", adapter_name: str = "") -> dict:
        from vpn_detect import add_manual
        if not (name or "").strip():
            return {"ok": False, "message": L("Give it a name.", "Ponle un nombre.")}
        if not adapter_name:
            return {"ok": False, "message": L("Pick its network adapter. Connect the VPN first if it's not on the list.",
                                              "Elige su adaptador de red. Si no sale en la lista, conecta la VPN primero.")}
        item = add_manual(name, exe, adapter_name)
        return {"ok": True, "id": item["id"], "message": L(f"Added {item['name']}.", f"Añadida {item['name']}.")}

    def remove_manual_vpn(self, vpn_id: str) -> dict:
        from proxy_chain import get_egress_config
        from vpn_detect import remove_manual
        cfg = get_egress_config()
        if cfg.get("mode") == "vpn" and cfg.get("vpn_id") == vpn_id:
            return {"ok": False, "message": L("It's in use. Pick another connection first.",
                                              "Está en uso. Elige otra conexión primero.")}
        ok = remove_manual(vpn_id)
        return {"ok": ok, "message": L("Removed.", "Quitada.") if ok else L("Not found.", "No encontrada.")}

    # --- WireGuard files (Proton VPN Free and others), run through wireproxy -------------------------------

    def wg_import(self) -> dict:
        """File picker for WireGuard files (.conf). Several at once: each one is a server spyhop can use."""
        try:
            import webview
            import wg_manager
            win = webview.windows[0] if webview.windows else None
            if not win:
                return {"ok": False, "message": ""}
            start = str(Path.home() / "Downloads")
            res = win.create_file_dialog(webview.FileDialog.OPEN, directory=start, allow_multiple=True,
                                         file_types=(L("WireGuard files (*.conf)", "Archivos WireGuard (*.conf)"),))
            paths = list(res) if isinstance(res, (list, tuple)) else ([res] if res else [])
            if not paths:
                return {"ok": False, "message": ""}
            added, problems = wg_manager.import_confs([str(x) for x in paths])
            msg = ""
            if added:
                n = len(added)
                msg = L(f"Added {n} WireGuard file{'s' if n != 1 else ''}.",
                        f"Añadido{'s' if n != 1 else ''} {n} archivo{'s' if n != 1 else ''} WireGuard.")
            if problems:
                msg += (" " if msg else "") + L("Not added: ", "No añadidos: ") + "; ".join(problems[:3])
            if added and not wg_manager.find_exe():
                ok, why = wg_manager.download()
                if not ok:
                    msg += " " + L(f"wireproxy couldn't be downloaded: {why}.", f"No se pudo descargar wireproxy: {why}.")
            return {"ok": bool(added), "message": msg, "added": added}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    def wg_remove(self, name: str) -> dict:
        import wg_manager
        from proxy_chain import get_egress_config
        cfg = get_egress_config()
        in_use = cfg.get("mode") == "vpn" and cfg.get("vpn_id") == "wireguard"
        if in_use and len(wg_manager.list_confs()) <= 1:
            return {"ok": False, "message": L("It's the only one in use. Pick another connection first.",
                                              "Es el único y está en uso. Elige otra conexión primero.")}
        ok = wg_manager.remove_conf(name)
        if ok and in_use:
            wg_manager.ensure_running()
        return {"ok": ok, "message": L("Removed.", "Quitado.") if ok else L("Not found.", "No encontrado.")}

    def wg_use(self, name: str) -> dict:
        """Select a WireGuard file and apply it if the tunnel is in use."""
        import wg_manager
        from spyhop_common import bump_egress_epoch
        if name not in [c["name"] for c in wg_manager.list_confs()]:
            return {"ok": False, "message": L("Not found.", "No encontrado.")}
        wg_manager.set_current(name)
        from proxy_chain import get_egress_config
        cfg = get_egress_config()
        if cfg.get("mode") == "vpn" and cfg.get("vpn_id") == "wireguard":
            ok, why = wg_manager.ensure_running(download_if_missing=True)
            bump_egress_epoch()
            if not ok:
                return {"ok": False, "message": L(f"It didn't start: {why}.", f"No arrancó: {why}.")}
        return {"ok": True, "message": L(f"Using {wg_manager._label(name)}.", f"Usando {wg_manager._label(name)}.")}

    def wg_start(self) -> dict:
        import wg_manager
        if not wg_manager.list_confs():
            return self.wg_import()
        ok, why = wg_manager.ensure_running(download_if_missing=True)
        return {"ok": ok, "message": L("WireGuard tunnel started.", "Túnel WireGuard iniciado.") if ok
                else L(f"It didn't start: {why}.", f"No arrancó: {why}.")}

    def set_warp_scope(self, scope: str) -> dict:
        from proxy_chain import AUTO_TOR_KEYS, get_egress_config, set_egress_config
        cfg = get_egress_config()
        clean_scope = "tun" if scope.lower().strip() == "tun" else "isolated"
        new_cfg = set_egress_config(
            mode=cfg.get("mode", "warp"),
            custom_proxy=cfg.get("custom_proxy", "127.0.0.1:10808"),
            custom_type=cfg.get("custom_type", "socks5"),
            warp_scope=clean_scope,
            extra={k: cfg[k] for k in AUTO_TOR_KEYS if k in cfg},  # same connection type: keep the auto-Tor mark
        )
        warp = find_warp_cli()
        if warp:
            apply_warp_mode(clean_scope, warp_bin=warp)
            run_warp(["connect"], warp_bin=warp)
        self._refresh_egress_async(force=True)
        label = (L("only OpenCode", "solo OpenCode") if clean_scope == "isolated"
                 else L("whole PC", "todo el PC"))
        return {"ok": True, "scope": clean_scope, "message": L(f"WARP now applies to: {label}",
                                                              f"WARP ahora se aplica a: {label}")}

    def set_egress_mode(self, mode: str, custom_proxy: str = "127.0.0.1:10808", custom_type: str = "socks5") -> dict:
        from proxy_chain import get_egress_config, set_egress_config
        if mode == "vpn":
            return self.set_vpn(str(get_egress_config().get("vpn_id") or ""))
        old = get_egress_config()
        if mode != "custom":
            # WARP / Tor: keep the user's saved custom proxy list and WARP scope (the buttons don't send them,
            # and the defaults used to wipe the list).
            custom_proxy = str(old.get("custom_proxy") or custom_proxy)
            custom_type = str(old.get("custom_type") or custom_type)
            cfg = set_egress_config(mode, custom_proxy, custom_type, old.get("warp_scope"))
        else:
            from proxy_chain import has_valid_proxy
            if not has_valid_proxy(custom_proxy):
                # Saving it would send OpenCode to a proxy that doesn't exist and every message would time out.
                return {"ok": False, "message": L(
                    "That isn't a proxy spyhop can use, so nothing was changed. Write one per line, like "
                    "host:port or user:password@host:port.",
                    "Eso no es un proxy que spyhop pueda usar, así que no se ha cambiado nada. Escribe uno por "
                    "línea, como host:puerto o usuario:contraseña@host:puerto.")}
            cfg = set_egress_config(mode, custom_proxy, custom_type, old.get("warp_scope"))
        if mode == "custom" or old.get("mode") == "custom":
            from spyhop_common import bump_egress_epoch
            bump_egress_epoch()
            if mode != old.get("mode"):
                with self._incident_lock:
                    self._incident = {}
            self._refresh_egress_async(force=True)
            self._refresh_probe_async(force=True)
        if mode == "tor":
            from tor_manager import get_active_tor_target, start_portable_tor
            if not get_active_tor_target():
                threading.Thread(target=start_portable_tor, daemon=True).start()
        if mode == "custom":
            return {"ok": True, "config": cfg, "message": L(
                "Proxy saved. Check your OpenCode chat.", "Proxy guardado. Comprueba tu chat de OpenCode.")}
        return {"ok": True, "config": cfg, "message": L(f"Connection type switched to: {mode.upper()}",
                                                        f"Tipo de conexión cambiado a: {mode.upper()}")}

    def rotate_tor_circuit(self) -> dict:
        import pacing
        from tor_manager import rotate_tor_circuit
        from spyhop_common import bump_egress_epoch, is_spyhop_off
        if is_spyhop_off():
            return {"ok": False, "message": L("Turn on spyhop before changing IP.",
                                              "Enciende spyhop para cambiar de IP.")}

        if pacing.next_address_at("tor"):
            return {"ok": False, "message": pacing.busy_message()}
        ok, msg = rotate_tor_circuit()
        if ok:
            bump_egress_epoch()
            self._refresh_egress_async(force=True)
        return {"ok": ok, "message": msg}

    def toggle_tor_service(self, enable: bool) -> dict:
        from tor_manager import start_portable_tor, stop_portable_tor
        ok, msg = start_portable_tor() if enable else stop_portable_tor()
        return {"ok": ok, "message": msg}

    def rotate_custom_proxy(self) -> dict:
        from proxy_chain import reconnect_custom_proxy
        try:
            ok, msg = reconnect_custom_proxy()
        except OSError:
            return {"ok": False, "message": L("Couldn't reconnect through your proxy.",
                                              "No se pudo volver a conectar por tu proxy.")}
        if ok:
            self._refresh_egress_async(force=True)
            self._refresh_probe_async(force=True)
        return {"ok": ok, "message": msg}

    def import_proxy_list(self, custom_type: str = "http") -> dict:
        """File picker for a proxy list (.txt, one per line, as paid providers hand them out). Saves it and
        switches OpenCode to it; spyhop then moves to the next proxy every time the free limit comes."""
        try:
            import webview
            from proxy_chain import MAX_PROXIES, _parse_proxy_item
            win = webview.windows[0] if webview.windows else None
            if not win:
                return {"ok": False, "message": ""}
            res = win.create_file_dialog(webview.FileDialog.OPEN, directory=str(Path.home() / "Downloads"),
                                         file_types=(L("Proxy lists (*.txt;*.csv)", "Listas de proxies (*.txt;*.csv)"),
                                                     L("All files (*.*)", "Todos los archivos (*.*)")))
            path = (res[0] if isinstance(res, (list, tuple)) and res else res) or ""
            if not path:
                return {"ok": False, "message": ""}
            raw = Path(str(path)).read_bytes()[:2_000_000].decode("utf-8", errors="replace")
            lines = [ln.strip() for ln in raw.replace(",", "\n").replace(";", "\n").splitlines()]
            good = [ln for ln in lines if ln and _parse_proxy_item(ln)][:MAX_PROXIES]
            if not good:
                return {"ok": False, "message": L("No proxies found in that file. Each line should look like "
                                                  "host:port or host:port:user:password.",
                                                  "No se encontraron proxies en ese archivo. Cada línea debe ser "
                                                  "host:puerto o host:puerto:usuario:contraseña.")}
            ptype = "socks5" if str(custom_type).lower() == "socks5" else "http"
            res = self.set_egress_mode("custom", "\n".join(good), ptype)
            n = len(good)
            return {"ok": bool(res.get("ok")), "text": "\n".join(good), "count": n,
                    "message": L(f"Imported {n} prox{'ies' if n != 1 else 'y'}. OpenCode now goes through them.",
                                 f"Importado{'s' if n != 1 else ''} {n} prox{'ies' if n != 1 else 'y'}. "
                                 f"OpenCode sale ahora por ellos.")}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    def set_clean_endpoint(self, endpoint: str) -> dict:
        from clean_endpoint import set_custom_endpoint
        ok, msg = set_custom_endpoint(endpoint)
        if ok:
            self._refresh_egress_async(force=True)
        return {"ok": ok, "message": msg}

    def reset_clean_endpoint(self) -> dict:
        from clean_endpoint import reset_custom_endpoint
        ok, msg = reset_custom_endpoint()
        if ok:
            self._refresh_egress_async(force=True)
        return {"ok": ok, "message": msg}

    def test_clean_endpoints(self, timeout: float = 1.2) -> dict:
        import concurrent.futures
        from clean_endpoint import KNOWN_CLEAN_ENDPOINTS, test_endpoint_latency

        def _check(ep: str) -> dict:
            lat = test_endpoint_latency(ep, timeout=timeout)
            return {"endpoint": ep, "latency": lat}

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            res = list(ex.map(_check, KNOWN_CLEAN_ENDPOINTS))
        return {"ok": True, "endpoints": res}

    def warp_connect(self) -> dict:
        warp = find_warp_cli()
        if not warp:
            return {"ok": False, "message": L("Cloudflare WARP isn't installed (warp-cli.exe not found).",
                                              "Cloudflare WARP no está instalado (no se encuentra warp-cli.exe).")}
        scope = current_warp_scope()
        scope_name = L("only OpenCode", "solo OpenCode") if scope == "isolated" else L("whole PC", "todo el PC")
        try:
            ok, detail = ensure_warp_connection(warp, scope, timeout=40.0)
        except Exception as exc:
            ok, detail = False, str(exc)
        try:
            append_log(DEST_DIR / "logs" / "warp_startup.log",
                       f"connect: {'ok' if ok else 'failed'} ({scope}) — {detail}")
        except Exception:
            pass
        if ok:
            self._refresh_egress_async(force=True)
            if detail.startswith("paused"):
                msg = L("WARP is being rotated right now; it will connect again in a moment.",
                        "WARP se está rotando ahora mismo; se conectará de nuevo en un momento.")
            elif detail == "connected" or detail == "connected (proxy ready)":
                msg = L(f"WARP connected ({scope_name}).", f"WARP conectado ({scope_name}).")
            else:
                msg = L(f"WARP repaired itself and connected ({scope_name}).",
                        f"WARP se ha reparado solo y está conectado ({scope_name}).")
            return {"ok": True, "message": msg}
        return {"ok": False, "message": L("WARP is still connecting; press refresh in a moment.",
                                          "WARP todavía se está conectando; pulsa recargar en un momento.")}

    def warp_disconnect(self) -> dict:
        warp = find_warp_cli()
        if not warp:
            return {"ok": False, "message": L("Cloudflare WARP isn't installed (warp-cli.exe not found).",
                                              "Cloudflare WARP no está instalado (no se encuentra warp-cli.exe).")}
        rc, msg = run_warp(["disconnect"], warp_bin=warp)
        with self._egress_lock:
            self._egress_v6 = ""
        return {"ok": rc == 0, "message": L("WARP disconnected.", "WARP desconectado.") if rc == 0 else msg}

    def hop_now(self) -> dict:
        import pacing
        from spyhop_common import is_spyhop_off
        if is_spyhop_off():
            return {"ok": False, "message": L("Turn on spyhop before changing IP.",
                                              "Enciende spyhop para cambiar de IP.")}
        try:
            from proxy_chain import get_egress_config
            vcfg = get_egress_config()
        except Exception:
            vcfg = {}
        if vcfg.get("mode") == "tor":
            return self.rotate_tor_circuit()
        if vcfg.get("mode") == "custom":
            return self.rotate_custom_proxy()
        if vcfg.get("mode") == "vpn" and str(vcfg.get("vpn_id") or "") == "wireguard":
            return {"ok": True, "message": L("Choose a WireGuard server in Advanced → Your VPN.",
                                             "Elige un servidor WireGuard en Avanzado → Tu VPN.")}
        if vcfg.get("mode") == "vpn":
            return self.open_vpn_app()
        if not self._action_lock.acquire(blocking=False):
            return {"ok": False, "message": L("Another IP change or setup action is already running.",
                                              "Ya hay otro cambio de IP o ajuste en marcha.")}
        try:
            warp = find_warp_cli()
            if not warp:
                return {"ok": False, "message": L("Cloudflare WARP isn't installed (warp-cli.exe not found).",
                                                  "Cloudflare WARP no está instalado (no se encuentra warp-cli.exe).")}
            old_v6 = self._egress_v6 or (get_warp_local_v6() or "")
            if pacing.next_address_at("warp"):
                return {"ok": False, "message": pacing.busy_message()}
            with keeper_pause_ctx("avatar-ui-hop", seconds=180):
                new_v6 = hop_once(warp, max_reg_tries=5)
            if not new_v6:
                return {"ok": False, "message": L("Couldn't get a new IP. spyhop will try again by itself.",
                                                  "No se pudo conseguir una IP nueva. spyhop lo volverá a intentar solo.")}
            with self._egress_lock:
                self._egress_v6 = new_v6
                self._last_egress_ts = time.time()
            # Trigger edge re-roll on persistent proxy
            if (LANE_DIR / "edge_override.txt").is_file():
                ov = (LANE_DIR / "edge_override.txt").read_text(encoding="utf-8").strip().lower()
            else:
                ov = "auto"
            if ov == "auto":
                (LANE_DIR / "edge_reroll").write_text(str(time.time()), encoding="utf-8")
            # Record hop in state.json (atomic: the guard writes the same file from its own process)
            st = load_json(GUARD_STATE_FILE, {}) if GUARD_STATE_FILE.is_file() else {}
            if not isinstance(st, dict):
                st = {}
            st["hops"] = int(st.get("hops", 0) or 0) + 1
            st["last_hop"] = int(time.time())
            st["current"] = new_v6
            st["last_ok_hop"] = time.time()   # spyhop: a manual hop lands on a fresh address too
            save_json_atomic(GUARD_STATE_FILE, st)
            # spyhop fix: a manual "New IP" gets the stopped chats going again, same as the guard does.
            wait = list(st.get("pending") or {})
            try:
                import ip_probe
                from auto_resume import clear_opencode_free_limit, resume_active_session
                try:
                    from zen_guard import _stuck_sessions
                    wait.extend(sid for sid in _stuck_sessions() if sid not in wait)
                except Exception:
                    pass
                ours = set(ip_probe.test_chats())   # never 'continue' spyhop's own hidden test chats
                wait = [sid for sid in dict.fromkeys(wait) if sid and sid not in ours]
                clear_opencode_free_limit()
                ok_resume, resume_msg = resume_active_session(wait or None)
                if not ok_resume:
                    append_log(DEST_DIR / "logs" / "auto_resume.log",
                               f"manual hop resume not started: {resume_msg}")
            except Exception as exc:
                append_log(DEST_DIR / "logs" / "auto_resume.log", f"manual hop resume failed: {exc}")
            old_p = normalize_v6_64(old_v6) or "?"
            new_p = normalize_v6_64(new_v6) or new_v6
            return {"ok": True, "message": L(f"New IP: {old_p} -> {new_p}", f"IP nueva: {old_p} -> {new_p}")}
        finally:
            self._action_lock.release()

    def toggle_worker(self, name: str, enable: bool) -> dict:
        if name not in ("keeper", "guard"):
            return {"ok": False, "message": L("Unknown worker.", "Proceso desconocido.")}
        label = "spyhop Keeper" if name == "keeper" else "spyhop Guard"

        if not enable:
            ensure_dirs()
            try:
                _disabled_flag(name).write_text("1", encoding="utf-8")
            except Exception:
                pass
            killed = _stop_worker_processes(name)
            if name == "keeper":
                # The keeper hosts the proxy OpenCode is wired to; unwire it so OpenCode
                # connects directly instead of failing with ECONNREFUSED.
                result = self.toggle_desktop_service_proxy(False)
                if not result.get("ok"):
                    return result
            return {"ok": True, "message": L(f"Stopped {label} ({killed} process{'es' if killed != 1 else ''}).",
                                             f"{label} detenido ({killed} proceso{'s' if killed != 1 else ''}).")}

        _disabled_flag(name).unlink(missing_ok=True)
        ok, how = _start_worker(name)
        if how == "starting":
            return {"ok": True}
        if ok:
            return {"ok": True, "message": L(f"{label} is running.", f"{label} está en marcha.")}
        return {
            "ok": False,
            "message": L(f"Couldn't start {label}. Press 'Install / Repair' at the bottom, then try again.",
                         f"No se pudo iniciar {label}. Pulsa 'Instalar / Reparar' abajo y vuelve a intentarlo."),
        }

    def set_spyhop_on(self, on: bool) -> dict:
        """The master switch. Off: OpenCode goes back to its normal connection (no proxy, no IP changes, no
        automatic 'continue'); both workers stop and stay stopped across restarts. On: put back what was on."""
        from spyhop_common import OFF_FILE, is_spyhop_off
        if not self._action_lock.acquire(blocking=False):
            return {"ok": False, "message": L("Another setup action is in progress.", "Ya hay otro ajuste en marcha.")}
        try:
            if not on:
                if not is_spyhop_off():
                    was = {name: not _disabled_flag(name).is_file() for name in ("keeper", "guard")}
                    ensure_dirs()
                    OFF_FILE.write_text(json.dumps({"since": time.time(), "was_on": was}), encoding="utf-8")
                if self._fallback_proxy is not None:
                    self._fallback_proxy.shutdown()
                    self._fallback_proxy.server_close()
                    self._fallback_proxy = None
                self.toggle_worker("guard", False)
                result = self.toggle_worker("keeper", False)  # also takes OpenCode off the proxy
                if not result.get("ok"):
                    return {**result, "off": True}
                msg = L("spyhop is off. OpenCode now uses your normal connection, with your own IP. Chats that were "
                        "running restart once.",
                        "spyhop está apagado. OpenCode usa ahora tu conexión normal, con tu propia IP. Los chats que "
                        "estaban en marcha se reinician una vez.")
                if is_killswitch_installed():
                    msg += " " + L("The leak blocker is still on, so the OpenCode CLI can't connect: turn it off in Advanced.",
                                   "El bloqueo de fugas sigue activado, así que la CLI de OpenCode no puede conectarse: "
                                   "quítalo en Avanzado.")
                return {"ok": True, "off": True, "message": msg}

            if not is_spyhop_off():
                return {"ok": True, "off": False,
                        "message": L("spyhop is already on.", "spyhop ya está encendido.")}
            was = {"keeper": True, "guard": True}
            try:
                was.update(json.loads(OFF_FILE.read_text(encoding="utf-8")).get("was_on") or {})
            except Exception:
                pass
            OFF_FILE.unlink(missing_ok=True)
            workers_ok = True
            for name in ("keeper", "guard"):
                if was.get(name, True) and not self.toggle_worker(name, True).get("ok"):
                    workers_ok = False
            if was["keeper"]:
                if _port_open(SERVICE_PROXY_PORT) or self._ensure_proxy_active(wait=6.0):
                    result = self.toggle_desktop_service_proxy(True)
                    if not result.get("ok"):
                        return {**result, "off": False}
                else:
                    workers_ok = False
            self._refresh_egress_async(force=True)
            if not workers_ok:
                return {"ok": False, "message": L("spyhop is on, but part of it didn't start. Press Fix everything.",
                                                  "spyhop está encendido, pero una parte no ha arrancado. Pulsa "
                                                  "Arreglarlo todo.")}
            if not was["keeper"]:
                return {"ok": True, "off": False,
                        "message": L("spyhop is on. spyhop Keeper is still off.",
                                     "spyhop está encendido. spyhop Keeper sigue apagado.")}
            return {"ok": True, "off": False, "message": L("spyhop is on. OpenCode is protected again.",
                                                           "spyhop está encendido. OpenCode vuelve a estar protegido.")}
        finally:
            self._action_lock.release()

    def toggle_desktop_service_proxy(self, enable: bool) -> dict:
        """Wire OpenCode's service.json AND verify/repair the running service's real process environment."""
        proxy_url = f"http://127.0.0.1:{SERVICE_PROXY_PORT}"

        # 1. If enabling, ensure the keeper (or this window) hosts the local proxy port.
        if enable:
            if not _port_open(SERVICE_PROXY_PORT):
                self.toggle_worker("keeper", True)
                self._ensure_proxy_active(wait=6.0)
            if not _port_open(SERVICE_PROXY_PORT):
                return {
                    "ok": False,
                    "message": L("The background proxy couldn't start, so OpenCode was left on its normal connection. "
                                 "Press 'Install / Repair' and try again.",
                                 "El proxy en segundo plano no pudo arrancar, así que OpenCode se ha quedado con su "
                                 "conexión normal. Pulsa 'Instalar / Reparar' y vuelve a intentarlo."),
                }

        # 2. Apply service.json atomically (schema-checked, backed up if damaged), then restart the running
        #    service if needed and verify via its live environment that it really uses/doesn't use spyhop.
        try:
            res = opencode_service.ensure_wired(enable, SERVICE_PROXY_PORT, start_if_stopped=True, reason="app")
        except Exception as exc:
            res = {"ok": False, "wired": False, "verified": False, "enabled": bool(enable),
                   "action": "failed", "error": str(exc), "reasons": [], "running": None}
        _memo_clear("ocsvc")
        _oc_service_cache["at"] = 0.0

        if res.get("ok"):
            svc = res.get("service") or {}
            if enable:
                if res.get("running") and res.get("verified"):
                    msg = L(
                        f"OpenCode is using spyhop ({proxy_url}). Its background service (PID {svc.get('pid')}, "
                        f"version {svc.get('version') or '?'}) was verified using the proxy.",
                        f"OpenCode usa spyhop ({proxy_url}). Se ha verificado que su servicio de fondo "
                        f"(PID {svc.get('pid')}, versión {svc.get('version') or '?'}) usa el proxy.",
                    )
                elif res.get("running") is False:
                    msg = L(
                        f"OpenCode is set to use spyhop ({proxy_url}). Its background service isn't running; "
                        "it will use the proxy when it starts.",
                        f"OpenCode está configurado para usar spyhop ({proxy_url}). Su servicio de fondo no está "
                        "en marcha; usará el proxy cuando arranque.",
                    )
                else:
                    msg = res.get("note") or L(f"OpenCode is set to use spyhop ({proxy_url}).",
                                               f"OpenCode está configurado para usar spyhop ({proxy_url}).")
            else:
                if res.get("running") and res.get("verified"):
                    msg = L("OpenCode is back on its normal connection.",
                            "OpenCode vuelve a usar su conexión normal.")
                else:
                    msg = res.get("note") or L("OpenCode is back on its normal connection.",
                                               "OpenCode vuelve a usar su conexión normal.")
            res["message"] = msg
            return res

        detail = res.get("error") or "; ".join(res.get("reasons") or []) or L("unknown error", "error desconocido")
        if enable:
            msg = L(f"OpenCode's background service couldn't be verified as using spyhop: {detail}",
                    f"No se pudo verificar que el servicio de fondo de OpenCode use spyhop: {detail}")
        else:
            msg = L(f"OpenCode's background service couldn't be taken off spyhop: {detail}",
                    f"No se pudo quitar spyhop del servicio de fondo de OpenCode: {detail}")
        res["message"] = msg
        return res

    def toggle_autostart(self, enable: bool) -> dict:
        _memo_clear("task:")
        if sys.platform != "win32":
            folder = _xdg_autostart_dir()
            folder.mkdir(parents=True, exist_ok=True)
            if enable:
                _deploy_scripts_and_shims()
                for name in _WORKERS:
                    tn = _WORKERS[name][1]
                    shim = BIN_DIR / f"spyhop-{name}"
                    try:
                        (folder / f"{tn}.desktop").write_text(
                            _xdg_desktop_entry(tn, f'"{shim}"'), encoding="utf-8")
                    except Exception as exc:
                        return {"ok": False, "message": L(f"Couldn't set up the sign-in entries: {exc}",
                                                          f"No se pudieron crear las entradas de inicio de sesión: {exc}")}
                return {"ok": True, "message": L("Protection now starts by itself when you sign in.",
                                                 "La protección ahora se activa sola al iniciar sesión.")}
            for name in _WORKERS:
                try:
                    (folder / f"{_WORKERS[name][1]}.desktop").unlink(missing_ok=True)
                except Exception:
                    pass
            return {"ok": True, "message": L("Protection no longer starts when you sign in.",
                                             "La protección ya no se activa al iniciar sesión.")}

        if not enable:
            for tn in (TASK_KEEPER, TASK_GUARD):
                run_hidden(["schtasks", "/Delete", "/TN", tn, "/F"], timeout=8.0)
            _memo_clear("task:")
            return {"ok": True, "message": L("Protection no longer starts when you sign in.",
                                             "La protección ya no se activa al iniciar sesión.")}

        _deploy_scripts_and_shims()
        for name in _WORKERS:
            tn = _WORKERS[name][1]
            exe, arguments = _worker_task_action(name)
            ok, detail = register_logon_task(tn, exe, arguments)
            if not ok:
                return {"ok": False, "message": L(f"Couldn't set up the sign-in tasks: {detail}",
                                                  f"No se pudieron crear las tareas de inicio de sesión: {detail}")}
        _memo_clear("task:")
        return {"ok": True, "message": L("Protection now starts by itself when you sign in.",
                                         "La protección ahora se activa sola al iniciar sesión.")}

    def toggle_firewall(self, enable: bool) -> dict:
        _memo_clear("firewall")
        if sys.platform != "win32":
            return {"ok": False, "message": L(
                "The leak blocker firewall rule is only available on Windows. On Linux, WARP keeps "
                "OpenCode protected through the local proxy instead.",
                "La regla de firewall de bloqueo de fugas solo está disponible en Windows. En Linux, "
                "WARP mantiene OpenCode protegido mediante el proxy local.")}
        action = "install" if enable else "remove"
        if is_admin():
            ok, msg = install_killswitch() if enable else remove_killswitch()
            return {"ok": ok, "message": msg}

        py = shutil.which("python.exe")
        if py and "WindowsApps" not in py and (SCRIPTS_DIR / "spyhop_firewall.py").is_file():
            exe, params = py, f'"{SCRIPTS_DIR / "spyhop_firewall.py"}" {action}'
        else:
            exe, params = sys.executable, f"--firewall {action}"

        rc = _shell_execute_fresh("runas", exe, params, None, 0)
        if rc <= 32:
            return {"ok": False, "message": L("Windows didn't give administrator permission (the prompt was declined).",
                                              "Windows no dio permiso de administrador (se rechazó la ventana).")}
        for _ in range(12):
            time.sleep(0.35)
            if is_killswitch_installed() == enable:
                break
        state_ok = is_killswitch_installed() == enable
        return {
            "ok": state_ok,
            "message": (
                L("Leak blocker is on: the OpenCode CLI can't skip spyhop anymore.",
                  "Bloqueo de fugas activado: la CLI de OpenCode ya no puede saltarse spyhop.")
                if enable and state_ok
                else L("Leak blocker is off.", "Bloqueo de fugas desactivado.")
                if not enable and state_ok
                else L("Firewall change sent; refresh in a moment.",
                       "Cambio del firewall enviado; recarga en un momento.")
            ),
        }

    def _is_auto_resume_active(self) -> bool:
        try:
            from auto_resume import is_auto_resume_enabled
            return is_auto_resume_enabled()
        except Exception:
            return True

    def toggle_auto_resume(self, enable: bool) -> dict:
        try:
            from auto_resume import set_auto_resume
            set_auto_resume(enable)
            return {
                "ok": True,
                "message": (
                    L("Auto-continue is on: spyhop sends 'continue' for you after it switches to a new IP.",
                      "Seguir solo está activado: spyhop envía 'continue' por ti después de cambiar de IP.")
                    if enable
                    else L("Auto-continue is off.", "Seguir solo está desactivado.")
                ),
            }
        except Exception as exc:
            return {"ok": False, "message": L(f"Couldn't change auto-continue: {exc}",
                                              f"No se pudo cambiar seguir solo: {exc}")}

    def toggle_strict_mode(self, enable: bool) -> dict:
        ensure_dirs()
        flag = LANE_DIR / "strict_proxy.flag"
        if enable:
            flag.write_text("1\n", encoding="utf-8")
            return {"ok": True, "message": L("Strict mode is on: OpenCode only connects through the protected connection.",
                                             "Modo estricto activado: OpenCode solo se conecta por la conexión protegida.")}
        flag.unlink(missing_ok=True)
        return {"ok": True, "message": L("Strict mode is off: OpenCode keeps working if the protected connection drops.",
                                         "Modo estricto desactivado: OpenCode sigue funcionando si se cae la conexión protegida.")}

    def auto_heal_endpoint(self) -> dict:
        try:
            from clean_endpoint import auto_heal_warp_endpoint
            ok, msg = auto_heal_warp_endpoint()
            if ok:
                self._refresh_egress_async(force=True)
            return {"ok": ok, "message": msg}
        except Exception as exc:
            return {"ok": False, "message": L(f"Couldn't pick the fastest entry point: {exc}",
                                              f"No se pudo elegir el punto de entrada más rápido: {exc}")}

    def _warp_path_ok(self, wb: str) -> bool:
        """Check with a real request that traffic goes through WARP; reconnect up to twice if it leaks."""
        try:
            from spyhop_common import record_warp_path, trace_warp_path
        except Exception:
            return True
        for attempt in range(3):
            info = trace_warp_path(timeout=6.0)
            if info:
                record_warp_path(info)
            if info.get("warp") != "off":
                return True   # on/plus, or no answer (the other health checks cover "no internet")
            if attempt == 2:
                break
            run_warp(["disconnect"], warp_bin=wb)
            time.sleep(1.0)
            run_warp(["connect"], warp_bin=wb)
            for _ in range(10):
                time.sleep(1.0)
                if warp_status(wb)[0]:
                    break
        return False

    def repair_warp_connection(self) -> dict:
        """Purges stale cryptographic keys, resets endpoint overrides, and auto-repairs MITM errors.

        Uses the shared serialized WARP helper so concurrent repairs from the keeper and app can't
        trample each other; in App-Only (isolated) scope port 40000 must answer before traffic is
        trusted."""
        wb = find_warp_cli()
        if not wb:
            return {"ok": False, "message": L("Cloudflare WARP isn't installed (warp-cli.exe not found).",
                                              "Cloudflare WARP no está instalado (no se encuentra warp-cli.exe).")}
        try:
            scope = current_warp_scope()
            scope_name = L("only OpenCode", "solo OpenCode") if scope == "isolated" else L("whole PC", "todo el PC")
            log_path = DEST_DIR / "logs" / "warp_startup.log"

            # Phase 1: serialized disconnect + endpoint reset + key rotation + mode/protocol + connect.
            # force_repair skips throttles because the user pressed Repair explicitly.
            ok, detail = ensure_warp_connection(wb, scope, timeout=40.0, force_repair=True)
            try:
                append_log(log_path, f"repair: {'ok' if ok else 'failed'} ({scope}) — {detail}")
            except Exception:
                pass
            connected, _, raw = warp_status(wb)
            raw_low = f"{raw or ''} {detail or ''}".lower()

            if ok or connected:
                if scope == "isolated" and "full-tunnel" not in detail and not warp_proxy_ready(1.0):
                    return {"ok": False, "message": L(
                        "WARP says it's connected, but its local proxy (port 40000) isn't answering yet. "
                        "Wait a few seconds and press Repair again.",
                        "WARP dice que está conectado, pero su proxy local (puerto 40000) aún no responde. "
                        "Espera unos segundos y pulsa Reparar otra vez.")}
                # "Connected" isn't enough: WARP can say that while sending traffic out with the real IP.
                if not self._warp_path_ok(wb):
                    return {"ok": False, "message": L(
                        "WARP says it's connected, but traffic still leaves with your own IP. spyhop keeps "
                        "OpenCode blocked so your IP isn't used. Quit Cloudflare WARP from the tray and open "
                        "it again, then press Repair once more.",
                        "WARP dice que está conectado, pero el tráfico sigue saliendo con tu propia IP. spyhop "
                        "mantiene OpenCode bloqueado para que no se use tu IP. Cierra Cloudflare WARP desde la "
                        "bandeja, vuelve a abrirlo y pulsa Reparar otra vez.")}
                self._refresh_egress_async(force=True)
                if "registered" in str(detail).lower():
                    return {"ok": True, "message": L(f"WARP was reset and is connected again ({scope_name}).",
                                                     f"WARP se ha reiniciado y vuelve a estar conectado ({scope_name}).")}
                return {"ok": True, "message": L(f"WARP repaired. Traffic goes through Cloudflare again ({scope_name}).",
                                                 f"WARP reparado. El tráfico vuelve a pasar por Cloudflare ({scope_name}).")}

            # Phase 2: re-register only if registration is missing/corrupted or blocked by MITM.
            if any(needle in raw_low for needle in ("registration missing", "not registered", "mitm")):
                run_warp(["disconnect"], warp_bin=wb)
                run_warp(["registration", "delete"], warp_bin=wb)
                run_warp(["registration", "new"], warp_bin=wb)
                try:
                    ensure_warp_protocol(preferred_warp_protocol(scope), warp_bin=wb)
                except Exception:
                    pass
                apply_warp_mode(scope, warp_bin=wb)
                ok2, detail2 = ensure_warp_connection(wb, scope, timeout=30.0, allow_register=False)
                connected2, _, _ = warp_status(wb)
                try:
                    append_log(log_path, f"repair-register: {'ok' if (ok2 or connected2) else 'failed'} "
                                         f"({scope}) — {detail2}")
                except Exception:
                    pass
                if (ok2 or connected2) and (scope != "isolated" or warp_proxy_ready(1.0)) \
                        and self._warp_path_ok(wb):
                    self._refresh_egress_async(force=True)
                    return {"ok": True, "message": L(f"WARP was reset and is connected again ({scope_name}).",
                                                     f"WARP se ha reiniciado y vuelve a estar conectado ({scope_name}).")}

            return {"ok": True, "message": L("WARP was reset. It's reconnecting in the background…",
                                             "WARP se ha reiniciado. Se está reconectando en segundo plano…")}
        except Exception as exc:
            return {"ok": False, "message": L(f"Repair failed: {exc}", f"La reparación falló: {exc}")}

    def reroll_edge(self) -> dict:
        ensure_dirs()
        (LANE_DIR / "edge_override.txt").write_text("auto\n", encoding="utf-8")
        (LANE_DIR / "edge_reroll").write_text(str(time.time()), encoding="utf-8")
        time.sleep(1.7)
        edge = ""
        if (LANE_DIR / "last_edge.txt").is_file():
            edge = (LANE_DIR / "last_edge.txt").read_text(encoding="utf-8").strip()
        return {"ok": True, "message": L(f"Switched OpenCode server: {edge or 'on the next request'}",
                                         f"Servidor de OpenCode cambiado: {edge or 'en la próxima petición'}")}

    def set_edge_override(self, edge: str) -> dict:
        ensure_dirs()
        clean = edge.strip() or "auto"
        (LANE_DIR / "edge_override.txt").write_text(clean + "\n", encoding="utf-8")
        time.sleep(1.6)
        shown = clean if clean != "auto" else L("automatic", "automático")
        return {"ok": True, "message": L(f"OpenCode server: {shown}", f"Servidor de OpenCode: {shown}")}

    def refresh_edge_pool(self) -> dict:
        pool = fetch_opencode_aaaa_pool()
        self._edge_pool = pool
        return {"ok": True, "pool": pool, "message": L(f"Found {len(pool)} opencode.ai servers.",
                                                       f"Encontrados {len(pool)} servidores de opencode.ai.")}

    def deep_reset_identity(self) -> dict:
        """Deep clean transient caches & rotate network identity without touching user chats/sessions."""
        import shutil, tempfile

        cleared: list[str] = []

        # Clear transient client caches only (never touch opencode.db or user chat sessions!)
        base_dir = Path.home() / ".local" / "share" / "opencode"
        if base_dir.is_dir():
            for item_name in ("storage", "olliecode-fingerprint.json"):
                target = base_dir / item_name
                if target.is_file():
                    try:
                        target.unlink(missing_ok=True)
                        cleared.append(item_name)
                    except Exception:
                        pass
                elif target.is_dir():
                    try:
                        shutil.rmtree(target, ignore_errors=True)
                        cleared.append(item_name)
                    except Exception:
                        pass

        for extra_cache in [
            Path.home() / ".cache" / "opencode",
            Path.home() / ".local" / "state" / "opencode",
            Path(os.environ.get("LOCALAPPDATA", "")) / "opencode" / "cache" if os.environ.get("LOCALAPPDATA") else None,
            Path(tempfile.gettempdir()) / "opencode",
        ]:
            if extra_cache and extra_cache.is_dir():
                try:
                    shutil.rmtree(extra_cache, ignore_errors=True)
                    cleared.append(extra_cache.name)
                except Exception:
                    pass

        # Clear client-side rate limit lockouts from drafts.sqlite
        fl_cleared = clear_opencode_free_limit()
        if fl_cleared > 0:
            cleared.append(f"{fl_cleared} limit entries")

        # Clear guard blacklist and reset edge override
        self.clear_blacklist()
        self.set_edge_override("auto")
        self.repair_warp_connection()

        rot_msg = ""
        try:
            from proxy_chain import get_egress_config
            mode = get_egress_config().get("mode", "warp")
            if mode == "tor":
                rot_msg = self.rotate_tor_circuit()["message"]
            elif mode == "custom":
                from proxy_chain import rotate_custom_proxy
                _, rot_msg = rotate_custom_proxy()
            elif mode in ("warp", "clean"):
                rot_msg = self.hop_now()["message"]
        except Exception as exc:
            rot_msg = L(f"Note about the new IP: {exc}", f"Nota sobre la IP nueva: {exc}")

        return {
            "ok": True,
            "message": L(f"Deep reset done. Cleared: {', '.join(cleared) or 'nothing to clear'}. Your chats are kept. {rot_msg}",
                         f"Reinicio a fondo hecho. Borrado: {', '.join(cleared) or 'nada que borrar'}. "
                         f"Tus chats se conservan. {rot_msg}"),
        }

    def clear_blacklist(self) -> dict:
        if not GUARD_STATE_FILE.is_file():
            return {"ok": True, "message": L("The used-IP list was already empty.", "La lista de IPs usadas ya estaba vacía.")}
        try:
            st = json.loads(GUARD_STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            st = {}
        st["blacklist"] = []
        GUARD_STATE_FILE.write_text(json.dumps(st), encoding="utf-8")
        return {"ok": True, "message": L("Used-IP list cleared.", "Lista de IPs usadas borrada.")}

    def _brand_pending_cached(self) -> bool:
        """desktop_brand.pending(), checked at most once a minute (it reads OpenCode's app.asar header)."""
        now = time.time()
        cached = getattr(self, "_brand_pending", None)
        if cached and now - cached[0] < 60:
            return cached[1]
        try:
            import desktop_brand
            val = bool(desktop_brand.pending())
        except Exception:
            val = False
        self._brand_pending = (now, val)
        return val

    def restart_opencode_desktop(self) -> dict:
        """Close OpenCode Desktop, put spyhop's changes in (desktop_brand.sync) and open it again, protected.

        The chats live in OpenCode's own database, so closing the window keeps them. A polite close first (like the
        X button), then a forced one for anything still open after a few seconds.
        """
        try:
            import psutil
            import desktop_brand
            d = desktop_brand.desktop_dir()
            if not d:
                return {"ok": False, "message": L("OpenCode Desktop isn't installed.", "OpenCode Desktop no está instalado.")}
            exe = str(d / "OpenCode.exe").lower()

            def procs() -> list:
                out = []
                for p in psutil.process_iter(["name", "exe"]):
                    try:
                        if (p.info.get("name") or "").lower() == "opencode.exe" and (p.info.get("exe") or "").lower() == exe:
                            out.append(p)
                    except Exception:
                        pass
                return out

            running = procs()
            if running:
                no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                for p in running:
                    try:  # without /F, taskkill asks the window to close, like pressing X
                        subprocess.run(["taskkill", "/PID", str(p.pid)], capture_output=True, timeout=10,
                                       creationflags=no_window)
                    except Exception:
                        pass
                _gone, alive = psutil.wait_procs(running, timeout=8)
                for p in alive:
                    try:
                        p.kill()
                    except Exception:
                        pass
                psutil.wait_procs(alive, timeout=5)
            if desktop_brand.desktop_running():
                return {"ok": False, "message": L("OpenCode didn't close. Close it yourself and spyhop finishes "
                                                  "within a couple of minutes.",
                                                  "OpenCode no se ha cerrado. Ciérralo tú y spyhop termina en un "
                                                  "par de minutos.")}
            desktop_brand.sync()
            self._brand_pending = None
            still = desktop_brand.status()
            res = self.launch_desktop()
            if not res.get("ok"):
                return res
            if still.get("extras") is False and desktop_brand.extras_setting_enabled():
                return {"ok": True, "message": L("OpenCode is opening again, but spyhop couldn't add its changes. "
                                                 "Use Report a problem so we can look at it.",
                                                 "OpenCode se está abriendo otra vez, pero spyhop no ha podido poner "
                                                 "sus cambios. Usa Informar de un problema para que lo miremos.")}
            return {"ok": True, "message": L("Done. OpenCode is opening again with spyhop's changes.",
                                             "Hecho. OpenCode se está abriendo otra vez con los cambios de spyhop.")}
        except Exception as exc:
            return {"ok": False, "message": L(f"Couldn't restart OpenCode: {exc}", f"No se pudo reiniciar OpenCode: {exc}")}

    def launch_desktop(self) -> dict:
        desktop = find_opencode_desktop()
        if not desktop:
            return {"ok": False, "message": L("OpenCode Desktop isn't installed (OpenCode.exe not found).",
                                              "OpenCode Desktop no está instalado (no se encuentra OpenCode.exe).")}

        # Clear any client-side rate limit lockouts
        clear_opencode_free_limit()

        from spyhop_common import is_spyhop_off
        if is_spyhop_off():   # master switch off: open it as it is, on the normal connection
            try:
                if sys.platform == "win32" and hasattr(os, "startfile"):
                    os.startfile(desktop)
                else:
                    subprocess.Popen([desktop], close_fds=True)
            except Exception as exc:
                return {"ok": False, "message": L(f"Couldn't open OpenCode Desktop: {exc}",
                                                  f"No se pudo abrir OpenCode Desktop: {exc}")}
            return {"ok": True, "message": L("OpenCode Desktop is opening on your normal connection (spyhop is off).",
                                             "OpenCode Desktop se está abriendo con tu conexión normal (spyhop está apagado).")}

        if not _port_open(SERVICE_PROXY_PORT):
            self.toggle_worker("keeper", True)
            self._ensure_proxy_active(wait=6.0)
        wire = self.toggle_desktop_service_proxy(True)
        if not _port_open(SERVICE_PROXY_PORT):
            return {"ok": False, "message": wire.get("message") or L(
                "The background proxy couldn't start, so OpenCode wasn't opened.",
                "El proxy en segundo plano no pudo arrancar, así que OpenCode no se ha abierto.")}

        # OpenCode v2 Desktop spawns its background service from Desktop's own process.env and ignores
        # service.json's env map, so Desktop itself must always be started with the proxy environment.
        env = _fresh_pyinstaller_env()
        proxy_url = f"http://127.0.0.1:{SERVICE_PROXY_PORT}"
        for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            env[k] = proxy_url
        for k in ("NO_PROXY", "no_proxy"):
            env[k] = "127.0.0.1,localhost,::1"
        args = [desktop, f"--proxy-server={proxy_url}", "--proxy-bypass-list=127.0.0.1;localhost;::1;*.local"]
        try:
            if sys.platform == "win32":
                subprocess.Popen(args, env=env, creationflags=DETACHED_PROCESS, close_fds=False)
            else:
                subprocess.Popen(args, env=env, close_fds=True)
        except Exception as exc:
            return {"ok": False, "message": L(f"Couldn't open OpenCode Desktop: {exc}",
                                              f"No se pudo abrir OpenCode Desktop: {exc}")}
        if wire.get("ok"):
            return {"ok": True, "message": L("OpenCode Desktop is opening, already protected.",
                                             "OpenCode Desktop se está abriendo, ya protegido.")}
        return {
            "ok": True,
            "message": L(
                "OpenCode Desktop is opening through spyhop's proxy, but spyhop couldn't verify its background "
                f"service: {wire.get('message') or 'unknown error'}",
                "OpenCode Desktop se está abriendo a través del proxy de spyhop, pero spyhop no pudo verificar su "
                f"servicio de fondo: {wire.get('message') or 'error desconocido'}",
            ),
        }

    def fix_opencode_service(self) -> dict:
        """Restart OpenCode's background service cleanly (never kills Desktop or unrelated programs)."""
        fl_cleared = clear_opencode_free_limit()
        proxy_open = _port_open(SERVICE_PROXY_PORT)
        from spyhop_common import is_spyhop_off
        if is_spyhop_off():
            res = self.toggle_desktop_service_proxy(False)
        elif proxy_open:
            res = self.toggle_desktop_service_proxy(True)
        else:
            self.toggle_worker("keeper", True)
            self._ensure_proxy_active(wait=6.0)
            res = self.toggle_desktop_service_proxy(True)
        _memo_clear("ocsvc")
        if not res.get("ok"):
            return {"ok": False, "message": res.get("message") or L(
                "OpenCode's background service couldn't be repaired.",
                "No se pudo reparar el servicio de fondo de OpenCode.")}
        extra = L(f", cleared {fl_cleared} limit entries", f", {fl_cleared} avisos de límite borrados") if fl_cleared > 0 else ""
        svc = res.get("service") or {}
        if res.get("running") and res.get("verified"):
            msg = L(f"Background service restarted (PID {svc.get('pid')}{extra}) and verified using spyhop. Ready to open OpenCode.",
                    f"Servicio de fondo reiniciado (PID {svc.get('pid')}{extra}) y verificado usando spyhop. Listo para abrir OpenCode.")
        else:
            msg = L(f"OpenCode's service settings are wired{extra}. Ready to open OpenCode.",
                    f"Los ajustes del servicio de OpenCode están configurados{extra}. Listo para abrir OpenCode.")
        return {"ok": True, "message": msg, "result": res}

    def launch_cli(self) -> dict:
        _deploy_scripts_and_shims()
        shim = BIN_DIR / ("opencode.cmd" if sys.platform == "win32" else "opencode")
        if not shim.is_file():
            return {"ok": False, "message": L("The 'opencode' command isn't ready yet; press Install / Repair first.",
                                              "El comando 'opencode' aún no está listo; pulsa Instalar / Reparar primero.")}
        cli = find_opencode_cli()
        if not cli:
            return {"ok": False, "message": L("OpenCode CLI not found. Install OpenCode from https://opencode.ai/download "
                                              "and press Launch OpenCode CLI again.",
                                              "No se encuentra la CLI de OpenCode. Instala OpenCode desde "
                                              "https://opencode.ai/download y vuelve a pulsar Launch OpenCode CLI.")}
        from spyhop_common import is_spyhop_off
        warn = ""
        if not is_spyhop_off():
            if not _port_open(SERVICE_PROXY_PORT):
                self.toggle_worker("keeper", True)
                self._ensure_proxy_active(wait=4.0)
            try:
                res = opencode_service.ensure_wired(True, SERVICE_PROXY_PORT, start_if_stopped=False, reason="launch_cli")
                _memo_clear("ocsvc")
                _oc_service_cache["at"] = 0.0
                if not (res.get("ok") and res.get("wired")):
                    warn = " " + L(
                        f"Note: spyhop couldn't verify OpenCode's shared background service ({res.get('error') or 'unknown'}).",
                        f"Nota: spyhop no pudo verificar el servicio de fondo compartido de OpenCode ({res.get('error') or 'desconocido'}).")
            except Exception as exc:
                warn = " " + L(f"Note: spyhop couldn't check OpenCode's shared background service ({exc}).",
                               f"Nota: spyhop no pudo comprobar el servicio de fondo compartido de OpenCode ({exc}).")
        env = _fresh_pyinstaller_env()
        # A TUI started from spyhop is its own OpenCode process, not part of whatever terminal launched spyhop.
        for key in ("OPENCODE", "OPENCODE_SESSION_ID", "OPENCODE_SESSION", "OPENCODE_TERMINAL",
                    "SPYHOP_SESSION_ID", "SPYHOP_AGENT_ID"):
            env.pop(key, None)
        if sys.platform != "win32":
            term = next((shutil.which(t) for t in ("x-terminal-emulator", "gnome-terminal", "konsole",
                                                   "xfce4-terminal", "xterm") if shutil.which(t)), None)
            try:
                if term:
                    base = os.path.basename(term)
                    args = [term, "--", str(shim)] if base == "gnome-terminal" else [term, "-e", str(shim)]
                    subprocess.Popen(args, env=env, close_fds=True, start_new_session=True)
                else:
                    subprocess.Popen([str(shim)], env=env, close_fds=True, start_new_session=True)
            except Exception as exc:
                return {"ok": False, "message": L(f"Couldn't open a terminal with OpenCode: {exc}",
                                                  f"No se pudo abrir una terminal con OpenCode: {exc}")}
            return {"ok": True, "message": L("Opened a terminal with OpenCode, already protected.",
                                             "Se ha abierto una terminal con OpenCode, ya protegido.") + warn}
        wt = shutil.which("wt.exe")
        use_close_fds = False if sys.platform == "win32" else True
        # /c, never /k: the console belongs to the TUI, so it goes away when the TUI does.
        # With /k every launch left one empty terminal behind. /d skips cmd AutoRun scripts.
        if wt:
            try:
                subprocess.Popen([wt, "cmd.exe", "/d", "/c", str(shim)], env=env, close_fds=use_close_fds)
            except OSError:
                wt = None
        if not wt:
            try:
                subprocess.Popen(
                    ["cmd.exe", "/d", "/c", str(shim)],
                    env=env,
                    shell=False,
                    close_fds=use_close_fds,
                    creationflags=0x00000010,  # CREATE_NEW_CONSOLE: the CLI needs a real console to own
                )
            except Exception as exc:
                return {"ok": False, "message": L(f"Couldn't open a terminal with OpenCode: {exc}",
                                                  f"No se pudo abrir una terminal con OpenCode: {exc}")}
        return {"ok": True, "message": L("Opened a terminal with OpenCode, already protected.",
                                         "Se ha abierto una terminal con OpenCode, ya protegido.") + warn}

    def install_or_repair(self) -> dict:
        if not self._action_lock.acquire(blocking=False):
            return {"ok": False, "message": L("Another setup action is in progress.", "Ya hay otro ajuste en marcha.")}
        try:
            # Fresh PC: download/install missing pinned tools automatically instead of giving up.
            if not find_warp_cli() or not find_opencode_cli():
                deps_res = _ensure_dependencies()
                try:
                    import deps
                    line = deps.summary_line(deps_res)
                    if line:
                        append_log(DEST_DIR / "logs" / "deps.log", f"install/repair: {line}")
                except Exception:
                    pass
            if not find_warp_cli():
                return {"ok": False, "message": L("Cloudflare WARP (warp-cli.exe) not found. Install WARP from https://1.1.1.1/ "
                                                  "and press Install / Repair again.",
                                                  "No se encuentra Cloudflare WARP (warp-cli.exe). Instala WARP desde "
                                                  "https://1.1.1.1/ y vuelve a pulsar Instalar / Reparar.")}
            if not find_opencode_cli():
                return {"ok": False, "message": L("OpenCode CLI not found. Install OpenCode from https://opencode.ai/download "
                                                  "and press Install / Repair again.",
                                                  "No se encuentra la CLI de OpenCode. Instala OpenCode desde "
                                                  "https://opencode.ai/download y vuelve a pulsar Instalar / Reparar.")}
            _deploy_scripts_and_shims()
            from spyhop_common import OFF_FILE
            OFF_FILE.unlink(missing_ok=True)   # Install / Repair turns everything on, the master switch included
            _update_user_path(True)
            self.toggle_autostart(True)
            self.toggle_worker("keeper", True)
            self.toggle_worker("guard", True)
            self.warp_connect()
            wire = self.toggle_desktop_service_proxy(True)
            self._refresh_egress_async(force=True)
            if not wire.get("ok"):
                return {"ok": False, "message": L(
                    f"spyhop is installed, but OpenCode's background service couldn't be wired: {wire.get('message') or 'unknown error'}",
                    f"spyhop está instalado, pero no se pudo configurar el servicio de fondo de OpenCode: {wire.get('message') or 'error desconocido'}")}
            return {"ok": True, "message": L("Everything is in place: background protection, startup, the 'opencode' "
                                             "command and OpenCode Desktop's connection.",
                                             "Todo está en su sitio: protección en segundo plano, inicio, el comando "
                                             "'opencode' y la conexión de OpenCode Desktop.")}
        finally:
            self._action_lock.release()

    def uninstall_all(self) -> dict:
        if not self._action_lock.acquire(blocking=False):
            return {"ok": False, "message": L("Another setup action is in progress.", "Ya hay otro ajuste en marcha.")}
        try:
            try:
                import desktop_brand
                from spyhop_tray import save_setting
                save_setting(desktop_brand.BANNER_KEY, False)
                save_setting(desktop_brand.EXTRAS_KEY, False)
                st = desktop_brand.status()
                if st.get("patched") or st.get("banner_hidden"):
                    ok, _msg = desktop_brand.restore_all()
                    if not ok:
                        return {"ok": False, "message": L("Close OpenCode Desktop first, then uninstall again "
                                                          "(spyhop needs to put OpenCode's start screen back).",
                                                          "Cierra primero OpenCode Desktop y vuelve a desinstalar "
                                                          "(spyhop tiene que dejar como estaba la pantalla de inicio de OpenCode).")}
            except Exception:
                pass
            try:
                from spyhop_tray import set_autostart as _set_tray_autostart
                _set_tray_autostart(False)
            except Exception:
                pass
            self.toggle_autostart(False)
            self.toggle_worker("guard", False)
            self.toggle_worker("keeper", False)
            self.toggle_desktop_service_proxy(False)
            if is_killswitch_installed():
                self.toggle_firewall(False)
            _update_user_path(False)
            warp = find_warp_cli()
            if warp:
                run_warp(["disconnect"], warp_bin=warp)
            if DEST_DIR.is_dir():
                shutil.rmtree(DEST_DIR, ignore_errors=True)
            with self._egress_lock:
                self._egress_v6 = ""
            return {"ok": True, "message": L("spyhop was uninstalled. OpenCode is back to normal.",
                                             "spyhop se ha desinstalado. OpenCode vuelve a estar como antes.")}
        finally:
            self._action_lock.release()

    def open_logs_folder(self) -> dict:
        """The data folder (settings, guard/keeper logs). Kept under this name: the Setup button calls it."""
        try:
            _open_folder_path(DEST_DIR)
        except Exception as exc:
            return {"ok": False, "message": L(f"Couldn't open the data folder: {exc}",
                                              f"No se pudo abrir la carpeta de datos: {exc}")}
        return {"ok": True, "message": L(f"Opened {DEST_DIR}", f"Abierto {DEST_DIR}")}

    def open_logs_dir(self) -> dict:
        """%LOCALAPPDATA%\\spyhop\\logs: what support asks for, without anyone typing %LOCALAPPDATA%."""
        logs = DEST_DIR / "logs"
        try:
            _open_folder_path(logs)
        except Exception as exc:
            return {"ok": False, "message": L(f"Couldn't open the logs folder: {exc}",
                                              f"No se pudo abrir la carpeta de registros: {exc}")}
        return {"ok": True, "message": L("Opened the logs folder.", "Carpeta de registros abierta.")}

    def copy_text(self, text: str) -> dict:
        try:
            _clipboard_copy(text)
            return {"ok": True, "message": L(f"Copied: {text}", f"Copiado: {text}")}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    def open_external_url(self, url: str) -> dict:
        try:
            webbrowser.open(url)
            return {"ok": True, "url": url}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}



def _redirected_std_handle(which: int) -> int | None:
    """Return the Win32 std handle for stdout/stderr when the caller redirected it (pipe, file, NUL).

    A windowed exe (PyInstaller --noconsole) has no console of its own. When an editor, Switch
    Console or a shell pipeline starts it with captured output, the inherited handle points at a
    pipe/file instead of a console; attaching the parent console and writing to CONOUT$ would
    bypass that capture and the caller would see nothing. Returns None for a real console or an
    absent handle.
    """
    try:
        k32 = ctypes.windll.kernel32
        k32.GetStdHandle.restype = ctypes.c_void_p
        k32.GetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.GetConsoleMode.restype = ctypes.c_int
        k32.GetFileType.argtypes = [ctypes.c_void_p]
        k32.GetFileType.restype = ctypes.c_uint
        handle = k32.GetStdHandle(which)
        if not handle or handle == ctypes.c_void_p(-1).value:
            return None
        mode = ctypes.c_uint()
        if k32.GetConsoleMode(handle, ctypes.byref(mode)):
            return None  # a real console: CONOUT$ is the right destination
        if k32.GetFileType(handle) == 0:  # FILE_TYPE_UNKNOWN: no usable inherited handle
            return None
        return int(handle)
    except Exception:
        return None


def _open_redirected_stream(handle: int):
    try:
        import msvcrt

        fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_TEXT)
        return os.fdopen(fd, "w", encoding="utf-8", errors="replace", buffering=1)
    except Exception:
        return None


def _attach_parent_console() -> None:
    try:
        out_handle = _redirected_std_handle(-11)  # STD_OUTPUT_HANDLE
        err_handle = _redirected_std_handle(-12)  # STD_ERROR_HANDLE
        if out_handle is not None or err_handle is not None:
            # Keep the caller's redirected handles: the CLI child inherits them, and our own
            # messages have to reach the same pipe/file. Do not AttachConsole here.
            if out_handle is not None and sys.stdout is None:
                stream = _open_redirected_stream(out_handle)
                if stream is not None:
                    sys.stdout = stream
            if err_handle is not None and sys.stderr is None:
                stream = _open_redirected_stream(err_handle)
                if stream is not None:
                    sys.stderr = stream
            return
        k32 = ctypes.windll.kernel32
        k32.GetConsoleWindow.restype = ctypes.c_void_p
        if not k32.GetConsoleWindow():
            # This windowed exe is usually a grandchild of the console owner: the onefile
            # bootloader parent (or the outer launcher) has no console of its own, so
            # AttachConsole(ATTACH_PARENT_PROCESS) fails with ERROR_INVALID_HANDLE. Walk up
            # the process tree until we reach the console owner (cmd.exe / Windows Terminal).
            attached = bool(k32.AttachConsole(-1))
            if not attached:
                try:
                    import psutil
                    for parent in psutil.Process().parents():
                        if k32.AttachConsole(int(parent.pid)):
                            attached = True
                            break
                except Exception:
                    pass
            if not attached:
                return
        for attr, name, mode in (
            ("stdin", "CONIN$", "r"),
            ("stdout", "CONOUT$", "w"),
            ("stderr", "CONOUT$", "w"),
        ):
            try:
                setattr(sys, attr, open(name, mode, encoding="utf-8", errors="replace"))
            except Exception:
                pass
    except Exception:
        pass


def _run_cli_mode(argv: list[str]) -> int | None:
    if len(argv) >= 2 and argv[0] == "--worker":
        role = argv[1].lower()
        if role == "keeper":
            import warp_keeper
            return warp_keeper.main()
        if role == "guard":
            import zen_guard
            return zen_guard.main()
        if role == "exits":
            import agent_exits
            return agent_exits.run_daemon()
    if len(argv) >= 2 and argv[0] == "--firewall":
        ok, msg = install_killswitch() if argv[1] == "install" else remove_killswitch()
        print(msg)
        return 0 if ok else 1
    if argv and argv[0] == "--lane":
        _attach_parent_console()
        import zen_lane
        sys.argv = ["zen_lane.py", *argv[1:]]
        return zen_lane.main()
    if argv and argv[0] == "--hop":
        _attach_parent_console()
        import zen_hop
        return zen_hop.main()
    if argv and argv[0] == "--deploy":
        _attach_parent_console()
        try:
            info = _deploy_scripts_and_shims()
            try:
                _STAMP_FILE.write_text(_bundle_fingerprint(), encoding="utf-8")
            except Exception:
                pass
            try:
                _update_user_path(True)
            except Exception:
                pass
            print(f"scripts: {info['scripts_dir']}")
            print(f"bin: {info['bin_dir']}")
            print("deploy ok")
            return 0
        except Exception as exc:
            print(f"deploy failed: {exc}", file=sys.stderr)
            return 1
    if argv and argv[0] == "--doctor":
        _attach_parent_console()
        import doctor
        return doctor.main()
    if argv and argv[0] == "--selftest":
        _attach_parent_console()
        import tempfile
        import urllib.error
        import urllib.request

        import netguard  # noqa: F401
        import auto_resume  # noqa: F401
        import opencode_service
        import subagent_guard
        import zen_guard
        import zen_hop  # noqa: F401

        wall_line = (
            'timestamp=2026-12-09T11:08:44.251Z level=ERROR run=8da2ac3a message="Failed to drain Session" '
            'cause="AI.Error: Free usage limit reached" role=server sessionID=ses_da8fc55ffffepkgWUYv68ViW7v'
        )
        other_429 = 'timestamp=2026-12-09T11:08:44.251Z level=WARN message="retrying" status=429'
        checks = [
            ("loopback allowed", netguard.host_allowed("127.0.0.1")),
            ("ipify allowed", netguard.host_allowed("api64.ipify.org")),
            ("unknown host blocked", not netguard.host_allowed("tracker.example.com")),
            ("old cdn host blocked", not netguard.host_allowed("fonts.googleapis.com")),
            ("wall line detected", zen_guard._wall_hit(wall_line.lower())),
            ("unrelated 429 ignored", not zen_guard._wall_hit(other_429.lower())),
            ("subagent error notice parsed",
             subagent_guard._parse_synthetic({
                 "metadata": {"source": "subagent", "childID": "ses_x", "state": "error"},
                 "text": '<background-result kind="subagent" sessionID="ses_x" state="error" description="d">'
                         "Free usage limit reached.</background-result>",
             }).get("kind") == "error"),
        ]
        # Atomic state write + read back (app and guard both write this file).
        try:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td) / "state.json"
                save_json_atomic(p, {"hops": 7, "pending": {"ses_x": 1}})
                got = load_json(p, {})
                checks.append(("state.json atomic round-trip",
                               isinstance(got, dict) and got.get("hops") == 7))
        except Exception:
            checks.append(("state.json atomic round-trip", False))
        try:
            import agent_exits
            checks.append(("exits: session arg parser",
                           agent_exits.session_from_args(["--session", "ses_selftest"]) == "ses_selftest"))
            checks.append(("exits: disable override",
                           agent_exits.exits_active({"SPYHOP_EXITS_DISABLE": "1"}) is False))
            with tempfile.TemporaryDirectory() as td:
                old_data = os.environ.get("SPYHOP_EXITS_DATA")
                os.environ["SPYHOP_EXITS_DATA"] = td
                try:
                    checks.append(("exits: fresh state has no sessions",
                                   not agent_exits.has_session_exit("ses_selftest_none")))
                    checks.append(("exits: client API ready",
                                   callable(agent_exits.ensure_for_launch)
                                   and callable(agent_exits.shutdown_daemon)))
                finally:
                    if old_data is None:
                        os.environ.pop("SPYHOP_EXITS_DATA", None)
                    else:
                        os.environ["SPYHOP_EXITS_DATA"] = old_data
        except Exception as exc:
            checks.append((f"exits selftest ({exc})", False))
        try:
            import deps
            checks.append(("deps: pinned tool table",
                           bool(deps.WGCF_ASSETS.get(deps._platform_key()))
                           and callable(deps.ensure_all) and callable(deps.ensure_warp)
                           and callable(deps.ensure_opencode)))
            checks.append(("deps: summary text",
                           deps.summary_line({"x": (False, "missing")}) == "x: missing"))
        except Exception as exc:
            checks.append((f"deps selftest ({exc})", False))
        for svc_name, svc_ok, _svc_detail in opencode_service.selftest():
            checks.append((svc_name, svc_ok))
        try:
            urllib.request.urlopen("https://tracker.example.com/", timeout=3)
            checks.append(("live urlopen blocked", False))
        except urllib.error.URLError as exc:
            checks.append(("live urlopen blocked", "allowlist" in str(exc)))
        except Exception:
            checks.append(("live urlopen blocked", False))
        for name, ok in checks:
            print(f"[{'OK' if ok else 'FAIL'}] {name}")
        return 0 if all(ok for _, ok in checks) else 1
    return None


def _is_webview2_available() -> bool:
    """Check registry for installed Microsoft Edge WebView2 Runtime or Edge Canary/Beta/Dev."""
    if sys.platform != "win32":
        return True   # Linux/macOS use the system WebKit/WebView, not WebView2
    try:
        import winreg
        keys = (
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{56EB18F8-B008-4CBD-B6D2-8C97FE7E9062}"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{56EB18F8-B008-4CBD-B6D2-8C97FE7E9062}"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{56EB18F8-B008-4CBD-B6D2-8C97FE7E9062}"),
        )
        for hive, subkey in keys:
            try:
                with winreg.OpenKey(hive, subkey) as k:
                    val, _ = winreg.QueryValueEx(k, "pv")
                    if val and str(val).strip() not in ("0.0.0.0", "0"):
                        return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def _prompt_webview2_install() -> None:
    """Prompt user to download official Microsoft Edge WebView2 runtime if missing."""
    import webbrowser
    MB_YESNO = 0x00000004
    MB_ICONEXCLAMATION = 0x00000030
    IDYES = 6
    msg = L(
        "spyhop needs the Microsoft Edge WebView2 Runtime to show its window.\n\n"
        "It was not detected on this Windows installation (this commonly occurs on "
        "older Windows 10 versions or stripped/lite/gaming Windows editions).\n\n"
        "Would you like to open the official Microsoft WebView2 installer download page now?",
        "spyhop necesita Microsoft Edge WebView2 Runtime para mostrar su ventana.\n\n"
        "No se ha encontrado en este Windows (pasa a menudo en versiones antiguas de "
        "Windows 10 o en ediciones recortadas/lite/gaming).\n\n"
        "¿Quieres abrir ahora la página oficial de descarga de WebView2 de Microsoft?",
    )
    ans = 0
    if sys.platform == "win32":
        try:
            ans = ctypes.windll.user32.MessageBoxW(
                None,
                msg,
                L("spyhop — WebView2 needed", "spyhop — hace falta WebView2"),
                MB_YESNO | MB_ICONEXCLAMATION,
            )
        except Exception:
            ans = IDYES
    else:
        ans = IDYES
    if ans == IDYES:
        webbrowser.open("https://go.microsoft.com/fwlink/p/?LinkId=2124703")


def _load_ui_html() -> str:
    """Load index.html from bundle or adjacent filesystem paths."""
    candidates = (
        _BUNDLE / "src" / "ui" / "index.html",
        _BUNDLE / "windows" / "ui" / "index.html",
        _BUNDLE / "ui" / "index.html",
        Path(__file__).resolve().parent / "ui" / "index.html",
        Path(__file__).resolve().parent / "src" / "ui" / "index.html",
        Path(__file__).resolve().parent / "windows" / "ui" / "index.html",
        DEST_DIR / "ui" / "index.html",
    )
    for p in candidates:
        if p.is_file():
            try:
                txt = p.read_text(encoding="utf-8")
                if txt.strip():
                    # The page's own <title> and any footer version come from the same constant the
                    # window and the tray use, so a rebuild can never ship a stale number.
                    return txt.replace("__SPYHOP_VERSION__", VERSION)
            except Exception:
                pass
    raise FileNotFoundError("Could not find index.html in application bundle or local folders.")


def _log_startup_error(exc: Exception) -> None:
    """Log startup exceptions to disk and present an informative dialog."""
    import traceback
    err_text = traceback.format_exc()
    try:
        log_dir = DEST_DIR / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "spyhop_error.log").write_text(err_text, encoding="utf-8")
    except Exception:
        pass
    MB_OK = 0x00000000
    MB_ICONERROR = 0x00000010
    netfx = _netfx_problem(exc)
    if _blocked_by_antivirus(exc) or netfx == "missing":
        _startup_log("an antivirus blocked spyhop from reading its own files")
        title, text = _antivirus_block_message()
    elif netfx == "netfx":
        _startup_log(".NET Framework is missing or broken (mscoree.dll couldn't be loaded)")
        title, text = _netfx_message()
    else:
        title = L("spyhop — couldn't start", "spyhop — no se pudo iniciar")
        text = L(f"spyhop couldn't open its window:\n\n{exc}\n\n"
                 f"Details have been written to:\n{DEST_DIR}\\logs\\spyhop_error.log",
                 f"spyhop no pudo abrir su ventana:\n\n{exc}\n\n"
                 f"Los detalles están en:\n{DEST_DIR}\\logs\\spyhop_error.log")
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.MessageBoxW(None, text, title, MB_OK | MB_ICONERROR)
        except Exception:
            pass
    else:
        try:
            print(f"{title}: {text}", file=sys.stderr)
        except Exception:
            pass


def _blocked_by_antivirus(exc: BaseException) -> bool:
    """True when the real cause is that spyhop wasn't allowed to read its own exe or unpacked files.
    That's an antivirus holding or quarantining the file (seen with Bitdefender); the error on top of
    it (usually ".NET runtime") is only a side effect."""
    own = {os.path.normcase(os.path.abspath(sys.executable)), os.path.normcase(str(_BUNDLE))}
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, PermissionError):
            name = os.path.normcase(os.path.abspath(str(getattr(cur, "filename", "") or "")))
            if any(name == p or name.startswith(p + os.sep) for p in own):
                return True
        cur = cur.__cause__ or cur.__context__
    return False


_CLR_DLL_RE = re.compile(r"cannot load library '([^']*ClrLoader\.dll)': error 0x7e", re.I)


def _netfx_problem(exc: BaseException) -> str:
    """Why the window's .NET part (pythonnet's ClrLoader.dll) couldn't load, if that's what happened.

    'missing': the DLL isn't in spyhop's unpacked files any more (an antivirus removed it).
    'netfx':   the DLL is there but Windows can't load it (error 0x7e). Its only dependency is mscoree.dll,
               so .NET Framework is missing or broken on this PC (seen in a user's spyhop_error.log).
    '':        something else.
    """
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        m = _CLR_DLL_RE.search(str(cur))
        if m:
            return "netfx" if os.path.isfile(m.group(1)) else "missing"
        cur = cur.__cause__ or cur.__context__
    return ""


def _netfx_message() -> tuple[str, str]:
    """Plain-language dialog for a missing/broken .NET Framework, in Spanish on Spanish Windows."""
    url = "https://dotnet.microsoft.com/download/dotnet-framework/net48"
    try:
        spanish = ui_lang() == "es"
    except Exception:
        spanish = False
    if spanish:
        return ("spyhop — falta una pieza de Windows", (
            "La ventana de spyhop necesita .NET Framework, una pieza de Windows que en este PC falta o está rota.\n"
            "La protección en segundo plano sigue funcionando; solo la ventana no se puede abrir.\n\n"
            "Cómo arreglarlo:\n"
            "1. Instala .NET Framework 4.8 desde la página de Microsoft:\n"
            f"    {url}\n"
            "    (elige \"Runtime\").\n"
            "2. Reinicia el PC y vuelve a abrir spyhop.\n\n"
            "Si dice que ya está instalado: Panel de control → Programas → Activar o desactivar las\n"
            "características de Windows → marca \".NET Framework 4.8 Advanced Services\" → Aceptar → reinicia."))
    return ("spyhop — a Windows component is missing", (
        "spyhop's window needs .NET Framework, a part of Windows that is missing or broken on this PC.\n"
        "Background protection keeps working; only the window can't open.\n\n"
        "How to fix it:\n"
        "1. Install .NET Framework 4.8 from Microsoft's page:\n"
        f"    {url}\n"
        "    (choose \"Runtime\").\n"
        "2. Restart the PC and open spyhop again.\n\n"
        "If it says it's already installed: Control Panel → Programs → Turn Windows features on or off →\n"
        "tick \".NET Framework 4.8 Advanced Services\" → OK → restart."))


def _antivirus_block_message() -> tuple[str, str]:
    """Plain-language dialog for the antivirus case, in Spanish on Spanish Windows."""
    exe = sys.executable
    try:
        spanish = ui_lang() == "es"
    except Exception:
        spanish = False
    if spanish:
        return ("spyhop — tu antivirus lo está bloqueando", (
            "Tu antivirus no deja que spyhop lea sus propios archivos, así que se cierra.\n"
            "spyhop no es un virus: no tiene instalador, ni descargas en segundo plano, ni telemetría.\n\n"
            "Cómo arreglarlo:\n"
            "1. Mueve spyhop.exe a una carpeta fija (por ejemplo C:\\spyhop) y borra las copias de Descargas.\n"
            "2. En tu antivirus, añade spyhop.exe como excepción.\n"
            "    Bitdefender: Protección → Antivirus → Ajustes → Administrar excepciones, y también\n"
            "    Protección → Defensa avanzada contra amenazas → Ajustes → Administrar excepciones.\n"
            "    Antivirus de Windows: Seguridad de Windows → Protección contra virus y amenazas →\n"
            "    Administrar la configuración → Exclusiones.\n"
            "3. Si está en cuarentena, restáuralo. Luego ábrelo una sola vez y espera hasta un minuto.\n\n"
            f"Este archivo: {exe}"))
    return ("spyhop — blocked by your antivirus", (
        "Your antivirus isn't letting spyhop read its own files, so it closes.\n"
        "spyhop isn't a virus: no installer, no background downloads, no telemetry.\n\n"
        "How to fix it:\n"
        "1. Move spyhop.exe to a fixed folder (for example C:\\spyhop) and delete the copies in Downloads.\n"
        "2. In your antivirus, add spyhop.exe as an exception.\n"
        "    Bitdefender: Protection → Antivirus → Settings → Manage exceptions, and also\n"
        "    Protection → Advanced Threat Defense → Settings → Manage exceptions.\n"
        "    Windows antivirus: Windows Security → Virus & threat protection →\n"
        "    Manage settings → Exclusions.\n"
        "3. If it's in quarantine, restore it. Then open it once and wait up to a minute.\n\n"
        f"This file: {exe}"))


MUTEX_UI = "spyhop-UI"


def _spyhop_windows(title: str | None = None, owner_pid: int | None = None) -> list[tuple[int, str]]:
    """Find native spyhop forms, including forms hidden in the tray."""
    found: list[tuple[int, str]] = []
    try:
        user32 = ctypes.windll.user32
        proc_t = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _cb(hwnd, _lparam):
            try:
                window = ctypes.c_void_p(hwnd)
                n = user32.GetWindowTextLengthW(window)
                if n:
                    buf = ctypes.create_unicode_buffer(n + 1)
                    user32.GetWindowTextW(window, buf, len(buf))
                    caption = buf.value
                    if title is not None and caption != title:
                        return True
                    if not caption.startswith("spyhop"):
                        return True
                    # In-app previews and browser windows can use exactly the same caption.
                    # pywebview's Windows backend creates a WinForms window for the app itself.
                    native_class = ctypes.create_unicode_buffer(256)
                    user32.GetClassNameW(window, native_class, len(native_class))
                    if not native_class.value.startswith("WindowsForms10.Window."):
                        return True
                    if owner_pid is not None:
                        pid = ctypes.c_ulong()
                        user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
                        if pid.value != owner_pid:
                            return True
                    found.append((int(hwnd), caption))
            except Exception:
                pass
            return True

        user32.EnumWindows(proc_t(_cb), 0)
    except Exception:
        pass
    return found


def _wait_for_starting_copy(timeout: float = 60.0, show: bool = True) -> bool:
    """Another spyhop window process is running but has no window yet (the first start can take
    a while: Windows checks the exe and unpacks it). Wait for it instead of killing it, which is what
    happened when people double-clicked again because nothing showed up.

    Returns True when that copy's window appeared (it was brought to the front; this copy should exit).
    """
    _startup_log("another spyhop is already starting: waiting for its window instead of starting twice")
    deadline = time.time() + timeout
    while time.time() < deadline:
        existing = _find_hwnd()
        if existing:
            if show:  # not when this copy was started hidden (--tray, e.g. at Windows start)
                ctypes.windll.user32.ShowWindow(ctypes.c_void_p(existing), 5)
                ctypes.windll.user32.ShowWindow(ctypes.c_void_p(existing), 9)
                ctypes.windll.user32.SetForegroundWindow(ctypes.c_void_p(existing))
            _startup_log("its window is open" + (": brought it to the front" if show else ""))
            return True
        if _spyhop_windows():
            return False  # a different version is open: replace it as usual
        if not is_mutex_held(MUTEX_UI):
            return False  # it closed
        time.sleep(0.5)
    _startup_log("the other copy never showed a window: starting a fresh one")
    return False


def _kill_previous_instances() -> int:
    """Close older spyhop *windows*.

    Background workers (keeper/guard) are deliberately left alone: the keeper hosts the proxy
    OpenCode is wired to, and killing it caused ECONNREFUSED outages. Outdated workers are
    restarted by AvatarControlApi._startup_sync instead.
    """
    current_pid = os.getpid()
    count = 0
    try:
        import psutil
        try:
            # PyInstaller onefile runs as bootloader parent + child with the same name.
            protected = {current_pid, *(p.pid for p in psutil.Process(current_pid).parents())}
        except Exception:
            protected = {current_pid}
        cli_flags = ("--worker", "--lane", "--hop", "--doctor", "--firewall")
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                pid = p.info["pid"]
                if pid in protected:
                    continue
                name = (p.info["name"] or "").lower()
                cmd = " ".join(p.info.get("cmdline") or []).lower()
                if any(flag in cmd for flag in cli_flags):
                    continue
                if "opencodeunlimited" in name or name.startswith("spyhop"):
                    p.kill()
                    count += 1
                elif "python" in name and ("spyhop_app.py" in cmd or "avatar_ui.py" in cmd):
                    p.kill()
                    count += 1
            except Exception:
                pass
        if count > 0:
            time.sleep(0.4)
    except Exception:
        pass
    return count


def _ensure_elevated() -> int | None:
    """Make sure the window runs with administrator rights.

    The spyhop.exe people double-click asks Windows for admin rights through its manifest before any
    code runs. This fallback covers starting the inner exe (or a copy whose manifest was stripped)
    directly: it re-launches itself through the UAC prompt instead of running half-protected."""
    if not (_GUI_RUN and getattr(sys, "frozen", False) and sys.platform == "win32"):
        return None
    if os.environ.get("SPYHOP_NO_ELEVATE") == "1" or is_admin():
        return None
    try:
        params = subprocess.list2cmdline(sys.argv[1:])
    except Exception:
        params = ""
    try:
        rc = _shell_execute_fresh("runas", sys.executable, params or None, None, 1)
    except Exception:
        rc = 0
    if rc > 32:
        return 0
    try:
        ctypes.windll.user32.MessageBoxW(
            None,
            L("spyhop needs administrator permission to protect your connection and switch files on this PC.\n\n"
              "Click Yes when Windows asks for permission. If the prompt was cancelled, start spyhop again and accept it.",
              "spyhop necesita permiso de administrador para proteger tu conexión y cambiar archivos en este PC.\n\n"
              "Pulsa Sí cuando Windows pida permiso. Si se canceló el aviso, abre spyhop otra vez y acéptalo."),
            L("spyhop - Administrator permission needed", "spyhop - Hace falta permiso de administrador"),
            0x00000010,
        )
    except Exception:
        pass
    return 1


def main() -> int:
    cli_rc = _run_cli_mode(sys.argv[1:])
    if cli_rc is not None:
        return cli_rc

    elevated_rc = _ensure_elevated()
    if elevated_rc is not None:
        return elevated_rc

    start_in_tray = "--tray" in sys.argv[1:]

    # Same version already open (maybe hidden in the tray): bring it to the front.
    existing = _find_hwnd()
    if existing:
        _startup_log("an spyhop window is already running")
        if not start_in_tray:
            try:  # tells the running spyhop it was opened again, so it brings its window forward
                (DEST_DIR / "run").mkdir(parents=True, exist_ok=True)
                (DEST_DIR / "run" / "open_request").write_text(str(time.time()), encoding="utf-8")
            except Exception:
                pass
            if _user32 is not None:
                _user32.ShowWindow(ctypes.c_void_p(existing), 5)  # SW_SHOW (un-hide)
                _user32.ShowWindow(ctypes.c_void_p(existing), 9)  # SW_RESTORE
                _user32.SetForegroundWindow(ctypes.c_void_p(existing))
        return 0

    # Only one spyhop window process. A copy that is still starting has no window yet, so
    # FindWindow above can't see it: the named mutex can.
    ui_lock = acquire_mutex(MUTEX_UI)
    if ui_lock is None:
        if _wait_for_starting_copy(show=not start_in_tray):
            return 0

    # Close windows of older versions (background workers keep running; see _startup_sync).
    killed = _kill_previous_instances()
    if killed:
        _startup_log(f"closed {killed} older spyhop window(s)")
    if ui_lock is None:
        ui_lock = acquire_mutex(MUTEX_UI)

    # Own taskbar identity: without this, running from source groups the window under
    # pythonw.exe and Windows shows the Python icon instead of the spyhop icon.
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("spyhop.app.controller")
        except Exception:
            pass

    if not _is_webview2_available():
        # Fresh PC: install Microsoft's WebView2 Runtime silently first; only ask the user if that fails.
        _startup_log("Microsoft Edge WebView2 Runtime not found: installing it automatically")
        try:
            import deps
            wv_ok, wv_detail = deps.ensure_webview2(timeout=300.0)
        except Exception as exc:
            wv_ok, wv_detail = False, str(exc)
        if wv_ok and _is_webview2_available():
            _startup_log(f"WebView2 Runtime installed automatically ({wv_detail})")
        else:
            _startup_log(f"automatic WebView2 install failed ({wv_detail}): asked the user to install it")
            _prompt_webview2_install()
            return 1

    try:
        html_content = _load_ui_html()
        html_content = html_content.replace('/*SPYHOP_LANG*/"en"', json.dumps(ui_lang()), 1)
    except Exception as exc:
        _log_startup_error(exc)
        return 1

    ico_path = Path()
    for candidate_ico in (
        _BUNDLE / "src" / "assets" / "spyhop.ico",
        _BUNDLE / "windows" / "assets" / "spyhop.ico",
        _BUNDLE / "assets" / "spyhop.ico",
        Path(__file__).resolve().parent / "assets" / "spyhop.ico",
    ):
        if candidate_ico.is_file():
            ico_path = candidate_ico
            break

    cache_dir = DEST_DIR / "webview_cache"
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    # WebView2 (Edge's engine) phones Microsoft on its own: component updates, field trials, domain
    # reliability beacons, the phishing-list fetch. None of that is spyhop, but it is spyhop's browser
    # process, so it leaves the user's real IP behind. These flags switch it off; the runtime merges
    # them with the arguments pywebview passes. They must be set before the WebView2 environment exists.
    os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = " ".join((
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-domain-reliability",
        "--disable-client-side-phishing-detection",
        "--disable-sync",
        "--no-pings",
        "--disable-breakpad",
        "--metrics-recording-only",
        "--disable-features=OptimizationHints,Translate,MediaRouter,"
        "InterestFeedContentSuggestions,AutofillServerCommunication,"
        "CertificateTransparencyComponentUpdater",
    ))

    _startup_log("setting up")
    api = AvatarControlApi()
    _startup_log("creating the window")
    window = webview.create_window(
        WINDOW_TITLE,
        html=html_content,
        js_api=api,
        width=1180,
        height=790,
        min_size=(980, 680),
        background_color="#0a0d13",
        text_select=True,
        frameless=True,
        easy_drag=False,
        shadow=True,
        hidden=start_in_tray,
    )
    window.events.shown += _enable_dark_titlebar
    window.events.shown += lambda: _startup_log("window shown")
    window.events.shown += lambda: api._frame.restore_geometry()
    api._window = window
    window.events.closing += api._on_closing

    # Tray icon + notifications (if it can't start, X simply closes the window as before)
    try:
        from spyhop_tray import Tray, apply_first_run_defaults, register_app_identity
        register_app_identity(ico_path)
        apply_first_run_defaults()
        tray = Tray(api, ico_path, on_open=api.show_window, on_quit=api.quit_app)
        if tray.start():
            api._tray = tray
    except Exception as exc:  # the app still works without a tray; just note why
        append_log(DEST_DIR / "logs" / "tray.log", f"tray failed to start: {exc}")
    # spyhop ships no remote update service, no notices and no ranking: those loops only cost time
    # and never had a server to talk to. Startup goes straight to the window.
    api._watch_open_requests()
    threading.Thread(target=api._watch_workers_loop, name="spyhop-watchdog", daemon=True).start()
    if start_in_tray and not api._tray:
        window.events.loaded += lambda: window.show()  # no tray -> never leave an invisible app behind
    start_kwargs: dict = {
        "debug": False,
        "storage_path": str(cache_dir),
        "private_mode": False,
    }
    if sys.platform == "win32":
        start_kwargs["gui"] = "edgechromium"
    if ico_path.is_file():
        start_kwargs["icon"] = str(ico_path)

    # Fresh PC: fetch missing pinned helper tools in the background (wgcf, wireproxy, OpenCode CLI, WARP).
    threading.Thread(target=lambda: _ensure_dependencies(include_webview2=False),
                     name="spyhop-deps", daemon=True).start()

    try:
        webview.start(**start_kwargs)
    except Exception as exc:
        _startup_log(f"the window failed: {exc!r}")
        _log_startup_error(exc)
        return 1
    _startup_log("closed")
    return 0


if __name__ == "__main__":
    try:
        _rc = main()
    except SystemExit:
        raise
    except Exception as _exc:  # anything unexpected: leave a trace and say so, instead of vanishing
        import traceback as _tb
        _startup_log("crashed while starting:\n" + _tb.format_exc())
        try:
            _log_startup_error(_exc)
        except Exception:
            pass
        _rc = 1
    raise SystemExit(_rc)
